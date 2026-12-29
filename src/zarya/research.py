"""Durable, isolated research dependency; no private memory in search requests."""

import asyncio
import json
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import aiosqlite

from zarya import group_history, reply_research
from zarya.dialogue_logic import NEWER_JOB, SUPERSEDABLE_JOB
from zarya.memory_logic import epoch
from zarya.models import Settings
from zarya.openai_adapter import ModelAdapter, ModelResult, estimate_cost, pricing_profile
from zarya.research_dates import claim_dates
from zarya.research_fetch import (
    Fetcher,
    SafeFetcher,
    check_target,
    telegram_navigation,
    telegram_path,
    telegram_post_url,
)
from zarya.research_intent import (
    blocks_external,
    local_task,
    research_profile,
    speaker_text,
)
from zarya.research_logic import (
    API_FEEDS,
    SEARCH_TOOL_LIMIT,
    VISIBLE_RESEARCH,
    search_policy,
    trim_url,
    urls,
    valid_run,
    wants_search,
)
from zarya.research_news import (
    RECHECK_QUESTION,
    fresh_news_sources,
    limit_unconfirmed_claims,
    news_followup_plan,
    public_search_sources,
)
from zarya.research_plan import (
    FOLLOWUP,
    FOLLOWUP_INSTRUCTIONS,
    FOLLOWUP_TOOLS,
    INITIAL,
    INTENT,
    OUTPUT_CONTRACT,
    POST_INTENT_PROMPT,
    REPLY_INTENT_PROMPT,
    REPLY_SEARCH_FOCUS,
    direct_open_policy,
    followup_input,
    hosted_search_input,
    merge_analysis,
    reply_search_question,
    source_lookup,
)
from zarya.research_quote import needs_market_context, resolve_market_question, resolve_quote
from zarya.source_material import resolve
from zarya.telegram_store import TelegramStore, row, stamp
from zarya.x_post import (
    X_POLICY,
    post_id,
    post_url,
    references_post,
    source_post_id,
    unavailable_post_ids,
)
from zarya.youtube import video_id

INITIAL_OUTPUT_TOKENS = 12_000
FOLLOWUP_OUTPUT_TOKENS = 6_000
VISIBLE_WEB_LINK = re.compile(r"(?<![\w@/.-])(?:https?://|www\.)[^\s<>]+", re.I)


def evidence_url(value: str) -> str:
    checked = check_target(value)
    identifier = post_id(checked)
    return post_url(identifier) if identifier else checked


def ordinary_web_page(url: str) -> bool:
    try:
        target = check_target(url)
    except ValueError:
        return False
    return not (post_id(target) or video_id(target) or telegram_path(target))


def direct_open_urls(sources: list[dict[str, Any]]) -> list[str]:
    targets = []
    blocked_posts = unavailable_post_ids(sources)
    for source in sources:
        if source.get("error") != "http_403" or not source.get("verified_url"):
            continue
        try:
            target = check_target(source["requested_url"])
            reached = check_target(source["verified_url"])
        except ValueError:
            continue
        if (
            target == reached and not urlsplit(target).query and ordinary_web_page(target)
            and not references_post(target, blocked_posts)
        ):
            targets.append(target)
    return list(dict.fromkeys(targets))


def action_page(action: dict[str, Any]) -> str | None:
    if action.get("type") not in {"open_page", "find_in_page"} or not action.get("url"):
        return None
    try:
        return evidence_url(str(action["url"]))
    except ValueError:
        return None


def source_has_evidence(source: dict[str, Any]) -> bool:
    return (
        bool(source.get("url"))
        and not source.get("error")
        and source.get("coverage") != "unavailable"
        and not (source_post_id(source) and source.get("coverage") == "metadata_only")
    )


def linked_pages(text: str) -> list[str]:
    # Addresses recognized in content are optional, not equivalent to speaker-supplied URLs.
    links = []
    for visible in VISIBLE_WEB_LINK.findall(text):
        value = trim_url(visible)
        if value.lower().startswith("www."):
            value = "https://" + value
        if not ordinary_web_page(value):
            continue
        target = check_target(value)
        if urlsplit(target).query:
            continue
        links.append(target)
    return links


def post_candidates(
    entries: list[dict[str, Any]], sources: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    candidates: dict[str, str] = {}
    for source in sources:
        if source.get("coverage") == "x_post_text" and source_has_evidence(source):
            for url in linked_pages(source["text"]):
                candidates.setdefault(url, "x_post")
    for entry in entries:
        if entry.get("candidate_only") is True:
            candidates.setdefault(entry["requested_url"], "photo")
    for source in sources:
        for key in ("requested_url", "url", "verified_url"):
            if value := source.get(key):
                for url in linked_pages(value):
                    candidates.pop(url, None)
    return [
        {"id": number, "url": url, "origin": origin}
        for number, (url, origin) in enumerate(list(candidates.items())[:3], 1)
    ]


class ResearchEngine:
    def __init__(
        self, store: TelegramStore, adapter: ModelAdapter | None, fetcher: Fetcher | None = None
    ):
        self.store, self.db, self.adapter = store, store.db, adapter
        self.fetcher = fetcher or SafeFetcher()

    async def prepare(
        self,
        conn: aiosqlite.Connection,
        job: int,
        bot: str,
        chat: str,
        scope: str,
        grant: int,
        event: int,
        message: dict[str, Any],
        settings: Settings,
        version: int,
        selected: dict[str, Any] | None = None,
        *,
        text_only: bool = False,
        bound_post: bool = False,
        research_reply: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        existing = await row(conn, "SELECT id,state FROM research_runs WHERE job_id=?", (job,))
        if existing:
            if existing[1] == "cancelled":
                await conn.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job,))
                return True, None
            if existing[1] in {"queued", "fetching", "search_started"}:
                return True, None
            return False, await self.context(conn, existing[0])
        if not settings.research_enabled:
            return False, None
        if blocks_external(message):
            return False, None
        question = str(message.get("text") or message.get("caption") or "")[:4000]
        selected_urls = urls(message, skip_navigation=True)
        speaker_links = bool(selected_urls)
        direct_web_page = bool(selected_urls) and all(map(ordinary_web_page, selected_urls))
        material = ""
        manifest = [{"message_id": message["message_id"], "event_id": event}]
        selected = (
            selected if selected is not None else await resolve(conn, bot, chat, grant, message)
        )
        forwarded = bool(message.get("forward_origin") or message.get("forward_date"))
        has_post = not selected.get("via_assistant") or any(
            source["forwarded"] or source["attachments"] or source["urls"]
            for source in selected["messages"]
        )
        reply_with_attachment = bool(research_reply) and any(
            source["message_id"] == message["message_id"] and source["attachments"]
            for source in selected["messages"]
        )
        decide = (
            not forwarded
            and has_post
            and (
                bound_post
                or reply_with_attachment
                or any(
                    source["forwarded"]
                    or source["message_id"] != message["message_id"]
                    and (source["attachments"] or source["urls"])
                    or any(telegram_post_url(url) for url in source["urls"])
                    and bool(re.sub(r"(?:https?|tg)://[^\s<>]+", "", question).strip())
                    for source in selected["messages"]
                )
            )
        )
        quote = news = market_question = None
        if not bound_post:
            if not decide:
                quote = await resolve_quote(conn, bot, chat, grant, message, selected)
            if not quote and not text_only:
                news = await fresh_news_sources(conn, bot, chat, grant, message)
            if not decide and not quote and not news:
                market_question = await resolve_market_question(
                    conn, bot, chat, grant, message, selected
                )
        if selected["messages"] and has_post and not news:
            parts = []
            for source in selected["messages"]:
                text = source["text"]
                for attachment in [] if text_only else source["attachments"]:
                    kind = {
                        "photo": "Фото",
                        "video": "Видео",
                        "animation": "GIF",
                        "video_note": "Кружочек",
                        "voice": "Голосовое",
                        "audio": "Аудиофайл",
                        "document": "Файл",
                        "sticker": "Стикер",
                    }[attachment["kind"]]
                    coverage = {
                        "image": "изображение",
                        "thumbnail_only": "только превью, без движения и звука",
                        "unavailable": "содержимое не распознано",
                        "sampled_media": "выбранные кадры и/или расшифровка; "
                        "ограничения указаны в данных",
                    }[attachment["coverage"]]
                    text += f"\n[{kind}: {coverage}]"
                heading = (
                    f"Сообщение {source['message_id']}\n" if len(selected["messages"]) > 1 else ""
                )
                parts.append(heading + text)
            material = "\n\n".join(parts)[:24000]
            selected_urls = list(
                dict.fromkeys(
                    selected_urls
                    + [
                        url
                        for source in selected["messages"]
                        for url in source["urls"]
                        if not telegram_navigation(url)
                    ]
                )
            )[:3]
        manifest += [ref for ref in selected["manifest"] if ref not in manifest]
        if forwarded:
            material = material or question
            question = "Кратко поясни переданный пост"
        if news:
            decide = False
            selected_urls, dependencies = news
            manifest += [ref for ref in dependencies if ref not in manifest]
            question, material = RECHECK_QUESTION, ""
        elif quote:
            question, material, selected_urls = quote.question(), "", []
        elif market_question:
            question, material, selected_urls = market_question, "", []
        speaker_question = question if quote or market_question else speaker_text(message)
        profile = "study" if news else research_profile(speaker_question)
        if (
            direct_web_page
            and not (forwarded or text_only or quote or news or market_question)
            and profile == "answer"
            and wants_search(speaker_question)
        ):
            decide = True
        if decide and speaker_question != question:
            material = (material + "\n\n[Цитата или исходная запись вопроса]\n" + question)[:24000]
            question = speaker_question
        mode = (
            "decide"
            if decide
            else "search"
            if news or text_only or wants_search(speaker_question)
            else "read"
        )
        if research_reply and profile == "answer" and not (
            speaker_links or forwarded or text_only or news or quote or market_question
            or reply_with_attachment
        ):
            if local_task(speaker_question, contextual_followup=True) or needs_market_context(
                speaker_question,
            ):
                return False, None
            mode = "reply_decide"
            question = speaker_question
            # The parent remains the owner of the retained evidence.
            await conn.execute(
                "UPDATE jobs SET payload=json_set(payload,'$.research_reply',json(?)) WHERE id=?",
                (json.dumps(research_reply), job),
            )
            material = ""
            selected_urls = []
        if not selected_urls and not material and mode == "read":
            return False, None
        source_requests = [
            {"requested_url": url, "news_recheck": bool(news)} for url in selected_urls
        ]
        if mode == "decide" and not text_only:
            queued_pages = {page for url in selected_urls for page in linked_pages(url)}
            photo_links = dict.fromkeys(
                url
                for source in selected["messages"]
                for url in linked_pages(source.get("photo_visible_text", ""))
                if url not in queued_pages
            )
            source_requests.extend(
                {"requested_url": url, "candidate_only": True} for url in list(photo_links)[:3]
            )
        cursor = await conn.execute(
            "INSERT INTO "
            "research_runs(job_id,bot_id,chat_id,scope,access_version,state,mode,qu"
            "estion,material,manifest,sources,settings_version,model,reasoning,crea"
            "ted_at,profile) VALUES (?,?,?,?,?,'queued',?,?,?,?,?,?,?,?,?,?)",
            (
                job,
                bot,
                chat,
                scope,
                grant,
                mode,
                question,
                material,
                json.dumps(manifest),
                json.dumps(source_requests),
                version,
                settings.research_model,
                settings.research_reasoning,
                stamp(),
                profile,
            ),
        )
        assert cursor.lastrowid is not None
        if mode == "reply_decide" and research_reply:
            await conn.executemany(
                "INSERT INTO research_reply_dependencies(research_id,source_id) VALUES (?,?)",
                [(cursor.lastrowid, source_id) for source_id in research_reply["ids"]],
            )
        return True, None

    async def valid(self, conn: aiosqlite.Connection, research_id: int) -> bool:
        return await valid_run(conn, research_id)

    async def current_job(self, conn: aiosqlite.Connection, job: int) -> bool:
        value = await row(
            conn,
            "SELECT j.state FROM jobs j JOIN events e ON e.id=j.event_id "
            "WHERE j.id=? AND NOT EXISTS (SELECT 1 FROM jobs n JOIN events ne "
            "ON ne.id=n.event_id WHERE ne.bot_id=e.bot_id AND ne.chat_id=e.chat_id "
            f"AND {NEWER_JOB} AND {SUPERSEDABLE_JOB} "
            "AND json_extract(n.payload,'$.sender_id')="
            "json_extract(j.payload,'$.sender_id') AND "
            "COALESCE(json_extract(n.payload,'$.thread_id'),0)="
            "COALESCE(json_extract(j.payload,'$.thread_id'),0) AND "
            "json_extract(n.payload,'$.trigger') IN "
            "('private','name','mention','reply','continuation'))",
            (job,),
        )
        return bool(value and value[0] == "pending")

    async def context(self, conn: aiosqlite.Connection, research_id: int) -> dict[str, Any]:
        run = await row(
            conn,
            "SELECT state,mode,material,sources,result,error_code FROM research_runs WHERE id=?",
            (research_id,),
        )
        if not run:
            return {"id": research_id, "state": "unavailable"}
        return {
            "id": research_id,
            "state": run[0],
            "mode": run[1],
            "provided_post": run[2],
            "sources": [
                source for source in json.loads(run[3]) if not source.get("candidate_only")
            ],
            "analysis": json.loads(run[4]) if run[4] else None,
            "error": run[5],
            "video_watched": False,
        }

    async def claim(self, bot: str) -> dict[str, Any] | None:
        async with self.store.gate, self.db.transaction() as conn:
            value = await row(
                conn,
                "SELECT "
                "r.id,r.job_id,r.bot_id,r.chat_id,r.scope,r.question,r.material,r.sourc"
                "es,r.model,r.reasoning,r.settings_version,r.created_at,r.profile,r.mode,"
                "r.public_question,r.access_version,json_extract(j.payload,'$.research_reply') "
                "FROM research_runs r JOIN jobs j ON j.id=r.job_id WHERE r.bot_id=? AND "
                "r.state='queued' AND j.state='pending' ORDER BY r.id LIMIT 1",
                (bot,),
            )
            if not value:
                return None
            work = dict(
                zip(
                    (
                        "id",
                        "job_id",
                        "bot_id",
                        "chat_id",
                        "scope",
                        "question",
                        "material",
                        "sources",
                        "model",
                        "reasoning",
                        "settings_version",
                        "created_at",
                        "profile",
                        "mode",
                        "public_question",
                        "access_version",
                        "research_reply",
                    ),
                    value,
                    strict=True,
                )
            )
            settings = Settings.model_validate_json(
                (await row(conn, "SELECT document FROM settings WHERE id=1", ()))[0]
            )
            if (
                not await self.valid(conn, work["id"])
                or not await self.current_job(conn, work["job_id"])
                or not settings.research_enabled
                or not settings.dialogue_enabled
                or time.time() - datetime.fromisoformat(work["created_at"]).timestamp() > 600
            ):
                await conn.execute(
                    "UPDATE research_runs SET "
                    "state='cancelled',error_code='access_or_settings_changed' WHERE id=?",
                    (work["id"],),
                )
                return {"skip": True}
            work["sources"] = json.loads(work["sources"])
            if work["research_reply"]:
                work["research_reply"] = json.loads(work["research_reply"])
            work["news_recheck"] = bool(work["sources"]) and all(
                entry.get("news_recheck") is True for entry in work["sources"]
            )
            # Jobs from before this flag was persisted cannot establish news provenance.
            if work["question"] == RECHECK_QUESTION and any(
                "news_recheck" not in entry for entry in work["sources"]
            ):
                await conn.execute(
                    "UPDATE research_runs SET state='rejected',"
                    "error_code='legacy_news_recheck',finished_at=? WHERE id=?",
                    (stamp(), work["id"]),
                )
                return {"skip": True}
            work["epoch"] = await epoch(conn, bot)
            await conn.execute(
                "UPDATE research_runs SET state='fetching' WHERE id=?", (work["id"],)
            )
            return work

    async def fetch_source(self, entry: dict[str, Any]) -> dict[str, Any]:
        url = entry["requested_url"]
        source = entry if "coverage" in entry else await self.fetcher.fetch(url)
        return {**entry, **source, "requested_url": url}

    async def execute(self, work: dict[str, Any]) -> None:
        started = time.monotonic()
        work["phase"] = INITIAL
        work["can_followup"] = False
        sources: list[dict[str, Any]] = []
        result = None
        try:
            if work.get("research_reply") and work["mode"] != "reply_decide":
                async with self.store.gate, self.db.transaction() as conn:
                    if not await self.search_current(conn, work, "fetching"):
                        await conn.execute(
                            "UPDATE research_runs SET state='cancelled' WHERE id=?", (work["id"],),
                        )
                        return
            async with asyncio.TaskGroup() as fetches:
                pending = [
                    fetches.create_task(self.fetch_source(entry))
                    for entry in work["sources"]
                    if not entry.get("candidate_only")
                    and not telegram_navigation(entry["requested_url"])
                ]
            sources = [{**task.result(), "id": number} for number, task in enumerate(pending, 1)]
            if work["mode"] in {"decide", "reply_decide"}:
                continue_fetch, chosen = await self.decide_post(work, sources)
                if not continue_fetch:
                    return
                if chosen:
                    sources.append({**await self.fetch_source(chosen), "id": len(sources) + 1})
            async with self.store.gate, self.db.transaction() as conn:
                if not await self.search_current(conn, work, "fetching"):
                    await conn.execute(
                        "UPDATE research_runs SET state='cancelled' WHERE id=?", (work["id"],)
                    )
                    return
                run = await row(conn, "SELECT mode FROM research_runs WHERE id=?", (work["id"],))
                unsafe = any(
                    str(s.get("error") or "").startswith(("private", "unsafe")) for s in sources
                )
                direct_urls = [] if work.get("news_recheck") else direct_open_urls(sources)
                fallback_sources = [
                    {
                        "id": s["id"],
                        "url": f"https://www.youtube.com/watch?v={identifier}",
                        "title": s.get("title", "")[:300],
                        "coverage": s.get("coverage"),
                    }
                    for s in sources
                    if (identifier := video_id(str(s.get("requested_url") or s.get("url") or "")))
                    and (
                        s.get("youtube", {}).get("fallback_reason")
                        or s.get("coverage") == "unavailable"
                    )
                ]
                fallback = bool(
                    run[0] == "read" and fallback_sources and self.adapter and not unsafe
                    and not any(source.get("linked_from") for source in sources)
                )
                if (run[0] == "read" and not (fallback or direct_urls)) or (
                    self.adapter is None or unsafe
                ):
                    await conn.execute(
                        "UPDATE research_runs SET state=?,sources=?,error_code=?,finished_at=? "
                        "WHERE id=?",
                        (
                            "completed" if run[0] == "read" and not unsafe else "rejected",
                            json.dumps(sources, ensure_ascii=False),
                            "unsafe_source"
                            if unsafe
                            else None
                            if run[0] == "read"
                            else "not_configured",
                            stamp(),
                            work["id"],
                        ),
                    )
                    return
                if fallback:
                    for source in sources:
                        if any(entry["id"] == source["id"] for entry in fallback_sources):
                            source.setdefault("youtube", {})["fallback_used"] = True
                work["can_followup"] = run[0] == "search" and work["profile"] != "answer"
                limit = SEARCH_TOOL_LIMIT - (FOLLOWUP_TOOLS if work["can_followup"] else 0)
                if work.get("research_reply") and work["profile"] == "answer":
                    limit = 3
                direct_only = bool(direct_urls) and run[0] == "read" and not fallback
                work["direct_open_urls"] = direct_urls
                work["direct_open_only"] = direct_only
                if direct_only:
                    limit = min(limit, len(direct_urls) + 1)
                    search_input = hosted_search_input(
                        "Прочитай указанные страницы и кратко извлеки конкретные сведения. "
                        "Отметь, какие данные остались недоступны.", "", [],
                    )
                elif work.get("research_reply"):
                    # This question was built from a fixed focus and a verified public URL.
                    search_input = {
                        "question": work["public_question"],
                        "provided_material": "",
                        "sources": [],
                    }
                elif fallback:
                    search_input = hosted_search_input(
                        "Найди доступное описание и сведения о содержании именно этих "
                        "YouTube-роликов. Сверяй video ID; не подменяй их похожими видео. "
                        "Если сведений нет, честно скажи. Не утверждай, что посмотрел видеоряд.",
                        "",
                        fallback_sources,
                    )
                else:
                    search_input = hosted_search_input(
                        work["public_question"] or work["question"],
                        work["material"],
                        public_search_sources(work["sources"], sources)
                        if work.get("news_recheck")
                        else sources,
                        links_only=bool(work["public_question"] or direct_urls),
                    )
                if direct_urls:
                    search_input["direct_open_urls"] = direct_urls
                request = {
                    "model": work["model"],
                    "reasoning": {"effort": work["reasoning"]},
                    "tools": [{"type": "web_search", "search_context_size": "medium"}],
                    "tool_choice": "required",
                    "max_tool_calls": limit,
                    "include": ["web_search_call.action.sources"],
                    "max_output_tokens": INITIAL_OUTPUT_TOKENS,
                    "text": {"verbosity": "low"},
                    "store": False,
                    "service_tier": "default",
                    "instructions": (
                        (await self.store.prompts_for(work["settings_version"])).text(
                            "research.analyse"
                        )
                        + search_policy(limit)
                        + OUTPUT_CONTRACT
                        + (X_POLICY if any(source_post_id(s) for s in sources) else "")
                        + (direct_open_policy(direct_only) if direct_urls else "")
                    ),
                    "input": json.dumps(search_input, ensure_ascii=False),
                }
                await conn.execute(
                    "UPDATE research_runs SET state='search_started',sources=? WHERE id=?",
                    (json.dumps(sources, ensure_ascii=False), work["id"]),
                )
                await conn.execute(
                    "INSERT INTO "
                    "model_calls(job_id,provider,model,state,created_at,settings_version,re"
                    "quest_json,pricing_profile,research_run_id,operation) VALUES "
                    "(?,'openai',?,'started',?,?,?,?,?,?)",
                    (
                        work["job_id"],
                        work["model"],
                        stamp(),
                        work["settings_version"],
                        json.dumps(request, ensure_ascii=False),
                        pricing_profile(work["model"]),
                        work["id"],
                        INITIAL,
                    ),
                )
            assert self.adapter is not None
            result = await self.adapter.generate(request)
        except asyncio.CancelledError:
            await self.finish(
                work,
                sources,
                ModelResult(state="unknown", error="interrupted"),
                int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception:
            result = ModelResult(state="unknown", error="research_uncertain")
        if result:
            followup = await self.finish(
                work, sources, result, int((time.monotonic() - started) * 1000)
            )
            if followup:
                await self.execute_followup(work, *followup)

    async def execute_followup(
        self, work: dict[str, Any], request: dict[str, Any], sources: list[dict[str, Any]]
    ) -> None:
        assert self.adapter is not None
        work = {**work, "phase": FOLLOWUP}
        async with self.store.gate, self.db.transaction() as conn:
            active = await self.search_current(conn, work) and await row(
                conn,
                "SELECT 1 FROM model_calls WHERE research_run_id=? AND operation=? "
                "AND state='started'",
                (work["id"], FOLLOWUP),
            )
        started = time.monotonic()
        try:
            result = (
                await self.adapter.generate(request)
                if active
                else ModelResult(state="cancelled", error="source_changed")
            )
        except asyncio.CancelledError:
            await self.finish(work, sources, ModelResult(state="unknown", error="interrupted"), 0)
            raise
        except Exception:
            result = ModelResult(state="unknown", error="research_uncertain")
        await self.finish(work, sources, result, int((time.monotonic() - started) * 1000))

    async def decide_post(
        self, work: dict[str, Any], sources: list[dict[str, Any]]
    ) -> tuple[bool, dict[str, Any] | None]:
        """Commit the decision and any authorized follow-up read before performing it."""
        retained: list[dict[str, Any]] | None = None
        previous_answer = ""
        if work["mode"] == "reply_decide":
            async with self.store.gate, self.db.transaction() as conn:
                cached = await self.retained(conn, work)
                if not cached:
                    await conn.execute(
                        "UPDATE research_runs SET state='cancelled' WHERE id=?", (work["id"],),
                    )
                    return False, None
                retained = reply_research.compact(cached)
                sent = await row(
                    conn, "SELECT json_extract(payload,'$.text') FROM outbox WHERE id=?",
                    (work["research_reply"]["proof"]["outbox_id"],),
                )
                previous_answer = str(sent[0] or "")[:1000] if sent else ""
        candidates = (
            [{"id": s["id"], "url": s["url"], "origin": "reply"} for s in retained]
            if retained is not None else post_candidates(work["sources"], sources)
        )
        blocked_urls = direct_open_urls(sources)
        modes = ["reuse", "read", "search"] if retained is not None else ["read", "search"]
        decision_fields = {
            "mode": {"type": "string", "enum": modes},
            "link_id": {"type": "null"} if blocked_urls and not candidates
            else {"type": ["integer", "null"]},
            **(
                {
                    "search_source_id": {"type": ["integer", "null"]},
                    "search_focus": {"type": ["string", "null"],
                                     "enum": [*REPLY_SEARCH_FOCUS, None]},
                }
                if retained is not None else {"public_question": {"type": "string"}}
            ),
        }
        request = {
            "model": work["model"],
            "reasoning": {"effort": "low"},
            "max_output_tokens": 700,
            "store": False,
            "instructions": REPLY_INTENT_PROMPT if retained is not None else POST_INTENT_PROMPT,
            "input": json.dumps(
                {
                    "question": work["question"],
                    "selected_material": work["material"],
                    "sources": sources,
                    "candidate_links": candidates,
                    **(
                        {"retained_sources": retained, "previous_answer": previous_answer}
                        if retained is not None else {}
                    ),
                },
                ensure_ascii=False,
            ),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "post_research_intent",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": decision_fields,
                        "required": list(decision_fields),
                    },
                }
            },
        }
        started = time.monotonic()
        async with self.store.gate, self.db.transaction() as conn:
            if not await self.search_current(conn, work, "fetching"):
                await conn.execute(
                    "UPDATE research_runs SET state='cancelled' WHERE id=?", (work["id"],)
                )
                return False, None
            unsafe = any(
                str(s.get("error") or "").startswith(("private", "unsafe")) for s in sources
            )
            if unsafe or self.adapter is None:
                await conn.execute(
                    "UPDATE research_runs SET mode='read',state='rejected',sources=?,"
                    "error_code=?,finished_at=? WHERE id=?",
                    (
                        json.dumps(sources, ensure_ascii=False),
                        "unsafe_source" if unsafe else "not_configured",
                        stamp(),
                        work["id"],
                    ),
                )
                return False, None
            await conn.execute(
                "UPDATE research_runs SET state='search_started',sources=? WHERE id=?",
                (json.dumps(sources, ensure_ascii=False), work["id"]),
            )
            await conn.execute(
                "INSERT INTO model_calls(job_id,provider,model,state,created_at,settings_version,"
                "request_json,pricing_profile,research_run_id,operation,search_cost_usd) "
                "VALUES (?,'openai',?,'started',?,?,?,?,?,?,0)",
                (
                    work["job_id"],
                    work["model"],
                    stamp(),
                    work["settings_version"],
                    json.dumps(
                        request if retained is None else {
                            **request,
                            "input": json.dumps({"research_ids": work["research_reply"]["ids"]}),
                        },
                        ensure_ascii=False,
                    ),
                    pricing_profile(work["model"]),
                    work["id"],
                    INTENT,
                ),
            )
        cancelled = False
        try:
            result = await self.adapter.generate(request)
        except asyncio.CancelledError:
            result = ModelResult(state="unknown", error="interrupted")
            cancelled = True
        except Exception:
            result = ModelResult(state="unknown", error="research_intent_uncertain")
        public_question = None
        chosen = None
        if result.state == "completed":
            try:
                decision = json.loads(result.text)
                if not isinstance(decision, dict) or set(decision) - decision_fields.keys():
                    raise ValueError
                mode = decision.get("mode")
                if mode not in modes:
                    raise ValueError
                link_id = decision.get("link_id")
                if link_id is not None and (
                    type(link_id) is not int or not 1 <= link_id <= len(candidates)
                ):
                    raise ValueError
                if retained is None:
                    query = decision.get("public_question")
                    if not isinstance(query, str):
                        raise ValueError
                    if mode == "search":
                        public_question = query.strip()
                        if not 0 < len(public_question) <= 700:
                            raise ValueError
                elif mode == "search":
                    source_id = decision.get("search_source_id")
                    focus = decision.get("search_focus")
                    if (
                        type(source_id) is not int or not 1 <= source_id <= len(candidates)
                        or not isinstance(focus, str) or focus not in REPLY_SEARCH_FOCUS
                    ):
                        raise ValueError
                    public_question = reply_search_question(focus, candidates[source_id - 1]["url"])
                elif (
                    (mode == "read") != (link_id is not None)
                    or decision.get("search_focus") is not None
                    or decision.get("search_source_id") is not None
                ):
                    raise ValueError
                if link_id is not None:
                    link = candidates[link_id - 1]
                    chosen = {"requested_url": link["url"], "linked_from": link["origin"]}
            except (ValueError, TypeError):
                public_question = None
                result.state, result.error = "invalid", "invalid_research_intent"
        async with self.store.gate, self.db.transaction() as conn:
            valid = await self.search_current(conn, work)
            resume_read = (
                valid and result.state == "completed" and not public_question and not chosen
                and retained is None and bool(blocked_urls)
            )
            updated = await conn.execute(
                "UPDATE model_calls SET state=?,model=COALESCE(?,model),pricing_profile=?,"
                "usage_json=?,response_id=?,request_id=?,latency_ms=?,cost_usd=?,error_code=?,"
                "finished_at=?,request_json=CASE WHEN ? THEN request_json ELSE NULL END "
                "WHERE research_run_id=? AND operation=? AND state='started'",
                (
                    result.state,
                    result.model,
                    pricing_profile(result.model or work["model"]),
                    json.dumps(result.usage) if result.usage else None,
                    result.response_id,
                    result.request_id,
                    int((time.monotonic() - started) * 1000),
                    estimate_cost(result, work["model"]),
                    result.error,
                    stamp(),
                    valid,
                    work["id"],
                    INTENT,
                ),
            )
            if updated.rowcount == 1:
                next_state = (
                    "cancelled" if not valid
                    else "fetching" if public_question or chosen or resume_read
                    else result.state
                )
                next_sources = [*sources, chosen] if valid and chosen else sources
                reuse = (
                    valid and retained is not None and result.state == "completed"
                    and not (public_question or chosen)
                )
                await conn.execute(
                    "UPDATE research_runs SET mode=?,state=?,public_question=?,error_code=?,"
                    "finished_at=?,sources=? WHERE id=? AND state='search_started'",
                    (
                        "search" if valid and public_question else "reuse" if reuse else "read",
                        next_state,
                        public_question if valid else None,
                        result.error,
                        None if next_state == "fetching" else stamp(),
                        json.dumps(next_sources, ensure_ascii=False),
                        work["id"],
                    ),
                )
        if cancelled:
            raise asyncio.CancelledError
        if updated.rowcount != 1 or not valid:
            return False, None
        work["public_question"] = public_question
        return bool(public_question or chosen or resume_read), chosen

    async def retained(
        self, conn: aiosqlite.Connection, work: dict[str, Any]
    ) -> list[dict[str, Any]]:
        binding = work.get("research_reply")
        if not binding:
            return []
        bot, chat, grant = work["bot_id"], work["chat_id"], work["access_version"]
        if not await group_history.previous_current(conn, bot, chat, grant, binding["proof"]):
            return []
        loaded = await reply_research.load(conn, bot, chat, grant, binding["proof"])
        return loaded[1] if loaded and loaded[0] == binding["ids"] else []

    async def search_current(
        self,
        conn: aiosqlite.Connection,
        work: dict[str, Any],
        expected_state: str = "search_started",
    ) -> bool:
        run = await row(conn, "SELECT state FROM research_runs WHERE id=?", (work["id"],))
        settings = Settings.model_validate_json(
            (await row(conn, "SELECT document FROM settings WHERE id=1", ()))[0]
        )
        return bool(
            run
            and run[0] == expected_state
            and settings.research_enabled
            and settings.dialogue_enabled
            and await self.current_job(conn, work["job_id"])
            and await self.valid(conn, work["id"])
            and await epoch(conn, work["bot_id"]) == work["epoch"]
            and (not work.get("research_reply") or await self.retained(conn, work))
        )

    async def finish(
        self, work: dict[str, Any], sources: list[dict[str, Any]], result: ModelResult, latency: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        sources = list(sources)
        phase = work.get("phase", INITIAL)
        followup = phase == FOLLOWUP
        direct_urls = [] if followup else work.get("direct_open_urls", [])
        direct_only = bool(direct_urls) and work.get("direct_open_only")
        actions = result.search_actions or []
        observed: set[str] = set()
        first_pass_urls: set[str] = work.get("date_source_urls", set())
        opened: set[str] = set()
        analysis = None
        state, error = result.state, result.error
        if state == "completed":
            try:
                raw = result.text.strip()
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
                decoded = json.loads(raw)
                if (
                    not isinstance(decoded, dict)
                    or not isinstance(decoded.get("summary"), str)
                    or not isinstance(decoded.get("claims"), list)
                    or len(decoded["claims"]) > 5
                ):
                    raise ValueError("shape")
                analysis = {
                    "summary": decoded["summary"],
                    "claims": decoded["claims"],
                    "needs_followup": decoded.get("needs_followup") is True,
                }
                if direct_urls and (
                    not actions or actions[0].get("type") != "open_page"
                    or action_page(actions[0]) != direct_urls[0]
                ):
                    raise ValueError("direct_open_missing")
                opened_direct = {
                    action_page(action) for action in actions
                    if action.get("type") == "open_page" and action.get("status") == "completed"
                } & set(direct_urls)
                reported_content = decoded.get("direct_content_urls")
                read_direct = {
                    url for url in reported_content if isinstance(url, str) and url in opened_direct
                } if isinstance(reported_content, list) else set()
                unread_direct = set(direct_urls) - read_direct
                has_search_action = any(
                    a.get("status") == "completed" and a.get("type") == "search" for a in actions
                )
                if direct_urls and not direct_only and not has_search_action:
                    raise ValueError("no_completed_search")
                blocked_x = unavailable_post_ids(sources)
                available = {
                    evidence_url(s["url"]) for s in sources
                    if not direct_only and source_has_evidence(s)
                    and not references_post(s["url"], blocked_x)
                }
                feeds: dict[str, int] = {}
                next_id = max((s["id"] for s in sources), default=0) + 1
                for action in actions:
                    if action.get("status") != "completed":
                        continue
                    page = action_page(action)
                    if direct_only and page not in opened_direct:
                        continue
                    action_sources = list(action.get("sources") or [])
                    if page:
                        opened.add(page)
                        action_sources.append({"url": page})
                    for s in action_sources:
                        name = s.get("name")
                        if (
                            action.get("type") == "search"
                            and s.get("type") == "api"
                            and isinstance(name, str)
                            and name in API_FEEDS
                            and name not in feeds
                        ):
                            identifier = next_id
                            next_id += 1
                            feeds[name] = identifier
                            sources.append(
                                {
                                    "id": identifier,
                                    "url": None,
                                    "name": name,
                                    "title": name,
                                    "text": "",
                                    "coverage": "realtime_feed",
                                    "error": None,
                                    "retrieved_at": stamp(),
                                    "action_id": action.get("id"),
                                }
                            )
                            continue
                        try:
                            u = evidence_url(str(s.get("url", "")))
                        except ValueError:
                            continue
                        if references_post(u, blocked_x) or u in unread_direct or (
                            direct_only and u not in opened_direct
                        ):
                            continue
                        observed.add(u)
                        if u not in available:
                            sources.append(
                                {
                                    "id": next_id,
                                    "url": u,
                                    "title": str(s.get("title") or u)[:300],
                                    "text": "",
                                    "coverage": "search_source",
                                    "error": None,
                                }
                            )
                            next_id += 1
                            available.add(u)
                for citation in result.citations or []:
                    try:
                        u = evidence_url(citation["url"])
                    except ValueError:
                        continue
                    if references_post(u, blocked_x) or u in unread_direct or (
                        direct_only and u not in opened_direct
                    ):
                        continue
                    if u not in available:
                        sources.append(
                            {
                                "id": next_id,
                                "url": u,
                                "title": citation.get("title", u),
                                "text": "",
                                "coverage": "search_source",
                                "error": None,
                            }
                        )
                        next_id += 1
                        available.add(u)
                accepted_claims = []
                discarded = 0
                unread_claims = 0
                for claim in analysis["claims"]:
                    if (
                        not isinstance(claim, dict)
                        or not isinstance(claim.get("text"), str)
                        or len(claim["text"]) > 1000
                        or claim.get("kind") not in {"fact", "opinion", "uncertain"}
                        or claim.get("verdict") not in {"supported", "refuted", "uncertain"}
                        or not isinstance(claim.get("urls"), list)
                    ):
                        raise ValueError("claim")
                    if any(not isinstance(url, str) for url in claim["urls"]):
                        raise ValueError("claim")
                    try:
                        references = [evidence_url(url) for url in claim["urls"]]
                    except ValueError:
                        discarded += 1
                        continue
                    if unread_direct.intersection(references):
                        unread_claims += 1
                        continue
                    if direct_urls and claim["verdict"] == "uncertain":
                        references = [url for url in references if url not in direct_urls]
                    feed_refs = claim.get("feeds", [])
                    if not isinstance(feed_refs, list):
                        raise ValueError("unknown_feed")
                    if any(u not in available for u in references) or any(
                        not isinstance(name, str) or name not in feeds for name in feed_refs
                    ):
                        discarded += 1
                        continue
                    if claim["verdict"] != "uncertain" and not references and not feed_refs:
                        raise ValueError("uncited_claim")
                    source_ids = list(
                        dict.fromkeys(
                            [
                                s["id"]
                                for s in sources
                                if source_has_evidence(s) and evidence_url(s["url"]) in references
                            ]
                            + [feeds[name] for name in feed_refs]
                        )
                    )
                    accepted = {key: claim[key] for key in ("text", "kind", "verdict")} | {
                        "urls": references,
                        "feeds": feed_refs,
                        "source_ids": source_ids,
                    }
                    if claim["kind"] == "fact" and claim["verdict"] == "supported":
                        date_sources = {
                            s["url"]: s["id"]
                            for s in sources
                            if s.get("url") in references
                            and s["id"] in source_ids
                            and (
                                s.get("url") in observed
                                or s.get("url") in first_pass_urls
                                or s.get("coverage") == "partial_text"
                            )
                        }
                        if dates := claim_dates(claim.get("dates"), date_sources):
                            accepted["dates"] = dates
                    accepted_claims.append(accepted)
                if len(analysis["summary"]) > 2500:
                    raise ValueError("output_limit")
                searched = not direct_only and any(
                    a.get("status") == "completed"
                    and (
                        a.get("type") == "search"
                        or (
                            followup and a.get("type") in {"open_page", "find_in_page"} and observed
                        )
                    )
                    for a in actions
                )
                if not (searched or (direct_only and opened_direct)):
                    raise ValueError("no_completed_search")
                confirmed = any(c["verdict"] != "uncertain" for c in accepted_claims)
                if discarded and not confirmed:
                    raise ValueError("unknown_source")
                if confirmed and (discarded or unread_claims):
                    analysis["discarded_claims"] = discarded + unread_claims
                    analysis["summary"] = "Часть утверждений не удалось проверить по источникам."
                    analysis["needs_followup"] = False
                elif confirmed and unread_direct:
                    analysis["summary"] = "Часть выбранных страниц не дала нужных данных."
                analysis["claims"] = accepted_claims
                if direct_urls:
                    supported = {
                        identifier for claim in accepted_claims if claim["verdict"] != "uncertain"
                        for identifier in claim["source_ids"]
                    }
                    refreshes = {
                        s.get("requested_url") for s in sources if s.get("linked_from") == "reply"
                    }
                    for source in sources:
                        if (
                            source["id"] in supported and source.get("url") in opened_direct
                            and source["coverage"] == "search_source"
                        ):
                            source["hosted_direct"] = True
                            if source["url"] in refreshes:
                                source["linked_from"] = "reply"
                    observed -= {
                        s["url"] for s in sources if s.get("url") in opened_direct
                        and s["id"] not in supported
                    }
                    if not supported:
                        analysis["summary"] = (
                            "Не удалось получить нужные данные по выбранной странице."
                        )
                        analysis["needs_followup"] = False
                    sources = [
                        s for s in sources if s.get("url") not in opened_direct
                        or s["id"] in supported or s["coverage"] != "search_source"
                    ]
                if work.get("news_recheck"):
                    limit_unconfirmed_claims(
                        analysis, work["sources"][0]["requested_url"], observed
                    )
                # Preserve cited evidence when the provider returns more than our UI limit.
                used_ids = {
                    identifier for claim in analysis["claims"] for identifier in claim["source_ids"]
                }
                if len(used_ids) > 60:
                    raise ValueError("source_limit")
                if work.get("profile") == "source":
                    eligible = [
                        s
                        for s in sources
                        if s.get("url") in opened
                        or (
                            not followup and s.get("text")
                            and s.get("coverage") in {"partial_text", "x_post_text"}
                        )
                    ]
                    analysis["source_lookup"] = source_lookup(
                        decoded.get("source_lookup"), analysis["claims"], eligible
                    )
                    if discarded or unread_claims:
                        analysis["source_lookup"].pop("heading", None)
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                # Fixed categories only: exception text may contain source/model content.
                reasons = {
                    "unknown_source": "unknown_source",
                    "unknown_feed": "unknown_source",
                    "uncited_claim": "uncited_claim",
                    "no_completed_search": "no_completed_search",
                    "direct_open_missing": "direct_open_missing",
                    "output_limit": "output_limit",
                    "source_limit": "source_limit",
                }
                reason = "json" if isinstance(exc, json.JSONDecodeError) else "schema"
                if exc.args and isinstance(exc.args[0], str):
                    reason = reasons.get(exc.args[0], reason)
                analysis, state, error = None, "invalid", "invalid_evidence_" + reason
                sources = [
                    s for s in sources if s.get("url") not in direct_urls
                    or s["coverage"] != "search_source"
                ]
        async with self.store.gate, self.db.transaction() as conn:
            run = await row(
                conn,
                "SELECT state,result,sources,actions FROM research_runs WHERE id=?",
                (work["id"],),
            )
            if not followup and run and run[0] == "fetching":
                if result.error != "interrupted":
                    ready = await self.search_current(conn, work, "fetching")
                    await conn.execute(
                        "UPDATE research_runs SET state=?,error_code=?,finished_at=? WHERE id=?",
                        (
                            "rejected" if ready else "cancelled",
                            "research_preparation_failed" if ready else "source_changed",
                            stamp(),
                            work["id"],
                        ),
                    )
                return None
            valid = await self.search_current(conn, work)
            cost = estimate_cost(result, work["model"])
            search_cost = (
                0.01 * sum(a.get("type") == "search" for a in result.search_actions)
                if result.search_actions is not None
                else None
            )
            updated = await conn.execute(
                "UPDATE model_calls SET "
                "state=?,model=COALESCE(?,model),pricing_profile=?,usage_json=?,"
                "response_id=?,request_id=?,latency_ms=?,cost_usd="
                "?,search_cost_usd=?,error_code=?,finished_at=?,request_json=CASE WHEN "
                "? THEN request_json ELSE NULL END WHERE research_run_id=? AND "
                "COALESCE(operation,'research_initial')=? AND state='started'",
                (
                    result.state,
                    result.model,
                    pricing_profile(result.model or work["model"]),
                    json.dumps(result.usage) if result.usage else None,
                    result.response_id,
                    result.request_id,
                    latency,
                    cost,
                    search_cost,
                    result.error,
                    stamp(),
                    valid,
                    work["id"],
                    phase,
                ),
            )
            if updated.rowcount != 1:
                return None
            if not valid:
                if run and run[0] != "cancelled":
                    await conn.execute(
                        "UPDATE research_runs SET state='cancelled',error_code='source_changed' "
                        "WHERE id=?",
                        (work["id"],),
                    )
                return None
            plan = None
            if followup:
                if analysis is None:
                    sources = json.loads(run[2])
                analysis = merge_analysis(json.loads(run[1]), analysis, error)
                actions = json.loads(run[3]) + actions
                state, error = "completed", None
            elif analysis and work.get("can_followup") and not analysis.get("discarded_claims"):
                plan = (
                    news_followup_plan(analysis, work["sources"], actions, sources)
                    if work.get("news_recheck")
                    else followup_input(work["profile"], analysis, sources, observed)
                )
                if plan:
                    analysis["followup"] = "started"
            used_ids = {
                identifier
                for claim in (analysis or {}).get("claims", [])
                for identifier in claim["source_ids"]
            }
            cited = [s for s in sources if s["id"] in used_ids]
            sources = cited + [s for s in sources if s["id"] not in used_ids][: 60 - len(cited)]
            await conn.execute(
                "UPDATE research_runs SET "
                "state=?,result=?,sources=?,actions=?,error_code=?,finished_at=? WHERE id=?",
                (
                    "search_started" if plan else state,
                    json.dumps(analysis, ensure_ascii=False) if analysis else None,
                    json.dumps(sources, ensure_ascii=False),
                    json.dumps(actions, ensure_ascii=False),
                    error,
                    None if plan else stamp(),
                    work["id"],
                ),
            )
            if plan:
                work["date_source_urls"] = observed
                request = {
                    "model": work["model"],
                    "reasoning": {"effort": work["reasoning"]},
                    "tools": [{"type": "web_search", "search_context_size": "low"}],
                    "tool_choice": "required",
                    "max_tool_calls": FOLLOWUP_TOOLS,
                    "include": ["web_search_call.action.sources"],
                    "max_output_tokens": FOLLOWUP_OUTPUT_TOKENS,
                    "text": {"verbosity": "low"},
                    "store": False,
                    "service_tier": "default",
                    "instructions": FOLLOWUP_INSTRUCTIONS + OUTPUT_CONTRACT,
                    "input": json.dumps(plan, ensure_ascii=False),
                }
                await conn.execute(
                    "INSERT INTO model_calls(job_id,provider,model,state,created_at,"
                    "settings_version,request_json,pricing_profile,research_run_id,operation) "
                    "VALUES (?,'openai',?,'started',?,?,?,?,?,?)",
                    (
                        work["job_id"],
                        work["model"],
                        stamp(),
                        work["settings_version"],
                        json.dumps(request, ensure_ascii=False),
                        pricing_profile(work["model"]),
                        work["id"],
                        FOLLOWUP,
                    ),
                )
                return request, sources
        return None

    async def recover(self, bot: str) -> None:
        async with self.store.gate, self.db.transaction() as conn:
            await conn.execute(
                "UPDATE model_calls SET state='unknown',error_code='interrupted',finished_at=? "
                "WHERE state='started' AND research_run_id IN (SELECT id FROM research_runs "
                "WHERE bot_id=?)",
                (stamp(), bot),
            )
            await conn.execute(
                "UPDATE research_runs SET "
                "state=CASE WHEN result IS NULL THEN 'unknown' ELSE 'completed' END,"
                "error_code=CASE WHEN result IS NULL THEN 'interrupted' ELSE NULL END,"
                "result=CASE WHEN result IS NULL THEN NULL ELSE "
                "json_set(result,'$.followup','incomplete','$.followup_error','interrupted') END,"
                "finished_at=? "
                "WHERE bot_id=? AND state='search_started'",
                (stamp(), bot),
            )
            await conn.execute(
                "UPDATE research_runs SET state='queued' WHERE bot_id=? AND state='fetching'",
                (bot,),
            )

    async def listing(
        self, bot: str | None, scope: str, chat: str, page: int, *, visible_only: bool = False,
    ) -> dict[str, Any]:
        visibility = " AND id IN (" + VISIBLE_RESEARCH + ")" if visible_only else ""
        where = "bot_id=?" + visibility
        args: tuple[object, ...] = (bot or "",)
        if scope != "all":
            where += " AND scope=?"
            args += (scope,)
        if chat:
            where += " AND chat_id=?"
            args += (chat,)
        values = await self.db.all(
            "SELECT "
            "id,chat_id,scope,state,mode,question,model,created_at,error_code FROM "
            "research_runs WHERE " + where + " ORDER BY id DESC LIMIT 20 OFFSET ?",
            args + (page * 20,),
        )
        total = await self.db.one("SELECT COUNT(*) FROM research_runs WHERE " + where, args)
        chats = await self.db.all(
            "SELECT DISTINCT chat_id,scope FROM research_runs WHERE bot_id=?" + visibility
            + " ORDER BY chat_id",
            (bot or "",),
        )
        settings = await self.db.settings()
        return {
            "items": [
                dict(
                    zip(
                        (
                            "id",
                            "chat_id",
                            "scope",
                            "state",
                            "mode",
                            "question",
                            "model",
                            "created_at",
                            "error",
                        ),
                        v,
                        strict=True,
                    )
                )
                for v in values
            ],
            "total": total[0],
            "page": page,
            "chats": [{"id": c[0], "scope": c[1]} for c in chats],
            "enabled": settings.settings.research_enabled,
            "configured": self.adapter is not None,
            "max_tool_calls": SEARCH_TOOL_LIMIT,
            "model": settings.settings.research_model,
            "bot_id": bot,
        }

    async def details(
        self, research_id: int, bot: str, *, visible_only: bool = False,
    ) -> dict[str, Any] | None:
        visibility = " AND id IN (" + VISIBLE_RESEARCH + ")" if visible_only else ""
        run = await self.db.one(
            "SELECT "
            "id,chat_id,scope,state,mode,question,material,sources,result,actions,m"
            "odel,reasoning,created_at,error_code,job_id FROM research_runs WHERE "
            "id=? AND bot_id=?" + visibility,
            (research_id, bot),
        )
        if not run:
            return None
        data = dict(
            zip(
                (
                    "id",
                    "chat_id",
                    "scope",
                    "state",
                    "mode",
                    "question",
                    "material",
                    "sources",
                    "result",
                    "actions",
                    "model",
                    "reasoning",
                    "created_at",
                    "error",
                    "job_id",
                ),
                run,
                strict=True,
            )
        )
        for field in ("sources", "result", "actions"):
            data[field] = json.loads(data[field]) if data[field] else None
        if data["sources"]:
            data["sources"] = [
                source for source in data["sources"] if not source.get("candidate_only")
            ]
        calls = await self.db.all(
            "SELECT "
            "model,pricing_profile,state,usage_json,latency_ms,cost_usd,"
            "search_cost_usd,error_code,COALESCE(operation,'research_initial') FROM "
            "model_calls WHERE research_run_id=? ORDER BY id",
            (research_id,),
        )
        data["calls"] = [
            dict(
                zip(
                    (
                        "model",
                        "pricing",
                        "state",
                        "usage",
                        "latency_ms",
                        "cost_usd",
                        "search_cost_usd",
                        "error",
                        "phase",
                    ),
                    call,
                    strict=True,
                )
            )
            for call in calls
        ]
        for call_data in data["calls"]:
            call_data["usage"] = json.loads(call_data["usage"]) if call_data["usage"] else None
        data["call"] = data["calls"][0] if data["calls"] else None
        if visible_only and not await self.db.one(
            VISIBLE_RESEARCH + " AND r.id=? AND r.bot_id=?", (research_id, bot)
        ):
            return None
        return data

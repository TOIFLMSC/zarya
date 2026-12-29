"""Loopback-only external panel with its own HTTP and authentication boundary."""

import asyncio
import hmac
import json
import os
import re
import secrets
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zarya.activity import ACTIVITY_BUCKET_MINUTES, overview_activity
from zarya.config import Config
from zarya.dialogue import DialogueEngine
from zarya.models import DialogueSearch
from zarya.portal_auth import (
    COOKIE,
    STEP_COOKIE,
    STEP_SECONDS,
    TRUST,
    Confirm,
    Password,
    Pin,
    PortalAuth,
)
from zarya.prompts import MAX_BYTES as MAX_PROMPT_BYTES
from zarya.security import Sessions
from zarya.telegram_runtime import TelegramRuntime

HEADERS = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}
POST = {
    "/panel/dialogues/search",
    "/access/login",
    "/access/confirm",
    "/access/unlock",
    "/access/resume",
    "/access/active",
    "/access/lock",
    "/access/logout",
    "/access/revoke",
    "/api/dialogues/search",
}
GET = {"/access/state", "/access/devices", "/api/overview/activity", "/api/dialogues"}
LIMIT = 4096

# Only these existing, read-only handlers are shared. Never mount the admin app.
PANEL_READ = {
    "/api/status", "/api/settings", "/api/telegram", "/api/telegram/access",
    "/api/overview/activity", "/api/operations", "/api/behavior", "/api/integrations",
    "/api/memory", "/api/memory/chats/{chat_id}", "/api/memory/chats/{chat_id}/context",
    "/api/media-library", "/api/media/{run_id}",
    "/api/research", "/api/research/{research_id}", "/api/photos/{batch_id}",
}
PANEL_PATH = re.compile(
    r"/panel/(?:status|settings|telegram(?:/access)?|overview/activity|operations|behavior|"
    r"integrations|memory(?:/chats/-?[1-9][0-9]{0,18}(?:/context)?)?|media-library|"
    r"research(?:/[1-9][0-9]{0,17})?|photos/[1-9][0-9]{0,17}|"
    r"media/[1-9][0-9]{0,17}|dialogues(?:/[1-9][0-9]{0,17})?)"
)
PANEL_ACTIONS = {
    ("GET", "/api/photos/images/{item_id}"): frozenset({"originals"}),
    ("GET", "/api/media/{run_id}/frames/{index}"): frozenset({"originals"}),
    ("GET", "/api/memory/chats/{chat_id}/graph/vault"): frozenset({"export"}),
    ("GET", "/api/configuration"): frozenset({"configuration"}),
    ("GET", "/api/configuration/prompts"): frozenset({"configuration"}),
    ("GET", "/api/configuration/drafts/{draft_id}"): frozenset({"configuration"}),
    ("POST", "/api/configuration/prompts"): frozenset({"configuration_apply"}),
    ("POST", "/api/configuration/drafts/{draft_id}"): frozenset({"configuration_apply"}),
    ("POST", "/api/configuration/rollback"): frozenset({"configuration_apply"}),
    ("POST", "/api/configuration/scan"): frozenset({"configuration_sync"}),
    ("GET", "/api/obsidian"): frozenset({"obsidian"}),
    ("POST", "/api/obsidian/scan"): frozenset({"obsidian_sync"}),
    ("POST", "/api/obsidian/changes/{change_id}"): frozenset({"obsidian_edit"}),
    ("POST", "/api/obsidian/history/{command_id}/undo"): frozenset({"obsidian_edit"}),
    ("PUT", "/api/settings"): frozenset({"settings", "behavior"}),
    ("POST", "/api/telegram/access"): frozenset({"telegram"}),
    ("PUT", "/api/telegram/message-batches"): frozenset({"telegram"}),
    ("POST", "/api/telegram/dismiss"): frozenset({"telegram"}),
    ("PUT", "/api/behavior/groups/{chat_id}"): frozenset({"behavior"}),
    ("POST", "/api/behavior/moods/{chat_id}/reset"): frozenset({"behavior"}),
    ("POST", "/api/behavior/stop"): frozenset({"stop"}),
    ("POST", "/api/memory/facts/{fact_id}"): frozenset({"memory", "memory_delete", "memory_share"}),
    ("POST", "/api/dialogues/replay"): frozenset({"recorded", "paid"}),
    ("PUT", "/api/operations/preferences"): frozenset({"operations"}),
    ("PUT", "/api/operations/reviews/{case}"): frozenset({"operations"}),
    ("PUT", "/api/integrations/vpn-switcher"): frozenset({"integration"}),
    ("POST", "/api/integrations/vpn-switcher/preview"): frozenset({
        "notifications", "notifications_paid",
    }),
}
ACTION_PATH = {
    "GET": re.compile(
        r"/panel/(?:photos/images/[1-9][0-9]{0,17}|media/[1-9][0-9]{0,17}/frames/[0-9]{1,2}|"
        r"memory/chats/-?[1-9][0-9]{0,18}/graph/vault|obsidian|"
        r"configuration(?:/prompts|/drafts/[a-f0-9-]{36})?)"
    ),
    "PUT": re.compile(
        r"/panel/(?:settings|telegram/message-batches|behavior/groups/-[1-9][0-9]{0,15}|"
        r"operations/(?:preferences|reviews/[a-zA-Z0-9_-]{1,64})|integrations/vpn-switcher)"
    ),
    "POST": re.compile(
        r"/panel/(?:telegram/(?:access|dismiss)|behavior/(?:stop|moods/-?[1-9][0-9]{0,15}/reset)|"
        r"memory/facts/[1-9][0-9]{0,17}|dialogues/replay|integrations/vpn-switcher/preview|"
        r"configuration/(?:scan|prompts|rollback|drafts/[a-f0-9-]{36})|"
        r"obsidian/(?:scan|changes/[a-f0-9-]{36}|history/[a-f0-9-]{36}/undo))"
    ),
}


def diagnostics(snapshot: dict[str, Any]) -> dict[str, Any]:
    # Match the fields rendered by the shipped client. Never forward a raw snapshot.
    def fields(value: dict[str, Any], keys: str) -> dict[str, Any]:
        return {key: value[key] for key in keys.split() if key in value}

    def rows(value: list[dict[str, Any]], keys: str) -> list[dict[str, Any]]:
        return [fields(row, keys) for row in value]

    result: dict[str, Any] = {}
    if budget := snapshot.get("context_budget"):
        data = fields(
            budget, "version model profile context_limit output_limit output_reserve "
            "safety_margin input_budget estimate unknown_input stage state decision "
            "provider_attempted",
        )
        source = budget.get("profile_source")
        if isinstance(source, str) and re.fullmatch(
            r"https://developers.openai.com/api/docs/models/[a-z0-9.-]+", source
        ):
            data["profile_source"] = source
        data["sections"] = rows(budget.get("sections", []), "kind count bytes estimate")
        data["excluded"] = rows(budget.get("excluded", []), "kind count reason")
        data["api_count"] = fields(
            budget.get("api_count", {}), "state tokens error latency_ms attempted cost_usd"
        )
        result["context_budget"] = data
    if participants := snapshot.get("participant_context"):
        data = fields(
            participants, "algorithm limit current_included characters reply_chain_truncated"
        )
        data["participants"] = []
        for person in participants.get("participants", []):
            entry = fields(
                person, "sender_id name reason available human_messages assistant_messages "
                "summarized_messages original_messages",
            )
            if summary := person.get("summaries"):
                coverage = fields(
                    summary, "enabled block_size covered_ids original_ids fresh_ids raw_reasons"
                )
                coverage["blocks"] = rows(
                    summary.get("blocks", []), "id state summary error_code created_at "
                    "full_window used_ids model settings_version call_state cost_usd latency_ms",
                )
                originals = summary.get("blocks", [])
                for block, original in zip(coverage["blocks"], originals, strict=True):
                    usage = original.get("usage")
                    if isinstance(usage, dict):
                        block["usage"] = {
                            key: value for key, value in usage.items()
                            if key in {"input_tokens", "output_tokens", "total_tokens"}
                            and type(value) is int and value >= 0
                        }
                    block["manifest"] = rows(
                        original.get("manifest", []), "message_id event_id received_at"
                    )
                entry["summaries"] = coverage
            data["participants"].append(entry)
        result["participant_context"] = data
    if topic := snapshot.get("topic_context"):
        result["topic_context"] = rows(topic, "message_id event_id name text forwarded received_at")
    if task := snapshot.get("task_state"):
        result["task_state"] = {"fields": rows(task.get("fields", []), "kind message_id quote")}
    if retrieval := snapshot.get("retrieval"):
        data = fields(
            retrieval, "algorithm mode epoch load_ms legacy_ms graph_ms semantic_ms fallback capped"
        )
        data["candidates"] = fields(retrieval.get("candidates", {}), "facts episodes")
        for key in ("legacy", "graph", "semantic"):
            if selection := retrieval.get(key):
                entry = fields(selection, "conflicts reply_messages chars")
                entry["facts"] = rows(selection.get("facts", []), "id version reasons")
                entry["episodes"] = rows(selection.get("episodes", []), "id reasons")
                data[key] = entry
        result["retrieval"] = data
    if avatar := snapshot.get("avatar_profile"):
        data = fields(
            avatar, "user_id name available_count analysed_indices has_more list_changed "
            "listing_truncated state error",
        )
        if observations := avatar.get("observations"):
            data["observations"] = fields(observations, "descriptions uncertainty")
        result["avatar_profile"] = data
    return result


class DeviceTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{22}$")


def trust(response: Response, device: str, token: str) -> Response:
    response.set_cookie(
        COOKIE + device, token, max_age=TRUST, secure=True, httponly=True, samesite="strict"
    )
    return response


class Portal:
    def __init__(self, config: Config, dialogue: DialogueEngine, telegram: TelegramRuntime):
        self.host = config.portal_host
        self.web = config.web_dir / "portal"
        self.client: dict[str, str] = {}
        if config.portal_host:
            index = (config.web_dir / "index.html").read_text(encoding="utf-8")
            for key, ext in (("script", "js"), ("style", "css")):
                matches = re.findall(rf'"/assets/(index-[a-zA-Z0-9_-]+\.{ext})"', index)
                if len(matches) != 1:
                    raise RuntimeError("Проверьте сборку основной панели")
                asset = config.web_dir / "assets" / matches[0]
                if asset.is_symlink() or not asset.is_file():
                    raise RuntimeError("Проверьте сборку основной панели")
                self.client[key] = "/assets/" + matches[0]
        self.dialogue = dialogue
        self.telegram = telegram
        self.auth = PortalAuth(dialogue.db)
        self.panel_app = FastAPI(
            docs_url=None, openapi_url=None, redoc_url=None, redirect_slashes=False
        )
        self.panel_capability = object()
        self.permissions = config.portal_permissions
        self.csrf_secret = secrets.token_bytes(32)

    def csrf(self, grant: str) -> str:
        return hmac.digest(self.csrf_secret, grant.encode("ascii"), "sha256").hex()

    def asset(self, path: str) -> Path | None:
        if path == "/":
            return self.web / "portal.html"
        if re.fullmatch(r"/assets/[a-zA-Z0-9_-]+\.(?:js|css|png|ico)", path):
            if path in self.client.values():
                return self.web.parent / path[1:]
            return self.web / path[1:]
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            response = await self.route(request)
        except HTTPException as exc:
            response = Response(status_code=exc.status_code)
        except (ValidationError, ValueError, ClientDisconnect):
            response = Response(status_code=400)
        except Exception:
            response = Response(status_code=503)
        response.headers.update(HEADERS)
        await response(scope, receive, send)

    async def route(self, request: Request) -> Response:
        h = request.headers
        path = request.scope["path"]
        origin = "https://" + self.host
        if (
            h.getlist("host") != [self.host]
            or h.getlist("origin") not in ([], [origin])
            or (
                h.getlist("sec-fetch-site") not in ([], ["none"], ["same-origin"])
                and not (
                    request.method == "GET"
                    and path == "/"
                    and h.getlist("sec-fetch-site") in (["same-site"], ["cross-site"])
                    and h.getlist("sec-fetch-mode") == ["navigate"]
                    and h.getlist("sec-fetch-dest") == ["document"]
                )
            )
            or "authorization" in h
            or "upgrade" in h
            or len(h.getlist("x-zarya-window")) > 1
        ):
            raise HTTPException(403)
        body = b"{}"
        action = (
            self.permissions and request.method in ACTION_PATH
            and ACTION_PATH[request.method].fullmatch(path) is not None
        )
        panel = action or (request.method == "GET" and PANEL_PATH.fullmatch(path) is not None) or (
            request.method == "POST" and path == "/panel/dialogues/search"
        )
        if panel and h.getlist("x-zarya") != ["1"]:
            raise HTTPException(403)
        if panel and len(request.scope["query_string"]) > LIMIT:
            raise HTTPException(413)
        if request.method == "GET":
            asset = self.asset(path)
            if asset:
                if asset.is_symlink() or not asset.is_file():
                    raise HTTPException(404)
                return FileResponse(asset)
            if not panel and path not in GET and not re.fullmatch(
                r"/api/dialogues/[1-9][0-9]{0,17}", path
            ):
                raise HTTPException(404)
        elif action or (request.method == "POST" and path in POST):
            if (
                h.getlist("origin") != [origin]
                or h.getlist("x-zarya") != ["1"]
                or h.getlist("content-type") != ["application/json"]
            ):
                raise HTTPException(403)
            limit = 32768 if action else LIMIT
            if path == "/panel/configuration/prompts":
                limit = MAX_PROMPT_BYTES * 3 + 4096
            lengths = h.getlist("content-length")
            if lengths and (
                len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
                or int(lengths[0]) > limit
            ):
                raise HTTPException(413)
            buffer = bytearray()
            async for part in request.stream():
                if len(buffer) + len(part) > limit:
                    raise HTTPException(413)
                buffer.extend(part)
            body = bytes(buffer)
        else:
            raise HTTPException(404)

        cookies = {
            name: value
            for name, value in request.cookies.items()
            if re.fullmatch(COOKIE + r"[a-zA-Z0-9_-]{22}", name)
        }
        grant = h.get("x-zarya-window", "")
        token = await self.auth.select_cookie(cookies)
        if path == "/access/logout":
            target = DeviceTarget.model_validate_json(body).id
            await self.auth.logout(cookies.get(COOKIE + target, ""), target)
            # A delayed response must not overwrite a new login in another tab.
            return JSONResponse({})
        if path == "/access/state":
            mode = "pin" if await self.auth.device(token) else "login"
            if grant and mode == "pin":
                await self.auth.require(token, grant)
                mode = "open"
                state: dict[str, object] = {"mode": mode}
                if self.client:
                    state["client"] = self.client
                if self.permissions:
                    state.update(csrf=self.csrf(grant), permissions=sorted(self.permissions))
                return JSONResponse(state)
            return JSONResponse({"mode": mode})
        browser = request.cookies.get(STEP_COOKIE, "")
        if path in ("/access/login", "/access/confirm") and not re.fullmatch(
            r"[a-zA-Z0-9_-]{43}", grant
        ):
            raise HTTPException(401)
        if path == "/access/login":
            data = Password.model_validate_json(body)
            step, binding = await self.auth.begin(token, browser, grant, data)
            response = JSONResponse({"step": step})
            response.set_cookie(
                STEP_COOKIE,
                binding,
                max_age=STEP_SECONDS,
                secure=True,
                httponly=True,
                samesite="strict",
            )
            return response
        if path in ("/access/confirm", "/access/unlock"):
            pin = (Confirm if path == "/access/confirm" else Pin).model_validate_json(body)
            agent = h.get("user-agent", "")
            token, grant, device = await self.auth.authenticate(
                token, pin, agent, cookies, browser, grant
            )
            response = JSONResponse({"window": grant, "device": device})
            if isinstance(pin, Confirm):
                response.delete_cookie(STEP_COOKIE, secure=True, httponly=True, samesite="strict")
                for stale in cookies:
                    response.delete_cookie(stale, secure=True, httponly=True, samesite="strict")
            return trust(response, device, token)

        device = await self.auth.require(token, grant)
        if path == "/access/lock":
            self.auth.windows.pop(Sessions.key(grant), None)
            return JSONResponse({})
        if path == "/access/resume":
            # A reload consumes the old capability exactly once, without extending trust.
            self.auth.windows.pop(Sessions.key(grant), None)
            return JSONResponse({"window": self.auth.issue(device), "device": device})
        if path == "/access/active":
            await self.auth.active(device, grant)
            return trust(JSONResponse({}), device, token)
        if path == "/access/revoke":
            target = DeviceTarget.model_validate_json(body).id
            await self.auth.revoke(device, target)
            return JSONResponse({})
        if path == "/access/devices":
            result: object = await self.auth.devices(device)
        elif panel:
            if action and request.method != "GET":
                csrf = h.getlist("x-csrf-token")
                if len(csrf) != 1 or not hmac.compare_digest(
                    csrf[0].encode(), self.csrf(grant).encode()
                ):
                    raise HTTPException(403)
            panel_response = await self.panel_read(request, body)
            await self.auth.require(token, grant)
            return panel_response
        else:
            result = await self.read(path, request, body)
        # A concurrent lock, logout or device revocation must fence a slow read.
        await self.auth.require(token, grant)
        return JSONResponse(result)

    async def panel_read(self, request: Request, body: bytes) -> Response:
        path = request.scope["path"].removeprefix("/panel/")
        if path == "dialogues/search":
            return JSONResponse(await self.listing(
                DialogueSearch.model_validate_json(body), panel=True
            ))
        if path == "dialogues":
            query = DialogueSearch.model_validate(dict(request.query_params))
            return JSONResponse(await self.listing(query, panel=True))
        if request.method == "GET" and path.startswith("dialogues/"):
            run_id = int(path.split("/")[1])
            item = await self.dialogue.details(run_id)
            bot = self.telegram.bot
            if (
                not item or not bot or item["bot_id"] != str(bot["id"])
                or item["mode"] not in self.panel_modes or item["state"] == "cancelled"
                or item["snapshot"].get("invalidated")
            ):
                raise HTTPException(404)
            return JSONResponse(self.dialogue_view(item))
        scope = {
            **request.scope,
            "path": "/api/" + path,
            "state": {"panel_capability": self.panel_capability},
            "headers": [
                (b"host", self.host.encode("ascii")), (b"content-type", b"application/json")
            ],
        }
        # Buffer bounded replies until the outer boundary rechecks the device and window.
        # This router contains only explicitly selected handlers, no local middleware.
        status = 503
        media_type = ""
        data = bytearray()

        async def receive() -> Message:
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: Message) -> None:
            nonlocal status, media_type
            if message["type"] == "http.response.start":
                status = message["status"]
                media_type = dict(message.get("headers", [])).get(b"content-type", b"").decode()
            elif message["type"] == "http.response.body":
                data.extend(message.get("body", b""))
                if len(data) > 32 * 1024 * 1024:
                    raise HTTPException(413)

        await self.panel_app(scope, receive, send)
        if status in {400, 409, 422, 429}:
            return JSONResponse({"detail": "Проверьте данные и актуальность версии."}, status)
        if status != 200:
            raise HTTPException(404 if status == 405 else status)
        if request.method == "GET" and media_type != "application/json":
            if path.endswith("/vault") and media_type == "application/zip":
                return Response(bytes(data), media_type=media_type, headers={
                    "Content-Disposition": 'attachment; filename="zarya-memory-vault.zip"'
                })
            if media_type in {"image/jpeg", "image/png", "image/webp"}:
                return Response(bytes(data), media_type=media_type)
            raise HTTPException(404)
        if path == "dialogues/replay":
            return JSONResponse(self.dialogue_view(json.loads(data)))
        if path in {"configuration", "obsidian"}:
            result = json.loads(data)
            result["path"] = None
            if result["error"]:
                result["error"] = "Проверьте состояние локальной синхронизации"
            if path == "obsidian":
                fields = {
                    "id", "chat_id", "fact_id", "state", "created_at", "before_text",
                    "proposed_text", "current_text", "current_version", "after_text",
                    "origin", "can_undo",
                }
                for key in ("changes", "history"):
                    records = []
                    for item in result[key]:
                        record = {k: v for k, v in item.items() if k in fields}
                        if item.get("reason") in (
                            "Служебные поля и автоматически созданные заметки менять нельзя",
                            "Запись изменилась после выгрузки",
                            "Запись изменилась",
                            "Текст должен содержать 1–500 символов; формат заметки повреждён",
                        ):
                            record["reason"] = item["reason"]
                        records.append(record)
                    result[key] = records
            return JSONResponse(result)
        return Response(bytes(data), media_type="application/json")

    def dialogue_view(self, item: dict[str, Any]) -> dict[str, Any]:
        # The original detail view needs the recorded messages, not the
        # instructions, raw model input, retrieval trace or replay material.
        snapshot = item["snapshot"]
        if item["call"]:
            item["call"].pop("request_id", None)
        settings = snapshot.get("settings") or {}
        item["snapshot"] = {
            "settings": {"reasoning": settings.get("reasoning")},
            "uses_group_history": bool(snapshot.get("group_history")),
            "group_history": {"plan": {
                "attribution": bool(snapshot["group_history"].get("plan", {}).get("attribution"))
            }} if isinstance(snapshot.get("group_history"), dict) else None,
            "settings_version": snapshot.get("settings_version"),
            "owner": "owner" in self.permissions and bool(snapshot.get("owner")),
            "context": [
                {k: msg[k] for k in (
                    "text", "name", "sender_id", "role", "block_id", "source_ids",
                    "message_id", "thread_id",
                ) if k in msg}
                for msg in snapshot.get("context") or []
                if isinstance(msg, dict) and msg.get("role") in {"user", "assistant", "summary"}
            ],
            "verbatim_quote": bool(snapshot.get("verbatim_quote")),
            "invalidated": bool(snapshot.get("invalidated")),
            "incoming": {
                k: snapshot["incoming"].get(k) for k in ("text", "sender_id", "message_id")
            },
            "current_messages": [
                {k: msg.get(k) for k in ("text", "event_id", "message_id")}
                for msg in snapshot.get("current_messages") or []
            ] or None,
        }
        if "diagnostics" in self.permissions:
            item["snapshot"].update(diagnostics(snapshot))
        return {
            k: item[k] for k in ("id", "chat_id", "thread_id", "trigger", "state",
                                 "created_at", "response", "snapshot", "mode", "error",
                                 "parts", "typing", "timing", "call")
        }

    @property
    def panel_modes(self) -> frozenset[str]:
        return frozenset({"live"}) | (self.permissions & {"recorded", "paid"})

    async def listing(self, search: DialogueSearch, *, panel: bool = False) -> dict[str, Any]:
        bot = str(self.telegram.bot["id"]) if self.telegram.bot else None
        return await self.dialogue.listing(
            search.page, search.scope, bot, query=search.query,
            visible_modes=self.panel_modes if panel else frozenset({"live"}),
            errors_only=search.errors_only, run_id=search.run_id,
        )

    async def read(self, path: str, request: Request, body: bytes) -> dict[str, Any]:
        bot = str(self.telegram.bot["id"]) if self.telegram.bot else None
        if path == "/api/overview/activity":
            period = int(request.query_params.get("period", "60"))
            if period not in ACTIVITY_BUCKET_MINUTES:
                raise HTTPException(400)
            activity = await overview_activity(self.dialogue.db, bot or "", period_minutes=period)
            return {
                "minutes": [
                    {k: point[k] for k in ("time", "requests", "attachments")}
                    for point in activity["minutes"]
                ],
            }
        if path in ("/api/dialogues", "/api/dialogues/search"):
            search = (
                DialogueSearch.model_validate_json(body)
                if path.endswith("/search")
                else DialogueSearch.model_validate(dict(request.query_params))
            )
            listing = await self.listing(search)
            return {
                "total": listing["total"],
                "items": [
                    {k: item[k] for k in ("id", "chat_id", "chat_title", "created_at", "input")}
                    for item in listing["items"]
                ],
            }
        run_id = int(path.rsplit("/", 1)[1])
        return await self.detail(run_id, bot)

    async def detail(self, run_id: int, bot: str | None) -> dict[str, Any]:
        row = await self.dialogue.db.one(
            "SELECT json_extract(snapshot,'$.incoming.text'),response,created_at,"
            "json_extract(snapshot,'$.current_messages') FROM dialogue_runs "
            "WHERE id=? AND bot_id=? AND mode='live' AND state!='cancelled' "
            "AND NOT COALESCE(json_extract(snapshot,'$.invalidated'),0)",
            (run_id, bot),
        )
        if not row:
            raise HTTPException(404)
        messages = json.loads(row[3]) if row[3] else []
        return {
            "created_at": row[2],
            "messages": [m["text"] for m in messages if isinstance(m.get("text"), str)]
            or [row[0] or ""],
            "response": row[1],
        }


class Listener(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # Only the main server handles shutdown signals.
        yield


@asynccontextmanager
async def serve_portal(config: Config, portal: ASGIApp) -> AsyncIterator[None]:
    if not config.portal_host:
        yield
        return
    if (
        config.dev_ui
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", config.portal_host)
        or not 1 <= config.portal_port <= 65535
        or config.portal_port == config.port
        or not (config.web_dir / "portal" / "portal.html").is_file()
    ):
        raise RuntimeError("Проверьте адрес, порт и сборку внешней панели")
    server = Listener(
        uvicorn.Config(
            portal,
            host="127.0.0.1",
            port=config.portal_port,
            proxy_headers=False,
            ws="none",
            access_log=False,
            lifespan="off",
            timeout_graceful_shutdown=5,
        )
    )
    with socket.socket() as listener:
        if os.name == "posix":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", config.portal_port))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("Внешняя панель не запущена")
                await asyncio.sleep(0.02)
            yield
        finally:
            server.should_exit = True
            await task

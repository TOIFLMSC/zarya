"""Validate reply ancestry as a DAG, independently of memory's depth bound."""

import hashlib
import json
import time
from typing import Any

import aiosqlite

from zarya.memory_read import MemoryRead
from zarya.participant_context import RETENTION, valid_participant_sources

SENT_PART = (
    "SELECT m.received_at FROM outbox o "
    "CROSS JOIN dialogue_runs r ON r.id=? AND r.job_id=o.job_id "
    "JOIN jobs j ON j.id=r.job_id JOIN research_messages source "
    "ON source.bot_id=r.bot_id AND source.chat_id=r.chat_id "
    "AND source.message_id=r.message_id AND source.event_id=j.event_id "
    "AND source.access_version=o.access_version JOIN recent_messages m "
    "ON m.bot_id=o.bot_id AND m.chat_id=o.chat_id AND m.message_id=o.message_id "
    "WHERE o.id=? AND o.bot_id=? AND o.chat_id=? AND o.access_version=? AND o.state='sent' "
    "AND r.mode='live' AND r.state='completed' AND m.role='assistant' "
    "AND json_extract(o.payload,'$.text')=m.text"
)


async def valid(
    conn: aiosqlite.Connection,
    bot: str,
    snapshot: dict[str, Any],
    *,
    read: MemoryRead | None = None,
    depth: int = 0,
) -> bool:
    refs = snapshot.get("context_refs")
    if snapshot.get("invalidated"):
        return False
    if refs is None:
        return True
    if read is None:
        with MemoryRead(conn) as scoped:
            return await valid(conn, bot, snapshot, read=scoped, depth=depth)
    try:
        chat, grant = snapshot["retrieval_chat_id"], snapshot["source_access_version"]
        access = await read.one(
            conn,
            "SELECT state,version,member_state FROM telegram_access "
            "WHERE bot_id=? AND subject_id=?",
            (bot, chat),
        )
        if (
            not access
            or access[0] != "approved"
            or access[1] != grant
            or access[2]
            in {
                "left",
                "kicked",
                "migrated",
            }
        ):
            return False
        roots = {r["run_id"] for r in refs["assistants"]}
        if roots and max(roots) >= snapshot.get("context_run_id", max(roots) + 1):
            return False
        parents = []
        edges: dict[int, set[int]] = {}
        if roots:
            parents = await read.all(
                conn,
                "WITH RECURSIVE ancestors(id) AS (SELECT value FROM json_each(?) UNION "
                "SELECT e.parent_run_id FROM context_run_edges e JOIN ancestors a ON e.run_id=a.id)"
                " SELECT r.id,r.bot_id,r.chat_id,r.mode,r.state,json_remove(r.snapshot,"
                "'$.request','$.context','$.settings','$.research','$.retrieval',"
                "'$.participant_context','$.context_budget','$.question_text',"
                "'$.behavior','$.incoming') "
                "FROM dialogue_runs r JOIN ancestors a ON a.id=r.id ORDER BY r.id",
                (json.dumps(sorted(roots)),),
            )
            if not roots <= {r[0] for r in parents}:
                return False
            for child, parent_id in await read.all(
                conn,
                "SELECT run_id,parent_run_id FROM context_run_edges WHERE run_id IN "
                "(SELECT value FROM json_each(?))",
                (json.dumps([r[0] for r in parents]),),
            ):
                edges.setdefault(child, set()).add(parent_id)
        documents = [(None, snapshot)]
        for rid, parent_bot, parent_chat, mode, state, raw in parents:
            parent = json.loads(raw)
            if (
                parent_bot != bot
                or parent_chat != chat
                or mode != "live"
                or state != "completed"
                or parent.get("invalidated")
                or parent.get("source_access_version") != grant
            ):
                return False
            links = {r["run_id"] for r in parent.get("context_refs", {}).get("assistants", [])}
            stored = edges.get(rid, set())
            if links != stored or any(p >= rid for p in links):
                return False
            documents.append((rid, parent))
        humans: dict[int, dict[str, Any]] = {}
        parts: dict[int, dict[str, Any]] = {}
        media: dict[int, dict[str, Any]] = {}
        observations: set[int] = set()
        summaries: dict[int, str] = {}
        for _, document in documents:
            observations.update(
                ref["batch_id"] for ref in document.get("photo_refs", [])
                if ref.get("observation_only")
            )
            for r in document.get("context_refs", {}).get("humans", []):
                previous = humans.get(r["message_id"])
                if previous and previous != r:
                    return False
                humans[r["message_id"]] = r
            for r in document.get("context_refs", {}).get("assistants", []):
                parts[r["outbox_id"]] = r
            for r in document.get("context_refs", {}).get("media", []):
                media[r["id"]] = r
            for r in document.get("context_refs", {}).get("summaries", []):
                if r["id"] in summaries and summaries[r["id"]] != r["hash"]:
                    return False
                summaries[r["id"]] = r["hash"]
        cutoff = time.time() - RETENTION
        if not await valid_participant_sources(
            conn, bot, chat, grant, list(humans.values()), cutoff
        ):
            return False
        # The originals above cover every member of a digest album. Also check
        # that the observation is still available, including in a reply's ancestry.
        if observations:
            available = await read.all(
                conn,
                "SELECT id FROM photo_batches WHERE bot_id=? AND chat_id=? AND access_version=? "
                "AND id IN (SELECT value FROM json_each(?)) AND state IN ('completed','cache') "
                "AND result IS NOT NULL AND (SELECT COALESCE(json_extract(document,"
                "'$.photo_enabled'),1) FROM settings WHERE id=1)",
                (bot, chat, grant, json.dumps(sorted(observations))),
            )
            if len(available) != len(observations):
                return False
        summary_rows = (
            await read.all(
                conn,
                "SELECT id,result,manifest,media_refs FROM participant_summary_blocks "
                "WHERE id IN (SELECT value FROM json_each(?)) AND bot_id=? AND chat_id=? "
                "AND access_version=? AND state='completed' AND result IS NOT NULL",
                (json.dumps(sorted(summaries)), bot, chat, grant),
            )
            if summaries else []
        )
        if len(summary_rows) != len(summaries):
            return False
        for bid, text, manifest, summary_media in summary_rows:
            if hashlib.sha256(text.encode()).hexdigest() != summaries[bid] or any(
                humans.get(r["message_id"]) != r for r in json.loads(manifest)
            ):
                return False
            for r in json.loads(summary_media):
                media[r["id"]] = r
        for part in parts.values():
            sent = await read.one(
                conn, SENT_PART, (part["run_id"], part["outbox_id"], bot, chat, grant),
            )
            if not sent or sent[0] is None or sent[0] <= cutoff:
                return False
        from zarya.avatar_logic import valid as avatar_valid
        from zarya.media_logic import refs_valid
        from zarya.memory_context import valid_snapshot
        from zarya.source_material import valid as source_valid

        source_refs: dict[int, dict[str, Any]] = {}
        inherited_media: dict[int, dict[str, Any]] = dict(media)
        avatars = set()
        # New reply ancestry does not increment old memory dependency depth.
        for _rid, parent in documents[1:]:
            shallow = {k: v for k, v in parent.items() if k != "context_refs"}
            if not await valid_snapshot(conn, bot, shallow, read=read, depth=depth):
                return False
            for ref in parent.get("source_manifest", []):
                previous_source = source_refs.get(ref["message_id"])
                if previous_source and previous_source != ref:
                    return False
                source_refs[ref["message_id"]] = ref
            for ref in parent.get("media_refs", []):
                inherited_media[ref["id"]] = ref
            if parent.get("avatar_id"):
                avatars.add(parent["avatar_id"])
        if not await source_valid(
            conn, bot, chat, grant, list(source_refs.values()), read=read
        ) or not await refs_valid(conn, list(inherited_media.values())):
            return False
        for avatar in avatars:
            if not await avatar_valid(conn, avatar):
                return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


async def cascade_invalid(conn: aiosqlite.Connection) -> None:
    from zarya.source_material import purge

    await purge(
        conn,
        "id IN (SELECT e.run_id FROM context_run_edges e JOIN dialogue_runs p "
        "ON p.id=e.parent_run_id WHERE json_extract(p.snapshot,'$.invalidated')=1 "
        "OR p.state='cancelled')",
        (),
    )

"""Rebuild unpaid group dialogue attempts after unrelated Telegram edits."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite

from zarya.research_logic import valid_run
from zarya.source_material import valid as valid_material


@dataclass(frozen=True)
class ReplyRetry:
    job_id: int
    run_id: int | None
    research_id: int | None
    refs: list[dict[str, int]]


async def candidates(
    conn: aiosqlite.Connection, bot: str, chat: str, grant: int, edited_message_id: int
) -> list[ReplyRetry]:
    """Capture direct sources while old snapshots are still available for validation."""
    rows = await conn.execute_fetchall(
        "SELECT j.id,r.id,r.snapshot,rr.id,rr.state,rr.manifest,j.event_id,"
        "json_extract(j.payload,'$.message_id'),"
        "json_extract(j.payload,'$.retry_preflight_refs') "
        "FROM jobs j JOIN events e ON e.id=j.event_id "
        "LEFT JOIN dialogue_runs r ON r.job_id=j.id "
        "LEFT JOIN model_calls c ON c.run_id=r.id "
        "LEFT JOIN research_runs rr ON rr.job_id=j.id "
        "WHERE e.bot_id=? AND e.chat_id=? AND j.access_version=? AND e.disposition='accepted' "
        "AND j.state IN ('running','pending') "
        "AND j.kind='telegram' AND json_extract(j.payload,'$.scope')='group' "
        "AND json_extract(j.payload,'$.trigger') IN ('name','mention','reply') "
        "AND NOT COALESCE(json_extract(j.payload,'$.service_reply'),0) "
        "AND COALESCE(json_type(e.payload,'$.edited_message.text'),"
        "json_type(e.payload,'$.message.text'))='text' "
        "AND NOT EXISTS (SELECT 1 FROM text_batches b WHERE b.job_id=j.id) "
        "AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.job_id=j.id) "
        "AND ((j.state='running' AND r.mode='live' AND r.state='generating' "
        "AND c.operation='preflight' AND c.state='started' "
        "AND NOT EXISTS (SELECT 1 FROM model_calls t WHERE t.context_count_run_id=r.id)) "
        "OR (j.state='pending' AND r.id IS NULL "
        "AND (rr.state='completed' OR json_type(j.payload,'$.retry_preflight_refs')='array')))",
        (bot, chat, grant),
    )
    result = []
    for row in rows:
        job, run, document, research, research_state, manifest, event, message_id, queued_refs = row
        snapshot = json.loads(document) if run is not None else {}
        if any(
            snapshot.get(key)
            for key in (
                "invalidated", "media_refs", "photo_refs", "avatar_id",
                "group_history", "current_messages",
            )
        ):
            continue
        refs = [{"message_id": message_id, "event_id": event}]
        other_refs = (
            snapshot.get("source_manifest", [])
            + json.loads(queued_refs or "[]")
            + json.loads(manifest or "[]")
        )
        for ref in other_refs:
            if ref not in refs:
                refs.append(ref)
        if any(ref["message_id"] == edited_message_id for ref in refs):
            continue
        if await valid_material(conn, bot, chat, grant, refs) and (
            research is None or research_state == "completed" and await valid_run(conn, research)
        ):
            result.append(ReplyRetry(job, run, research, refs))
    return result


async def resume(conn: aiosqlite.Connection, retries: list[ReplyRetry]) -> None:
    for retry in retries:
        if retry.research_id is not None and not await valid_run(conn, retry.research_id):
            continue
        if retry.run_id is not None:
            old = await conn.execute(
                "UPDATE dialogue_runs SET job_id=NULL WHERE id=? AND state='cancelled' "
                "AND job_id IN (SELECT id FROM jobs WHERE id=? AND state='cancelled')",
                (retry.run_id, retry.job_id),
            )
            if old.rowcount != 1:
                continue
            # The old worker sees a terminal call and cannot finish or send this job.
            await conn.execute(
                "UPDATE model_calls SET state='cancelled',request_json=NULL,finished_at=?,"
                "cost_usd=0,error_code='context_changed' WHERE run_id=? "
                "AND state='started' AND operation='preflight'",
                (datetime.now(UTC).isoformat(), retry.run_id),
            )
        await conn.execute(
            "UPDATE jobs SET state='pending',lease_until=NULL,"
            "payload=json_set(payload,'$.retry_preflight_refs',json(?)) "
            "WHERE id=? AND state='cancelled'",
            (json.dumps(retry.refs), retry.job_id),
        )

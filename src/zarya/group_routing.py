"""Candidate group turns. Telegram proximity is evidence, never an address decision."""

import json
import time
from datetime import datetime
from typing import Any

import aiosqlite

from zarya import message_batches
from zarya.dialogue_logic import explicit_reply, topic_id
from zarya.source_material import FORWARD_QUESTION_WAIT, accepted, one
from zarya.telegram_content import forwarded


def edit_binding(data: dict[str, Any], mid: int) -> dict[str, Any]:
    """Preserve the series' audience guard but only the edited author's own post."""
    binding = {k: True for k in ("no_continuation", "tentative") if data.get(k)}
    if data.get("message_id") == mid and data.get("group_post"):
        return {**binding, "group_post": data["group_post"], "keep_addressed": True}
    return binding


async def attach(
    conn: aiosqlite.Connection,
    bot: str,
    chat: str,
    grant: int,
    event: int,
    post: dict[str, Any],
) -> None:
    sender = post.get("from") or {}
    if (
        not forwarded(post)
        or explicit_reply(post)
        or not sender.get("id")
        or sender.get("is_bot")
        or post.get("sender_chat")
        or type(post.get("date")) is not int
    ):
        return
    thread = topic_id(post)
    author = str(sender["id"])
    previous = await one(
        conn,
        "SELECT message_id,event_id FROM recent_messages WHERE bot_id=? AND chat_id=? "
        "AND thread_id IS ? AND sender_id=? AND role='user' AND message_id<? "
        "ORDER BY message_id DESC LIMIT 1",
        (bot, chat, thread, author, post["message_id"]),
    )
    if not previous:
        return
    mid, source = previous
    original = await accepted(conn, bot, chat, grant, mid)
    if not original or original[0] != source:
        return
    comment = original[1]
    if (
        not comment.get("text")
        or comment["text"].lstrip().startswith("/")
        or forwarded(comment)
        or explicit_reply(comment)
        or type(comment.get("date")) is not int
        or not 0 <= post["date"] - comment["date"] <= FORWARD_QUESTION_WAIT
    ):
        return
    member = await message_batches.member(conn, bot, chat, grant, comment)
    job = await one(
        conn,
        "SELECT j.id,j.state,j.payload,j.created_at FROM jobs j WHERE j.kind='telegram' "
        "AND j.access_version=? AND (j.id=? OR j.event_id=?) AND j.state!='cancelled' "
        "ORDER BY j.id DESC LIMIT 1",
        (grant, member[0] if member else None, source),
    )
    if not job:
        return
    jid, state, raw, created = job
    data = json.loads(raw)
    trigger = member[1] if member else data["trigger"]
    if (
        trigger not in {"name", "mention", "continuation", "ambient"}
        or data.get("service_reply")
        or data.get("group_post")
        or data.get("post_rebound")
        or data["sender_id"] != author
        or data["thread_id"] != thread
        or time.time() - datetime.fromisoformat(created).timestamp() > 60
    ):
        return
    if member and data["message_id"] != mid:
        # The final text belongs to this forward. Keep the earlier questions in their series.
        if not member[2]:
            return
        await message_batches.remove(conn, jid, mid)
        data = {
            "scope": "group",
            "chat_id": chat,
            "bot_username": data["bot_username"],
            "service_reply": False,
            "sender_id": author,
            "thread_id": thread,
            "trigger": trigger,
            "message_id": mid,
            "tentative": trigger == "continuation",
        }
        inserted = await conn.execute(
            "INSERT INTO jobs(kind,event_id,state,payload,created_at,access_version) "
            "VALUES ('telegram',?,'pending',?,?,?)",
            (source, json.dumps(data), created, grant),
        )
        jid = inserted.lastrowid
    elif await one(
        conn,
        "SELECT 1 FROM dialogue_runs WHERE job_id=? UNION ALL "
        "SELECT 1 FROM research_runs WHERE job_id=?",
        (jid, jid),
    ):
        # Both dialogue and research are unique per job. Retire the old composition
        # without reusing its search or sending a second reply after delivery.
        if await one(conn, "SELECT 1 FROM outbox WHERE job_id=? AND state!='pending'", (jid,)) or (
            not data.get("tentative")
            and await one(
                conn, "SELECT 1 FROM dialogue_runs WHERE job_id=? AND state='skipped'", (jid,)
            )
        ):
            return
        await conn.execute(
            "UPDATE jobs SET state='cancelled',kind='superseded_group_turn' WHERE id=?", (jid,)
        )
        await conn.execute("UPDATE outbox SET state='cancelled' WHERE job_id=?", (jid,))
        await conn.execute(
            "UPDATE research_runs SET state='cancelled',error_code='source_changed' "
            "WHERE job_id=? AND state IN ('queued','fetching','search_started')",
            (jid,),
        )
        if await one(
            conn,
            "SELECT 1 FROM model_calls WHERE (job_id=? OR request_job_id=?) AND state='unknown' "
            "UNION ALL SELECT 1 FROM research_runs WHERE job_id=? AND state='unknown'",
            (jid, jid, jid),
        ):
            return
        data["original_job_id"] = jid
        data["replaces_group_turn"] = jid
        data.pop("source_message_ids", None)
        inserted = await conn.execute(
            "INSERT INTO jobs(kind,event_id,state,payload,created_at,access_version) "
            "VALUES ('telegram',?,'pending',?,?,?)",
            (source, json.dumps(data), created, grant),
        )
        jid = inserted.lastrowid
    elif state not in {"pending", "running"} and not (state == "done" and data.get("tentative")):
        return
    if await one(
        conn,
        "SELECT 1 FROM model_calls WHERE (job_id=? OR request_job_id=?) AND state='unknown'",
        (jid, jid),
    ):
        return
    data.pop("group_history_intent", None)
    if data.get("tentative"):
        data["trigger"] = "continuation"
    data.pop("post_wait_until", None)
    data["group_post"] = {"message_id": post["message_id"], "event_id": event}
    data["keep_addressed"] = True
    await conn.execute(
        "UPDATE jobs SET payload=?,state=CASE WHEN state='done' THEN 'pending' ELSE state END "
        "WHERE id=?",
        (json.dumps(data), jid),
    )
    # Stop collecting neighbours now. freeze() locks revisions only on first claim.
    await conn.execute("UPDATE text_batches SET ready_at=0 WHERE job_id=?", (jid,))


async def neighbours(
    conn: aiosqlite.Connection,
    work: dict[str, Any],
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    """A bounded local view for the routing call only, with exact participant proofs."""
    bot, chat, grant = work["bot_id"], work["chat_id"], work["access_version"]
    mid = message["message_id"]
    excluded = {ref["message_id"] for ref in work["refs"]}
    recent = []
    work["neighbour_refs"] = []
    async with conn.execute(
        "SELECT r.message_id,r.event_id,r.sender_id,r.text,p.received_at FROM recent_messages r "
        "JOIN participant_messages p ON p.bot_id=r.bot_id AND p.chat_id=r.chat_id "
        "AND p.message_id=r.message_id AND p.event_id=r.event_id AND p.access_version=? "
        "WHERE r.bot_id=? AND r.chat_id=? AND r.thread_id IS ? AND r.role='user' "
        "AND r.message_id BETWEEN ? AND ? ORDER BY r.message_id DESC LIMIT 8",
        (grant, bot, chat, topic_id(message), mid - 12, mid + 3),
    ) as cursor:
        rows = list(await cursor.fetchall())
    for key, event, sender, text, received in reversed(rows):
        if key in excluded:
            continue
        original = await accepted(conn, bot, chat, grant, key)
        if not original or original[0] != event:
            continue
        ref = {"message_id": key, "event_id": event}
        work["refs"].append(ref)
        work["neighbour_refs"].append({**ref, "received_at": received})
        recent.append(
            {
                "id": key,
                "same_author": sender == str(message["from"]["id"]),
                "text": text[:320],
                "forwarded": forwarded(original[1]),
                "reply_to": explicit_reply(original[1]).get("message_id"),
            }
        )
    return recent

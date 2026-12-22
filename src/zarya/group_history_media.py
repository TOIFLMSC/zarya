"""Bounded, on-demand attachment evidence for the selected group conversation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import aiosqlite

from zarya.media_logic import DIGEST_MEDIA_LIMIT
from zarya.media_logic import valid as media_valid
from zarya.models import Settings
from zarya.photo_logic import SOURCE_ALREADY_ADMITTED

if TYPE_CHECKING:
    from zarya.media import MediaEngine
    from zarya.photos import PhotoEngine


# Reserve space before paying. Size includes JSON escaping and field names.
MAX_VOICE = 4_100
MAX_IMAGE = 3_900
MAX_VIDEO = MAX_VOICE + MAX_IMAGE
BUDGET = DIGEST_MEDIA_LIMIT * MAX_VIDEO


async def collect(
    conn: aiosqlite.Connection,
    bot: str,
    chat: str,
    grant: int,
    job: int,
    settings: Settings,
    version: int,
    media: MediaEngine | None,
    photos: PhotoEngine | None,
    entries: list[dict[str, Any]],
    refs: list[dict[str, Any]],
    payload: dict[str, Any],
    media_refs: list[dict[str, Any]],
    photo_refs: list[dict[str, Any]],
) -> bool:
    """Return True while workers prepare evidence. Never replace the original quote text."""
    selected = {
        ref["event_id"]: entry
        for ref, entry in zip(refs, entries, strict=True)
        if entry.get("attachment")
        in {"voice", "audio", "video", "video_note", "animation", "photo"}
    }
    if not selected:
        return False
    if not settings.media_enabled:
        media = None
    if not settings.photo_enabled:
        photos = None
    args = (bot, chat, grant, json.dumps(list(selected)))
    runs: dict[int, Any] = {}
    batches: dict[int, Any] = {}
    if media:
        async with conn.execute(
            "SELECT event_id,id,state,error_code,transcript,result FROM media_runs "
            "WHERE bot_id=? AND chat_id=? AND access_version=? "
            "AND event_id IN (SELECT value FROM json_each(?)) ORDER BY id",
            args,
        ) as cursor:
            runs = {r[0]: r async for r in cursor}
    if photos:
        async with conn.execute(
            "SELECT i.event_id,b.id,b.state,b.result FROM photo_batches b "
            "JOIN photo_items i ON i.batch_id=b.id "
            "WHERE b.bot_id=? AND b.chat_id=? AND b.access_version=? "
            "AND i.event_id IN (SELECT value FROM json_each(?)) "
            f"AND {SOURCE_ALREADY_ADMITTED} ORDER BY b.id",
            args,
        ) as cursor:
            batches = {r[0]: r async for r in cursor}

    # Freeze admission across worker wake-ups. Consider ready and new evidence
    # together, newest first, so older paid work never displaces newer results.
    admit = not payload.get("digest_media_selected")
    pending: list[int] = []
    new_media: list[int] = []
    new_photos: list[int] = []
    seen: set[int] = set()
    remaining = BUDGET
    for event, entry in reversed(selected.items()):
        if remaining <= 0:
            break
        mid = entry["message_id"]
        can_start = admit and len(new_media) + len(new_photos) < DIGEST_MEDIA_LIMIT
        evidence: dict[str, Any] = {}
        if entry["attachment"] == "photo":
            reservation = MAX_IMAGE
            batch = batches.get(event)
            if photos and remaining >= reservation:
                if not batch and can_start:
                    new_photos.append(mid)
                    remaining -= reservation
                elif batch and admit and batch[2] in {"queued", "downloading", "analyzing"}:
                    pending.append(mid)
                    remaining -= reservation
            if not photos or not batch or batch[2] not in {"completed", "cache"} or not batch[3]:
                continue
            bid = batch[1]
            if bid in seen or not await photos.valid(conn, bid):
                continue
            seen.add(bid)
            # A shared album observation cannot be split at a history/topic boundary.
            async with conn.execute(
                "SELECT event_id,message_id FROM photo_items WHERE batch_id=? ORDER BY message_id",
                (bid,),
            ) as cursor:
                members = list(await cursor.fetchall())
            if any(e not in selected or selected[e]["message_id"] != m for e, m in members):
                continue
            if len(members) > 1:
                evidence["album_messages"] = [m for _, m in members]
            visual = json.loads(batch[3])
            evidence_ref = {"batch_id": bid, "observation_only": True}
            destination = photo_refs
        else:
            reservation = MAX_VOICE if entry["attachment"] in {"voice", "audio"} else MAX_VIDEO
            run = runs.get(event)
            if (
                media
                and can_start
                and remaining >= reservation
                and (
                    not run
                    or run[2] in {"queued", "preparing", "transcribing", "analyzing"}
                    or (
                        run[2] == "unavailable"
                        and run[3] in {"request_media_limit", "stale_request"}
                    )
                )
            ):
                new_media.append(mid)
                remaining -= reservation
            if not media or not run or run[2] not in {"completed", "partial"}:
                continue
            if not await media_valid(conn, run[1]):
                continue
            if run[4]:
                evidence["transcript"] = run[4][:4000]
            visual = json.loads(run[5]) if run[5] else {}
            evidence_ref = {"id": run[1]}
            destination = media_refs
        # Only observations, never an answer to an unrelated earlier question.
        for field in ("observations", "visible_text", "uncertainty"):
            if visual.get(field):
                evidence[field] = visual[field][:1200]
        if not evidence:
            continue
        size = len(json.dumps(evidence, ensure_ascii=False))
        while size > reservation:
            # Even unusually escape-heavy text must fit the reserved share.
            longest = max(
                (k for k, v in evidence.items() if isinstance(v, str)),
                key=lambda k: len(evidence[k]),
            )
            evidence[longest] = evidence[longest][: len(evidence[longest]) // 2]
            size = len(json.dumps(evidence, ensure_ascii=False))
        if size > remaining:
            continue
        remaining -= size
        entry["media"] = evidence
        destination.append(evidence_ref)

    waiting = bool(
        media
        and new_media
        and await media.prepare(
            conn,
            job,
            bot,
            chat,
            "group",
            grant,
            new_media,
            settings,
            version,
            digest=True,
        )
    )
    if photos and new_photos:
        await photos.prepare_sources(
            conn,
            bot,
            chat,
            "group",
            grant,
            new_photos[::-1],
            settings,
            job_id=job,
            history=True,
        )
    if waiting or pending or new_photos:
        payload["digest_media_selected"] = True
        payload["source_message_ids"] = pending + new_photos
        return True
    return False

"""Persist the VPN Switcher exchange and reconcile the owner's Telegram messages."""

import hmac
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol

import aiosqlite
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from pydantic import BaseModel, ConfigDict, Field

from zarya.database import Database
from zarya.models import Settings

PATH = "/api/vpn/v1/exchange"
CALLBACK = "vpn1:"
HEARTBEAT = 45
OWNER = r"^[1-9][0-9]{0,15}$"
NAME = r"^[A-Za-z0-9_-]{1,48}$"
REVISION = r"^[0-9a-f]{32}$"
Label = Annotated[str, Field(min_length=1, max_length=80)]
Positive = Annotated[int, Field(gt=0, le=2**63 - 1)]
Reason = Annotated[str, Field(pattern=r"^[a-z_]{1,48}$")]
Status = Literal["accepted", "stale", "observation_only"]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Offer(WireModel):
    id: Positive
    revision: str = Field(pattern=REVISION)
    from_node: Label = Field(alias="from")
    to: Label


class Snapshot(WireModel):
    sequence: Positive
    event_head: int = Field(ge=0, le=2**63 - 1)
    observed: Positive
    valid_until: Positive
    main: Label
    health: Literal["up", "down", "unknown"]
    writable: bool
    offer: Offer | None


class SwitchResult(WireModel):
    health: Literal["up", "down", "unknown"]
    rollback: bool
    readback: bool
    restore_to: Label


class Event(WireModel):
    id: Positive
    sequence: Positive
    at: Positive
    kind: str = Field(pattern=r"^[a-z]+\.[a-z]+$")
    reason: Reason
    main: Label
    target: Label
    offer_id: int = Field(ge=0, le=2**63 - 1)
    command: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,48}$")
    result: SwitchResult | None = None


class Receipt(WireModel):
    id: str = Field(pattern=NAME)
    status: Status


class Exchange(WireModel):
    source: str = Field(pattern=NAME)
    owner: str = Field(pattern=OWNER)
    snapshot: Snapshot
    events: list[Event] = Field(max_length=20)
    receipt: Receipt | None


class VpnTransport(Protocol):
    async def send(self, chat_id: str, text: str, thread_id: int | None) -> int: ...
    async def vpn_edit(self, chat: str, message: int, text: str, callback: str | None) -> None: ...
    async def vpn_answer(self, callback: str, text: str) -> None: ...


class ExchangeConflict(Exception):
    pass


async def one(conn: aiosqlite.Connection, sql: str, data: tuple[object, ...]) -> Any:
    async with conn.execute(sql, data) as cur:
        return await cur.fetchone()


async def owner_id(conn: aiosqlite.Connection) -> str:
    setting = await one(conn, "SELECT document FROM settings WHERE id=1", ())
    return Settings.model_validate_json(setting[0]).owner_telegram_id or ""


def private_owner(message: dict[str, Any], sender: dict[str, Any], owner: str) -> bool:
    chat = message.get("chat") or {}
    return bool(
        owner
        and chat.get("type") == "private"
        and str(chat.get("id")) == owner
        and str(sender.get("id")) == owner
        and not sender.get("is_bot", False)
    )


def event_text(e: Event) -> str | None:
    titles = {
        "incident.opened": "Отказ маршрута MAIN",
        "incident.closed": "Доступ через MAIN восстановлен",
        "incident.exhausted": "Рабочих резервов нет",
        "switch.finished": "Результат переключения MAIN",
    }
    title = titles.get(e.kind)
    if title is None:
        return None
    reason = {
        "switch_verified": "Telegram и YouTube доступны через новый маршрут.",
        "original_restored": "Исходный маршрут восстановлен.",
        "approval_stale": "Условия перехода изменились.",
        "rollback_unconfirmed": "Откат не подтверждён.",
        "manual_change": "Обнаружена ручная правка. Переключения остановлены.",
        "wan_unconfirmed": "Прямой выход WAN не подтверждён.",
        "no_working_candidate": "Кандидаты не прошли итоговую проверку.",
        "candidate_failed": "Запрошенный узел не прошёл итоговую проверку.",
        "main_unknown": "Не удалось прочитать конфигурацию MAIN.",
        "main_recovered": "Исходный маршрут восстановился во время поиска.",
        "write_unconfirmed": "Запись URL не подтверждена.",
    }.get(e.reason, "")
    details = []
    if e.result and e.kind == "switch.finished":
        if e.result.rollback:
            details.append(f"Цель отката: {e.result.restore_to}.")
        if not e.result.readback:
            details.append("Текущая конфигурация неизвестна.")
        details.append(
            {
                "up": "Telegram и YouTube доступны через MAIN.",
                "down": "Проверка Telegram и YouTube через MAIN выявила отказ.",
                "unknown": "Доступность Telegram и YouTube через MAIN не подтверждена.",
            }[e.result.health]
        )
    when = datetime.fromtimestamp(e.at, UTC).strftime("%d.%m.%Y %H:%M UTC")
    return "\n".join(filter(None, [f"VPN · {title}", f"MAIN: {e.main}", reason, *details, when]))


class VpnBridge:
    def __init__(
        self, db: Database, source: str, token: str, clock: Callable[[], float] = time.time
    ):
        self.db = db
        self.source = source
        self.token = token
        self.clock = clock

    def authorize(self, authorization: str) -> bool:
        return hmac.compare_digest(authorization.encode(), ("Bearer " + self.token).encode())

    async def exchange(self, data: bytes) -> dict[str, object]:
        req = Exchange.model_validate_json(data)
        now = int(self.clock())
        s = req.snapshot
        ids = [event.id for event in req.events]
        if (
            req.source != self.source
            or s.observed > now + 120
            or s.valid_until > s.observed + 1800
            or ids != sorted(set(ids))
            or (ids and ids[-1] > s.event_head)
            or any(e.sequence > s.sequence or e.at > now + 120 for e in req.events)
            or (s.offer is not None and s.offer.id > s.sequence)
        ):
            raise ExchangeConflict
        document = s.model_dump_json(by_alias=True)
        async with self.db.transaction() as conn:
            if req.owner != await owner_id(conn):
                raise ExchangeConflict
            prev = await one(
                conn,
                "SELECT owner,ack,sequence,snapshot FROM vpn_state WHERE source=?",
                (self.source,),
            )
            if prev and (prev[0] != req.owner or s.sequence < prev[2]):
                raise ExchangeConflict
            if prev and s.sequence == prev[2]:
                old = Snapshot.model_validate_json(prev[3])
                # Identical observation may receive a renewed route attestation.
                if s.model_copy(update={"valid_until": old.valid_until}) != old:
                    raise ExchangeConflict
                if s.valid_until < old.valid_until:
                    document = prev[3]
            ack = int(prev[1]) if prev else 0
            if s.event_head < ack:
                raise ExchangeConflict
            for event in req.events:
                if event.id <= ack:
                    continue
                if event.id != ack + 1:
                    raise ExchangeConflict
                await conn.execute(
                    "INSERT INTO vpn_events VALUES (?,?,?,?,?)",
                    (self.source, event.id, event.offer_id, event.kind, event.model_dump_json()),
                )
                text = event_text(event)
                if text is not None:
                    await self._notice(conn, f"event:{event.id}", req.owner, None, text)
                if event.kind == "offer.accepted" and event.command:
                    await self._finish_command(
                        conn, req.owner, event.command, "accepted", event.offer_id
                    )
                ack = event.id
            await conn.execute(
                "INSERT INTO vpn_state VALUES (?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
                "ack=excluded.ack,sequence=excluded.sequence,snapshot=excluded.snapshot,"
                "received=excluded.received",
                (self.source, req.owner, ack, s.sequence, document, now),
            )
            if req.receipt:
                item = req.receipt
                await self._finish_command(conn, req.owner, item.id, item.status)
            # Catch up with the durable offer.accepted events before timing out an
            # unacknowledged click. The PC may have accepted it before disconnecting.
            if ack == s.event_head:
                async with conn.execute(
                    "SELECT id FROM vpn_commands "
                    "WHERE source=? AND owner=? AND result IS NULL AND expires<=?",
                    (self.source, req.owner, now),
                ) as cur:
                    expired = await cur.fetchall()
                for (command_id,) in expired:
                    await self._finish_command(conn, req.owner, command_id, "stale")
            command = await one(
                conn,
                "SELECT id,owner,offer_id,revision,expires FROM vpn_commands "
                "WHERE source=? AND owner=? AND result IS NULL AND expires>? "
                "ORDER BY rowid LIMIT 1",
                (self.source, req.owner, now),
            )
        fields = ("id", "owner", "offer_id", "revision", "expires")
        return {"ack": ack, "command": dict(zip(fields, command, strict=True)) if command else None}

    async def _finish_command(
        self,
        conn: aiosqlite.Connection,
        owner: str,
        command: str,
        status: Status,
        offer_id: int | None = None,
    ) -> None:
        changed = await conn.execute(
            "UPDATE vpn_commands SET result=? "
            "WHERE source=? AND id=? AND owner=? AND result IS NULL "
            "AND (? IS NULL OR offer_id=?)",
            (status, self.source, command, owner, offer_id, offer_id),
        )
        if changed.rowcount:
            text = {
                "accepted": "VPN · ПК принял подтверждение перехода.",
                "stale": "VPN · Предложение устарело. Действие отклонено.",
                "observation_only": "VPN · ПК работает в режиме наблюдения.",
            }[status]
            await self._notice(conn, f"command:{command}", owner, None, text)

    async def _notice(
        self, conn: aiosqlite.Connection, key: str, owner: str, bot: str | None, text: str
    ) -> None:
        await conn.execute(
            "INSERT OR IGNORE INTO vpn_notices(source,key,owner,bot,text) VALUES (?,?,?,?,?)",
            (self.source, key, owner, bot, text),
        )

    async def _latest(self, conn: aiosqlite.Connection, owner: str) -> tuple[Snapshot | None, bool]:
        item = await one(
            conn,
            "SELECT snapshot,received FROM vpn_state WHERE source=? AND owner=?",
            (self.source, owner),
        )
        if item is None:
            return None, False
        s = Snapshot.model_validate_json(item[0])
        now = int(self.clock())
        return s, now < min(s.valid_until, int(item[1]) + HEARTBEAT)

    async def callback(self, conn: aiosqlite.Connection, bot: str, q: dict[str, Any]) -> str:
        owner = await owner_id(conn)
        msg = q.get("message") or {}
        if not private_owner(msg, q.get("from") or {}, owner):
            return "Действие доступно владельцу в личном чате."
        token = q["data"][len(CALLBACK) :]
        item = await one(
            conn,
            "SELECT offer_id,revision FROM vpn_offers "
            "WHERE source=? AND bot=? AND owner=? AND token=? AND message=?",
            (self.source, bot, owner, token, msg.get("message_id")),
        )
        snapshot, fresh = await self._latest(conn, owner)
        if (
            not item
            or not fresh
            or not snapshot
            or not snapshot.offer
            or (snapshot.offer.id, snapshot.offer.revision) != tuple(item)
        ):
            return "Предложение уже неактуально."
        if not snapshot.writable:
            return "ПК работает в режиме наблюдения."
        now = int(self.clock())
        pending = await one(
            conn,
            "SELECT 1 FROM vpn_commands WHERE source=? AND bot=? AND owner=? AND offer_id=? "
            "AND revision=? AND result IS NULL AND expires>?",
            (self.source, bot, owner, *item, now),
        )
        if pending:
            return "Подтверждение уже передаётся на ПК."
        await conn.execute(
            "INSERT INTO vpn_commands VALUES (?,?,?,?,?,?,?,NULL)",
            (
                secrets.token_urlsafe(18),
                self.source,
                bot,
                owner,
                *item,
                min(now + 60, snapshot.valid_until),
            ),
        )
        return "Передаю подтверждение на ПК."

    async def status(
        self, conn: aiosqlite.Connection, bot: str, msg: dict[str, Any], update: int
    ) -> None:
        owner = await owner_id(conn)
        if not private_owner(msg, msg.get("from") or {}, owner):
            return
        s, fresh = await self._latest(conn, owner)
        if s:
            health = {"up": "доступен", "down": "недоступен", "unknown": "не подтверждён"}[s.health]
            when = datetime.fromtimestamp(s.observed, UTC).strftime("%d.%m.%Y %H:%M UTC")
            text = f"VPN · MAIN: {s.main} ({health}). Проверено {when}."
            if not fresh:
                text += " Свежих данных от ПК нет."
        else:
            text = "VPN · Данных от ПК пока нет."
        await self._notice(conn, f"status:{bot}:{update}", owner, bot, text)

    async def deliver(self, bot: str, transport: VpnTransport) -> bool:
        async with self.db.transaction() as conn:
            owner = await owner_id(conn)
            if not owner:
                return False
            s, fresh = await self._latest(conn, owner)
            active = s.offer if s and fresh else None
            if active is not None:
                # Claim before the external send. A lost result leaves at most one
                # inert text whose identity/keyboard was never registered.
                claimed = await conn.execute(
                    "INSERT OR IGNORE INTO "
                    "vpn_offers(source,bot,owner,offer_id,revision,token,label) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        self.source,
                        bot,
                        owner,
                        active.id,
                        active.revision,
                        secrets.token_urlsafe(18),
                        active.to,
                    ),
                )
                send_offer = claimed.rowcount == 1
            else:
                send_offer = False
        if active and send_offer:
            try:
                message = await transport.send(
                    owner, f"VPN · Доступен избранный узел {active.to}.", None
                )
            except TelegramRetryAfter:
                async with self.db.transaction() as conn:
                    await conn.execute(
                        "DELETE FROM vpn_offers "
                        "WHERE source=? AND bot=? AND owner=? AND offer_id=? AND message IS NULL",
                        (self.source, bot, owner, active.id),
                    )
                raise
            async with self.db.transaction() as conn:
                await conn.execute(
                    "UPDATE vpn_offers SET message=? "
                    "WHERE source=? AND bot=? AND owner=? AND offer_id=?",
                    (message, self.source, bot, owner, active.id),
                )
            return True
        if await self._edit_offer(owner, bot, transport):
            return True
        return await self._deliver_notice(owner, bot, transport)

    async def _edit_offer(self, owner: str, bot: str, transport: VpnTransport) -> bool:
        async with self.db.transaction() as conn:
            if owner != await owner_id(conn):
                return False
            s, fresh = await self._latest(conn, owner)
            active = s.offer if s else None
            async with conn.execute(
                "SELECT offer_id,revision,token,label,message,layout FROM vpn_offers "
                "WHERE source=? AND bot=? AND owner=? AND message IS NOT NULL "
                "AND layout NOT IN ('closed','gone') "
                "ORDER BY offer_id",
                (self.source, bot, owner),
            ) as cur:
                rows = await cur.fetchall()
            for oid, revision, token, label, message, layout in rows:
                callback = None
                if active and (oid, revision) == (active.id, active.revision):
                    desired = "read_only"
                    text = f"VPN · Доступен избранный узел {label}."
                    if fresh and s and s.writable:
                        desired = "writable"
                        callback = CALLBACK + token
                    elif fresh:
                        text += " ПК в режиме наблюдения."
                    if not fresh:
                        desired = "offline"
                        text = (
                            f"VPN · Предложение для {label} приостановлено. Жду свежей проверки ПК."
                        )
                else:
                    record = await one(
                        conn,
                        "SELECT kind,payload FROM vpn_events WHERE source=? AND offer_id=? AND "
                        "kind IN ('offer.revoked','offer.accepted') ORDER BY id DESC LIMIT 1",
                        (self.source, oid),
                    )
                    desired = "closed" if record else "closed_pending"
                    if record and record[0] == "offer.accepted":
                        text = f"VPN · Предложение для {label} подтверждено."
                    elif (
                        record
                        and Event.model_validate_json(record[1]).reason == "candidate_unavailable"
                    ):
                        text = f"VPN · Предложение отозвано. Избранный узел {label} недоступен."
                    else:
                        text = f"VPN · Предложение для {label} больше неактуально."
                if desired != layout:
                    edited_message = message
                    break
            else:
                return False
        try:
            await transport.vpn_edit(owner, edited_message, text, callback)
        except TelegramForbiddenError:
            desired = "gone"
        except TelegramBadRequest as exc:
            detail = str(exc).lower()
            if "message is not modified" not in detail:
                if (
                    "message to edit not found" not in detail
                    and "message can't be edited" not in detail
                ):
                    raise
                desired = "gone"
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE vpn_offers SET layout=? "
                "WHERE source=? AND bot=? AND owner=? AND offer_id=?",
                (desired, self.source, bot, owner, oid),
            )
        return True

    async def _deliver_notice(self, owner: str, bot: str, transport: VpnTransport) -> bool:
        async with self.db.transaction() as conn:
            if owner != await owner_id(conn):
                return False
            item = await one(
                conn,
                "SELECT key,text FROM vpn_notices "
                "WHERE source=? AND owner=? AND (bot=? OR bot IS NULL) "
                "AND attempted=0 ORDER BY rowid LIMIT 1",
                (self.source, owner, bot),
            )
            if item is None:
                return False
            await conn.execute(
                "UPDATE vpn_notices SET attempted=1 WHERE source=? AND key=?",
                (self.source, item[0]),
            )
        try:
            await transport.send(owner, item[1], None)
        except TelegramRetryAfter:
            async with self.db.transaction() as conn:
                await conn.execute(
                    "UPDATE vpn_notices SET attempted=0 WHERE source=? AND key=?",
                    (self.source, item[0]),
                )
            raise
        return True

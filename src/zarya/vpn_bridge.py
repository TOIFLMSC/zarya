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
from zarya.vpn_copy import CONFIRM, Copy, Preferences, VpnCopy, preferences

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
    async def vpn_edit(
        self, chat: str, message: int, text: str, callback: str | None, label: str = CONFIRM
    ) -> None: ...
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


DIAGNOSTICS = {
    "route_unknown": "Не удалось проверить основной маршрут VPN.",
    "router_unavailable": "Недостаточно данных о роутере для проверки основного маршрута VPN.",
}


def event_text(e: Event, *, diagnostic_recovery: bool = False) -> str | None:
    failure = "Основной маршрут VPN не прошёл проверку."
    titles = {
        "incident.opened": DIAGNOSTICS.get(e.reason, failure),
        "incident.closed": (
            "Доступность основного маршрута VPN подтверждена."
            if diagnostic_recovery else "VPN снова работает."
        ),
        "incident.exhausted": "Подходящих резервных серверов пока нет.",
        "switch.finished": "Проверила результат переключения VPN.",
    }
    if e.kind == "incident.confirmed" and e.reason == "main_failed":
        titles[e.kind] = failure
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
        if e.reason == "switch_verified":
            reason = ""  # The structured result supplies the reachability sentence.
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
    return " ".join(filter(None, [title, f"Основной сервер — {e.main}.", reason, *details]))


class VpnBridge:
    def __init__(
        self, db: Database, source: str, token: str, clock: Callable[[], float] = time.time
    ):
        self.db = db
        self.source = source
        self.token = token
        self.clock = clock
        self.copy = VpnCopy(db, None, clock)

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
            prefs = await preferences(conn)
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
            if prefs.enabled and prefs.awaiting_snapshot:
                await conn.execute(
                    "UPDATE vpn_preferences SET awaiting_snapshot=0,suppress_through=?,"
                    "suppress_source=? WHERE id=1",
                    (s.event_head, self.source),
                )
                prefs = prefs._replace(
                    awaiting_snapshot=False, suppress_through=s.event_head,
                    suppress_source=self.source,
                )
            suppressed = prefs.suppress_through if prefs.suppress_source == self.source else 0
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
                if text is not None and prefs.enabled and event.id > suppressed:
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
            command = None
            if prefs.enabled:
                command = await one(
                    conn,
                    "SELECT id,owner,offer_id,revision,expires FROM vpn_commands "
                    "WHERE source=? AND owner=? AND result IS NULL AND expires>? AND generation=? "
                    "ORDER BY rowid LIMIT 1",
                    (self.source, req.owner, now, prefs.generation),
                )
                if command:
                    await conn.execute("UPDATE vpn_commands SET issued=1 WHERE id=?", (command[0],))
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
            prefs = await preferences(conn)
            current = await one(
                conn, "SELECT generation FROM vpn_commands WHERE source=? AND id=?",
                (self.source, command),
            )
            if not prefs.enabled or not current or current[0] != prefs.generation:
                return
            text = {
                "accepted": "ПК принял подтверждение. Результат перехода ещё проверяется.",
                "stale": "Предложение устарело, поэтому перехода по нему не будет.",
                "observation_only": "VPN Switcher сейчас только наблюдает за маршрутом.",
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

    async def connection(
        self, conn: aiosqlite.Connection, prefs: Preferences
    ) -> dict[str, object]:
        owner = await owner_id(conn)
        snapshot, fresh = await self._latest(conn, owner)
        item = await one(
            conn, "SELECT received FROM vpn_state WHERE source=? AND owner=?", (self.source, owner)
        )
        return {
            "received": item[0] if item else None,
            "fresh": fresh,
            "main": snapshot.main if snapshot else None,
            "health": snapshot.health if snapshot else None,
            "writable": (
                snapshot.writable if fresh and snapshot and not prefs.awaiting_snapshot else None
            ),
        }

    async def callback(self, conn: aiosqlite.Connection, bot: str, q: dict[str, Any]) -> str:
        owner = await owner_id(conn)
        msg = q.get("message") or {}
        if not private_owner(msg, q.get("from") or {}, owner):
            return "Действие доступно владельцу в личном чате."
        prefs = await preferences(conn)
        if not prefs.enabled or prefs.awaiting_snapshot:
            return "Интеграция VPN сейчас приостановлена."
        token = q["data"][len(CALLBACK) :]
        item = await one(
            conn,
            "SELECT offer_id,revision FROM vpn_offers "
            "WHERE source=? AND bot=? AND owner=? AND token=? AND message=? AND generation=?",
            (self.source, bot, owner, token, msg.get("message_id"), prefs.generation),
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
            "AND revision=? AND result IS NULL AND expires>? AND (generation=? OR issued=1)",
            (self.source, bot, owner, *item, now, prefs.generation),
        )
        if pending:
            return "Подтверждение уже передаётся на ПК."
        await conn.execute(
            "INSERT INTO vpn_commands "
            "(id,source,bot,owner,offer_id,revision,expires,generation) VALUES (?,?,?,?,?,?,?,?)",
            (
                secrets.token_urlsafe(18),
                self.source,
                bot,
                owner,
                *item,
                min(now + 60, snapshot.valid_until),
                prefs.generation,
            ),
        )
        return "Передаю подтверждение на ПК."

    async def status(
        self, conn: aiosqlite.Connection, bot: str, msg: dict[str, Any], update: int
    ) -> None:
        owner = await owner_id(conn)
        if not private_owner(msg, msg.get("from") or {}, owner):
            return
        prefs = await preferences(conn)
        s, fresh = await self._latest(conn, owner)
        if not prefs.enabled:
            text = "Интеграция с VPN Switcher выключена в настройках Зари."
        elif prefs.awaiting_snapshot:
            text = "Жду свежих данных от VPN Switcher."
        elif s:
            health = {"up": "доступен", "down": "недоступен", "unknown": "не подтверждён"}[s.health]
            when = datetime.fromtimestamp(s.observed, UTC).strftime("%d.%m.%Y %H:%M UTC")
            text = f"Основной маршрут {health}. Сервер — {s.main}. Проверка была в {when}."
            if not fresh:
                text += " Свежих данных от ПК нет."
        else:
            text = "У меня пока нет данных от VPN Switcher."
        await self._notice(conn, f"status:{bot}:{update}", owner, bot, text)

    async def deliver(self, bot: str, transport: VpnTransport) -> bool:
        offer_copy = None
        async with self.db.transaction() as conn:
            owner = await owner_id(conn)
            if not owner:
                return False
            s, fresh = await self._latest(conn, owner)
            prefs = await preferences(conn)
            active = (
                s.offer if s and fresh and prefs.enabled and not prefs.awaiting_snapshot else None
            )
            send_offer = False
            if active is not None and s is not None:
                already = await one(
                    conn,
                    "SELECT 1 FROM vpn_offers WHERE source=? AND bot=? AND owner=? AND offer_id=?",
                    (self.source, bot, owner, active.id),
                )
                if not already:
                    offer_copy = await self._offer_copy(conn, prefs, owner, active, s.writable)
            if active is not None and offer_copy is not None:
                # Claim before the external send. A lost result leaves at most one
                # inert text whose identity/keyboard was never registered.
                claimed = await conn.execute(
                    "INSERT OR IGNORE INTO "
                    "vpn_offers(source,bot,owner,offer_id,revision,token,label,generation) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        self.source,
                        bot,
                        owner,
                        active.id,
                        active.revision,
                        secrets.token_urlsafe(18),
                        active.to,
                        prefs.generation,
                    ),
                )
                send_offer = claimed.rowcount == 1
        if active and send_offer and offer_copy:
            try:
                message = await transport.send(
                    owner, offer_copy.text, None
                )
            except TelegramRetryAfter:
                async with self.db.transaction() as conn:
                    await conn.execute(
                        "DELETE FROM vpn_offers "
                        "WHERE source=? AND bot=? AND owner=? AND offer_id=? "
                        "AND message IS NULL AND generation=?",
                        (self.source, bot, owner, active.id, prefs.generation),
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

    async def _offer_copy(
        self, conn: aiosqlite.Connection, prefs: Preferences, owner: str, offer: Offer,
        writable: bool,
    ) -> Copy | None:
        action = "Можно перейти на него." if writable else "ПК сейчас в режиме наблюдения."
        copy = Copy(f"Избранный сервер {offer.to} доступен. {action}",
                    CONFIRM if writable else None)
        return await self.copy.prepare(
            conn, prefs, f"offer:{self.source}:{offer.id}:{offer.revision}", owner, copy
        )

    async def _edit_offer(self, owner: str, bot: str, transport: VpnTransport) -> bool:
        async with self.db.transaction() as conn:
            if owner != await owner_id(conn):
                return False
            s, fresh = await self._latest(conn, owner)
            active = s.offer if s else None
            prefs = await preferences(conn)
            async with conn.execute(
                "SELECT offer_id,revision,token,label,message,layout,generation FROM vpn_offers "
                "WHERE source=? AND bot=? AND owner=? AND message IS NOT NULL "
                "AND layout NOT IN ('closed','gone') "
                "ORDER BY offer_id",
                (self.source, bot, owner),
            ) as cur:
                rows = await cur.fetchall()
            for oid, revision, token, label, message, layout, generation in rows:
                callback = None
                button = CONFIRM
                if not prefs.enabled or prefs.awaiting_snapshot:
                    desired = "disabled"
                    text = "Интеграция с VPN Switcher приостановлена."
                elif active and (oid, revision) == (active.id, active.revision):
                    if not fresh or s is None:
                        desired = "offline"
                        text = f"Предложение для {label} приостановлено. Жду свежей проверки ПК."
                    else:
                        desired = "writable" if s.writable else "read_only"
                        if desired == layout and generation == prefs.generation:
                            continue
                        copy: Copy | None
                        if not s.writable and layout == "writable":
                            # Revoke the keyboard immediately using the known status.
                            copy = Copy(f"ПК наблюдает за сервером {label}.")
                        else:
                            copy = await self._offer_copy(conn, prefs, owner, active, s.writable)
                        if copy is None:
                            continue
                        text = copy.text
                        if copy.button:
                            button = copy.button
                        if generation != prefs.generation:
                            token = secrets.token_urlsafe(18)
                            generation = prefs.generation
                            await conn.execute(
                                "UPDATE vpn_offers SET token=?,generation=?,layout='' "
                                "WHERE source=? AND bot=? AND owner=? AND offer_id=?",
                                (token, generation, self.source, bot, owner, oid),
                            )
                            layout = ""
                        if s.writable:
                            callback = CALLBACK + token
                else:
                    record = await one(
                        conn,
                        "SELECT kind,payload FROM vpn_events WHERE source=? AND offer_id=? AND "
                        "kind IN ('offer.revoked','offer.accepted') ORDER BY id DESC LIMIT 1",
                        (self.source, oid),
                    )
                    desired = "closed" if record else "closed_pending"
                    if record and record[0] == "offer.accepted":
                        text = f"Подтверждение перехода на {label} принято. Жду результат проверки."
                    elif (
                        record
                        and Event.model_validate_json(record[1]).reason == "candidate_unavailable"
                    ):
                        text = f"Предложение отозвано. Избранный узел {label} недоступен."
                    else:
                        text = f"Предложение для {label} больше неактуально."
                if desired != layout:
                    edited_message = message
                    break
            else:
                return False
        try:
            await transport.vpn_edit(owner, edited_message, text, callback, button)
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
                "WHERE source=? AND bot=? AND owner=? AND offer_id=? AND token=? AND generation=?",
                (desired, self.source, bot, owner, oid, token, generation),
            )
        return True

    async def _deliver_notice(self, owner: str, bot: str, transport: VpnTransport) -> bool:
        async with self.db.transaction() as conn:
            if owner != await owner_id(conn):
                return False
            prefs = await preferences(conn)
            rowid = 0
            while True:
                item = await one(
                    conn,
                    "SELECT n.rowid,n.key,n.text,e.payload FROM vpn_notices n "
                    "LEFT JOIN vpn_events e ON e.source=n.source AND n.key LIKE 'event:%' "
                    "AND e.id=CAST(substr(n.key,7) AS INTEGER) "
                    "WHERE n.source=? AND n.owner=? AND (n.bot=? OR n.bot IS NULL) "
                    "AND n.attempted=0 AND (? OR n.key LIKE 'status:%') "
                    "AND n.rowid>? ORDER BY n.rowid LIMIT 1",
                    (self.source, owner, bot, prefs.enabled, rowid),
                )
                if item is None:
                    return False
                rowid, key, text, payload = item
                diagnostic = False
                if payload:
                    event = Event.model_validate_json(payload)
                    if event.kind in {"incident.opened", "incident.confirmed", "incident.closed"}:
                        action = await self._incident_action(conn, owner, prefs, event)
                        if action == "defer":
                            continue
                        if action == "cancel":
                            await conn.execute(
                                "DELETE FROM vpn_notices WHERE source=? AND key=? AND attempted=0",
                                (self.source, key),
                            )
                            continue
                        diagnostic = action == "diagnostic"
                        text = event_text(event, diagnostic_recovery=diagnostic)
                        assert text is not None
                break
            rendered = Copy(text)
            if prefs.enabled and not diagnostic:
                result = await self.copy.prepare(
                    conn, prefs, f"notice:{self.source}:{key}", owner, rendered
                )
                if result is None:
                    return False
                rendered = result
            await conn.execute(
                "UPDATE vpn_notices SET attempted=1 WHERE source=? AND key=?",
                (self.source, key),
            )
        try:
            await transport.send(owner, rendered.text, None)
        except (TelegramForbiddenError, TelegramBadRequest):
            if diagnostic:
                # Telegram definitively rejected the warning. Keep the event, but
                # remove the claim so its closure cannot imply a delivered warning.
                async with self.db.transaction() as conn:
                    await conn.execute(
                        "DELETE FROM vpn_notices WHERE source=? AND key=? AND owner=?",
                        (self.source, key, owner),
                    )
            raise
        except TelegramRetryAfter:
            async with self.db.transaction() as conn:
                current = await preferences(conn)
                if current.generation == prefs.generation:
                    await conn.execute(
                        "UPDATE vpn_notices SET attempted=0 WHERE source=? AND key=?",
                        (self.source, key),
                    )
            raise
        return True

    async def _incident_action(
        self, conn: aiosqlite.Connection, owner: str, prefs: Preferences, event: Event
    ) -> Literal["defer", "cancel", "diagnostic", "normal"]:
        # Check at claim time, including after restart or a definite Telegram rejection.
        # Only diagnostic warnings depend on the latest snapshot and history catch-up.
        if event.kind == "incident.opened" and event.reason in DIAGNOSTICS:
            resolved = await one(
                conn,
                "SELECT 1 FROM vpn_events WHERE source=? AND offer_id=? AND id>? "
                "AND kind IN ('incident.closed','incident.confirmed') LIMIT 1",
                (self.source, event.offer_id, event.id),
            )
            if resolved:
                return "cancel"
            state = await one(
                conn, "SELECT ack,snapshot FROM vpn_state WHERE source=? AND owner=?",
                (self.source, owner),
            )
            if state:
                snapshot = Snapshot.model_validate_json(state[1])
                if state[0] < snapshot.event_head or snapshot.health == "up":
                    return "defer"
            return "diagnostic"
        if event.kind in {"incident.closed", "incident.confirmed"}:
            previous = await one(
                conn,
                "SELECT e.payload,n.attempted FROM vpn_events e "
                "LEFT JOIN vpn_notices n ON n.source=e.source AND n.owner=? "
                "AND n.key='event:'||e.id "
                "WHERE e.source=? AND e.offer_id=? AND e.id<? "
                "AND e.kind IN ('incident.opened','incident.confirmed') ORDER BY e.id DESC LIMIT 1",
                (owner, self.source, event.offer_id, event.id),
            )
            if previous:
                opening = Event.model_validate_json(previous[0])
                diagnostic = opening.kind == "incident.opened" and opening.reason in DIAGNOSTICS
                if event.kind == "incident.confirmed":
                    return "normal" if diagnostic else "cancel"
                if diagnostic:
                    suppressed = prefs.suppress_source == self.source and (
                        opening.id <= prefs.suppress_through
                    )
                    if suppressed or not previous[1]:
                        return "cancel"
                    return "diagnostic"
        return "normal"

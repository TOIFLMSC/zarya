"""Owner setup is offline. Only device trust survives an application restart."""

import asyncio
import getpass
import hashlib
import hmac
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from zarya.backup import MARKER
from zarya.database import Database
from zarya.security import Sessions, bootstrap_token, hash_password, verify_password

COOKIE = "__Host-zarya-device-"
TRUST = 30 * 86400
KEY_FILE = "portal-token.txt"
STEP_COOKIE = "__Host-zarya-step"
STEP_SECONDS = 120
STEP_LIMIT = 64


class Pin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pin: str = Field(pattern=r"^[0-9]{6}$")


class Password(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    login: str = Field(min_length=1, max_length=96, pattern=r"^\S+$")
    password: str = Field(min_length=14, max_length=512)


class Credentials(Password, Pin):
    pass


class Confirm(Pin):
    step: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")


@dataclass
class Step:
    browser: str
    window: str
    device: str
    owner: str
    expires: float
    failures: int = 0


def keyed_pin(key: str, pin: str) -> str:
    return hmac.digest(key.encode(), pin.encode(), hashlib.sha256).hex()


async def configure(data_dir: Path, credentials: Credentials) -> None:
    await asyncio.to_thread(data_dir.mkdir, parents=True, exist_ok=True)
    with FileLock(data_dir / "instance.lock", timeout=0):
        if (data_dir / MARKER).exists():
            raise ValueError("Копия в карантине")
        key = bootstrap_token(data_dir / KEY_FILE)
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", key):
            raise ValueError("Неверный ключ PIN")
        password_hash = await asyncio.to_thread(hash_password, credentials.password)
        pin_hash = await asyncio.to_thread(hash_password, keyed_pin(key, credentials.pin))
        db = Database(data_dir / "zarya.sqlite3")
        await db.open()
        try:
            async with db.transaction() as c:
                await c.execute("DELETE FROM portal_devices")
                await c.execute("DELETE FROM portal_attempts")
                await c.execute(
                    "INSERT OR REPLACE INTO portal_owner VALUES (1,?,?,?)",
                    (credentials.login, password_hash, pin_hash),
                )
        finally:
            await db.close()


def main() -> None:
    if len(sys.argv) != 1 or not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit("Используйте интерактивный терминал без аргументов")
    path = Path(os.environ.get("ZARYA_DATA_DIR", Path(__file__).resolve().parents[2] / "data"))
    print(f"Каталог данных: {path.resolve()}")
    print("Настройка внешнего входа завершит все внешние сеансы.")
    try:
        login = input("Логин: ").strip()
        password = getpass.getpass("Пароль (от 14 символов): ")
        pin = getpass.getpass("PIN (6 цифр): ")
        if password != getpass.getpass("Повторите пароль: ") or pin != getpass.getpass(
            "Повторите PIN: "
        ):
            raise ValueError
        credentials = Credentials(login=login, password=password, pin=pin)
        asyncio.run(configure(path, credentials))
    except (ValueError, OSError, EOFError, KeyboardInterrupt):
        raise SystemExit(
            "Настройка прервана. Проверьте ввод, каталог и остановку службы."
        ) from None
    print("Внешний вход настроен.")


class PortalAuth:
    def __init__(self, db: Database):
        self.db = db
        self.windows: dict[str, str] = {}
        self.steps: dict[str, Step] = {}
        self.auth_lock = asyncio.Lock()

    async def select_cookie(self, cookies: dict[str, str]) -> str:
        # A delayed response can restore a revoked cookie alongside the current one.
        # The database, rather than the browser's header order, selects the latest login.
        if not cookies:
            return ""
        hashes = tuple(Sessions.key(token) for token in cookies.values())
        placeholders = ",".join("?" for _ in hashes)
        rows = await self.db.all(
            f"SELECT id,token_hash FROM portal_devices WHERE token_hash IN ({placeholders}) "
            "AND last_active>? ORDER BY rowid DESC",
            (*hashes, time.time() - TRUST),
        )
        valid: list[tuple[str, str]] = []
        for device, digest in rows:
            token = cookies.get(COOKIE + device, "")
            if Sessions.key(token) == digest:
                valid.append((device, token))
        if not valid:
            return ""
        if len(valid) > 1:
            # Concurrent first logins can both arrive before either cookie is visible.
            # Do not let logout of the newer login uncover an older valid device.
            async with self.db.transaction() as c:
                await c.executemany(
                    "DELETE FROM portal_devices WHERE id=? AND token_hash=?",
                    [(device, Sessions.key(token)) for device, token in valid[1:]],
                )
                previous = {device for device, _ in valid[1:]}
                self.windows = {k: w for k, w in self.windows.items() if w not in previous}
        return valid[0][1]

    async def device(self, token: str) -> str | None:
        row = await self.db.one(
            "SELECT id FROM portal_devices WHERE token_hash=? AND last_active>?",
            (Sessions.key(token), time.time() - TRUST),
        )
        return str(row[0]) if row else None

    async def require(self, token: str, grant: str) -> str:
        key = Sessions.key(grant)
        window = self.windows.get(key)
        device = await self.device(token)
        if not window or window != device or self.windows.get(key) != window:
            raise HTTPException(401)
        return window

    def issue(self, device: str) -> str:
        if len(self.windows) >= 64:
            self.windows.pop(next(iter(self.windows)))
        grant = secrets.token_urlsafe(32)
        self.windows[Sessions.key(grant)] = device
        return grant

    async def attempt(self) -> tuple[str, str, str]:
        async with self.db.transaction() as c:
            now = time.time()
            await c.execute("DELETE FROM portal_attempts WHERE at<=?", (now - 60,))
            attempts = await c.execute_fetchall("SELECT count(*) FROM portal_attempts")
            if next(iter(attempts))[0] >= 10:
                raise HTTPException(429)
            await c.execute("INSERT INTO portal_attempts VALUES (?)", (now,))
        owner = await self.db.one(
            "SELECT login,password_hash,pin_hash FROM portal_owner WHERE id=1"
        )
        if not owner:
            raise HTTPException(401)
        return str(owner[0]), str(owner[1]), str(owner[2])

    async def begin(self, token: str, browser: str, window: str, data: Password) -> tuple[str, str]:
        if self.auth_lock.locked():
            raise HTTPException(429)
        async with self.auth_lock:
            owner = await self.attempt()
            valid = await asyncio.to_thread(verify_password, data.password, owner[1])
            if not valid or not hmac.compare_digest(data.login.encode(), owner[0].encode()):
                raise HTTPException(401)
            if token and not await self.device(token):
                raise HTTPException(401)
            # Failed attempts in another tab must leave the current step usable.
            remaining = {
                k: v
                for k, v in self.steps.items()
                if v.expires > time.monotonic() and v.browser != Sessions.key(browser)
            }
            if len(remaining) >= STEP_LIMIT:
                raise HTTPException(429)
            self.steps = remaining
            step = secrets.token_urlsafe(32)
            binding = secrets.token_urlsafe(32)
            self.steps[Sessions.key(step)] = Step(
                Sessions.key(binding),
                Sessions.key(window),
                Sessions.key(token),
                Sessions.key(repr(owner)),
                time.monotonic() + STEP_SECONDS,
            )
            return step, binding

    async def authenticate(
        self, token: str, data: Pin, agent: str, cookies: dict[str, str], browser: str, window: str
    ) -> tuple[str, str, str]:
        if self.auth_lock.locked():
            raise HTTPException(429)
        async with self.auth_lock:
            device = await self.device(token)
            if type(data) not in (Pin, Confirm):
                raise HTTPException(400)
            full = isinstance(data, Confirm)
            if not device and (token or not full):
                raise HTTPException(401)
            step = None
            if isinstance(data, Confirm):
                step_id = Sessions.key(data.step)
                step = self.steps.get(step_id)
                if (
                    not step
                    or step.expires <= time.monotonic()
                    or step.browser != Sessions.key(browser)
                    or step.window != Sessions.key(window)
                    or step.device != Sessions.key(token)
                ):
                    raise HTTPException(401)
            owner = await self.attempt()
            if step and step.owner != Sessions.key(repr(owner)):
                raise HTTPException(401)
            key = await asyncio.to_thread(
                (self.db.path.parent / KEY_FILE).read_text, encoding="utf-8"
            )
            key = key.strip()
            valid = await asyncio.to_thread(verify_password, keyed_pin(key, data.pin), owner[2])
            if not valid:
                if step:
                    step.failures += 1
                    if step.failures >= 5:
                        self.steps.pop(step_id, None)
                        raise HTTPException(401)
                    raise HTTPException(403)
                if device and not full:
                    async with self.db.transaction() as c:
                        await c.execute(
                            "UPDATE portal_devices SET failures=failures+1 WHERE id=?", (device,)
                        )
                        await c.execute(
                            "DELETE FROM portal_devices WHERE id=? AND failures>=5", (device,)
                        )
                raise HTTPException(401)
            async with self.db.transaction() as c:
                now = time.time()
                await c.execute("DELETE FROM portal_devices WHERE last_active<=?", (now - TRUST,))
                if step:
                    if (
                        self.steps.pop(step_id, None) is not step
                        or step.expires <= time.monotonic()
                    ):
                        raise HTTPException(401)
                    if token:
                        current = await c.execute_fetchall(
                            "SELECT 1 FROM portal_devices WHERE id=? AND token_hash=? "
                            "AND last_active>?",
                            (device, Sessions.key(token), now - TRUST),
                        )
                        if not current:
                            raise HTTPException(401)
                if full:
                    await c.executemany(
                        "DELETE FROM portal_devices WHERE id=? AND token_hash=?",
                        [
                            (name[len(COOKIE) :], Sessions.key(value))
                            for name, value in cookies.items()
                        ],
                    )
                    device = secrets.token_urlsafe(16)
                    token = secrets.token_urlsafe(32)
                    name = next(
                        (
                            s
                            for s in ("iPad", "iPhone", "Android", "Windows", "Macintosh", "Linux")
                            if s in agent
                        ),
                        "Браузер",
                    )
                    await c.execute(
                        "INSERT INTO portal_devices VALUES (?,?,?,?,0)",
                        (device, Sessions.key(token), name, now),
                    )
                else:
                    result = await c.execute(
                        "UPDATE portal_devices SET last_active=?,failures=0 "
                        "WHERE id=? AND last_active>?",
                        (now, device, now - TRUST),
                    )
                    if not result.rowcount:
                        raise HTTPException(401)
            assert device
            return token, self.issue(device), device

    async def active(self, device: str, grant: str) -> None:
        async with self.db.transaction() as c:
            now = time.time()
            key = Sessions.key(grant)
            window = self.windows.get(key)
            if window != device:
                raise HTTPException(401)
            result = await c.execute(
                "UPDATE portal_devices SET last_active=? WHERE id=? AND last_active>?",
                (now, device, now - TRUST),
            )
            if not result.rowcount:
                raise HTTPException(401)

    async def devices(self, device: str) -> list[dict[str, object]]:
        rows = await self.db.all(
            "SELECT id,name,last_active FROM portal_devices WHERE last_active>? "
            "ORDER BY last_active DESC",
            (time.time() - TRUST,),
        )
        return [
            {"id": row[0], "name": row[1], "last_active": row[2], "current": row[0] == device}
            for row in rows
        ]

    async def logout(self, token: str, expected: str) -> None:
        # The device cookie survives a restart even when its window grants are gone.
        async with self.db.transaction() as c:
            result = await c.execute(
                "DELETE FROM portal_devices WHERE token_hash=? AND id=?",
                (Sessions.key(token), expected),
            )
            if result.rowcount:
                self.windows = {k: w for k, w in self.windows.items() if w != expected}

    async def revoke(self, device: str, target: str) -> None:
        async with self.db.transaction() as c:
            result = await c.execute(
                "DELETE FROM portal_devices WHERE id=? AND EXISTS "
                "(SELECT 1 FROM portal_devices WHERE id=? AND last_active>?)",
                (target, device, time.time() - TRUST),
            )
            if not result.rowcount:
                raise HTTPException(401)
            self.windows = {k: w for k, w in self.windows.items() if w != target}


if __name__ == "__main__":
    main()

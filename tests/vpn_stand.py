"""Loopback-only fixture for the VPN Switcher cross-repository test."""

import argparse
import asyncio
import json
import socket
from pathlib import Path

import uvicorn
from fastapi import Request

from zarya.app import create_app
from zarya.config import Config
from zarya.database import Database
from zarya.models import Settings

OWNER = "9007199254740993"
TOKEN = "vpn-bridge-stand-token-not-a-credential"
BOT_ID = "42"


class TelegramStand:
    def __init__(self, path: Path):
        self.path = path
        self.record = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.is_file()
            else {"updates": [], "calls": []}
        )
        self.offline = False

    def save(self) -> None:
        self.path.write_text(json.dumps(self.record, ensure_ascii=False), encoding="utf-8")

    async def identity(self):
        return {"id": BOT_ID, "username": "stand_bot", "webhook": False}

    async def updates(self, offset):
        await asyncio.sleep(0.05)
        return [update for update in self.record["updates"] if update["update_id"] >= (offset or 0)]

    async def send(self, chat_id, text, thread_id, reply_id=None, *, entities=None):
        if self.offline:
            raise TimeoutError
        message = 1 + sum(c["action"] == "send" for c in self.record["calls"])
        self.record["calls"].append(
            {"action": "send", "chat": chat_id, "message": message, "text": text}
        )
        self.save()
        return message

    async def vpn_edit(self, chat, message, text, callback, label="Подтвердить переход"):
        if self.offline:
            raise TimeoutError
        self.record["calls"].append(
            {"action": "edit", "chat": chat, "message": message, "text": text, "callback": callback}
        )
        self.save()

    async def vpn_answer(self, callback, text):
        self.record["calls"].append({"action": "answer", "text": text, "id": callback})
        self.save()

    async def close(self):
        pass


async def seed(directory):
    db = Database(directory / "zarya.sqlite3")
    await db.open()
    try:
        await db.create_admin("stand-no-login")
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=OWNER).model_dump_json(),),
            )
    finally:
        await db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data", type=Path)
    parser.add_argument("cert", type=Path)
    parser.add_argument("key", type=Path)
    args = parser.parse_args()
    args.data.mkdir(parents=True, exist_ok=True)
    asyncio.run(seed(args.data))
    tg = TelegramStand(args.data / "telegram-stand.json")
    with socket.socket() as tcp:
        tcp.bind(("127.0.0.1", 0))
        port = tcp.getsockname()[1]
        app = create_app(
            Config(args.data, args.data / "web", port=port, vpn_source="stand", vpn_token=TOKEN),
            telegram_transport=tg,
        )

        async def stand_snapshot():
            return tg.record

        async def stand_mutation(request: Request):
            payload = await request.json()
            if "update" in payload:
                tg.record["updates"].append(payload["update"])
                tg.save()
            if "offline" in payload:
                tg.offline = bool(payload["offline"])
            return {"ok": True}

        app.add_api_route("/_vpn_stand/snapshot", stand_snapshot, methods=["GET"])
        app.add_api_route("/_vpn_stand/mutate", stand_mutation, methods=["POST"])
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            ssl_certfile=str(args.cert),
            ssl_keyfile=str(args.key),
            access_log=False,
            log_level="warning",
        )
        (args.data / "port").write_text(str(port), encoding="ascii")
        uvicorn.Server(config).run(sockets=[tcp])


if __name__ == "__main__":
    main()

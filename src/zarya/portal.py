"""Loopback-only external panel with its own HTTP and authentication boundary."""

import asyncio
import json
import os
import re
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import uvicorn
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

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
from zarya.security import Sessions
from zarya.telegram_runtime import TelegramRuntime

HEADERS = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}
POST = {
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
        self.dialogue = dialogue
        self.telegram = telegram
        self.auth = PortalAuth(dialogue.db)

    def asset(self, path: str) -> Path | None:
        if path == "/":
            return self.web / "portal.html"
        if re.fullmatch(r"/assets/[a-zA-Z0-9_-]+\.(?:js|css|png|ico)", path):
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
        if request.method == "GET":
            asset = self.asset(path)
            if asset:
                if asset.is_symlink() or not asset.is_file():
                    raise HTTPException(404)
                return FileResponse(asset)
            if path not in GET and not re.fullmatch(r"/api/dialogues/[1-9][0-9]{0,17}", path):
                raise HTTPException(404)
        elif request.method == "POST" and path in POST:
            if (
                h.getlist("origin") != [origin]
                or h.getlist("x-zarya") != ["1"]
                or h.getlist("content-type") != ["application/json"]
            ):
                raise HTTPException(403)
            lengths = h.getlist("content-length")
            if lengths and (
                len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
                or int(lengths[0]) > LIMIT
            ):
                raise HTTPException(413)
            buffer = bytearray()
            async for part in request.stream():
                if len(buffer) + len(part) > LIMIT:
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
        else:
            result = await self.read(path, request, body)
        # A concurrent lock, logout or device revocation must fence a slow read.
        await self.auth.require(token, grant)
        return JSONResponse(result)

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
            listing = await self.dialogue.listing(
                search.page, search.scope, bot, query=search.query, live_only=True
            )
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
            "WHERE id=? AND bot_id=? AND mode='live' "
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

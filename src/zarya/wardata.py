"""Local WarData v1 transport. Only the server maps a conversation to a recipient."""

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import aiohttp
from pydantic import BaseModel, ConfigDict, Field

Data = dict[str, Any]


class Expired(ValueError):
    """The next attempt needs a new request key and an empty accumulator."""


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    route: Literal["normal", "archive", "clarify"]
    mode: Literal["ranked", "selection"]
    subject: str = Field(max_length=1024)
    date_field: Literal["published", "event", "mentioned"]
    dates: list[str] = Field(max_length=200)
    modality: Literal["reported", "planned", "denied", "uncertain"] | None
    all_years: bool
    missing: str = Field(max_length=160)

    def query(self, years: list[int]) -> Data:
        windows = []
        if self.all_years and not self.dates:
            raise ValueError
        for raw in self.dates:
            if self.all_years:
                if not re.fullmatch(r"\d\d-\d\d", raw):
                    raise ValueError
                date.fromisoformat("2000-" + raw)
                days = []
                for year in years:
                    if raw == "02-29" and date(year, 3, 1).timetuple().tm_yday == 60:
                        continue
                    days.append(date.fromisoformat(f"{year:04}-{raw}"))
            else:
                if not re.fullmatch(r"\d{4}-\d\d-\d\d", raw):
                    raise ValueError
                days = [date.fromisoformat(raw)]
            for day in days:
                windows.append(
                    {"from": day.isoformat(), "until": (day + timedelta(days=1)).isoformat()}
                )
        if len(windows) > 200:
            raise ValueError
        return {
            "scope": {"date_field": self.date_field, "dates": windows},
            "match": {
                "text": self.subject,
                "kind": "lexical" if self.subject else "all",
                "same_event": self.date_field == "event",
                "modality": self.modality if self.date_field == "event" else None,
            },
            "mode": self.mode,
            "limit": 10,
            "page_size": 20,
        }


@dataclass(frozen=True)
class Archive:
    folder: Path = field(repr=False)
    audience: str
    version: int
    port: int = 8741
    contextual: bool = False

    def request_key(self, reference: str) -> str:
        key = (self.folder / "bridge").read_bytes().strip()
        return hmac.digest(key, reference.encode(), "sha256").hex()

    async def send(self, method: str, path: str, key: str, body: Data | None = None) -> Any:
        import asyncio

        payload = json.dumps(body).encode() if body is not None else b""
        stamp = str(int(time.time()))
        message = "\n".join(
            (
                "brief.v1",
                self.audience,
                str(self.version),
                stamp,
                method,
                path,
                key,
                hashlib.sha256(payload).hexdigest(),
            )
        )
        mac = await asyncio.to_thread(self.request_key, message)
        token = await asyncio.to_thread((self.folder / "service").read_text, "ascii")
        proof = f"{self.audience}.{self.version}.{stamp}.{mac}"
        headers = {
            "Authorization": "Bearer " + token.strip(),
            "X-WarData": "1",
            "X-WarData-Proof": proof,
            "Idempotency-Key": key,
            "Content-Type": "application/json",
        }
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=60, connect=2), trust_env=False
            ) as session,
            session.request(
                method,
                f"http://127.0.0.1:{self.port}" + path,
                headers=headers,
                data=payload,
                allow_redirects=False,
            ) as response,
        ):
            if response.status == 410:
                raise Expired
            if response.status in {429, 502, 503, 504}:
                raise OSError("archive_temporary")
            if response.status not in {200, 202}:
                raise ValueError("archive_unavailable")
            return await response.json()

    async def still_visible(self, analysis: Data) -> bool:
        if not analysis.get("selection"):
            return True
        path = "/v1/selections/" + str(UUID(analysis["selection"]))
        status = await self.send("GET", path, "check")
        return bool(
            status["state"] in {"ready", "partial"} and status["counts"]["yes"] == analysis["total"]
        )


def binding(filename: str, bot: str, chat: str, grant: int) -> Archive | None:
    if not filename:
        return None
    cfg = json.loads(Path(filename).read_text("utf-8-sig"))
    recipients = cfg["recipients"]
    audience = recipients.get(f"{bot}/{chat}/{grant}")
    if not audience:
        return None
    if not re.fullmatch("[a-f0-9]{32}", audience) or list(recipients.values()).count(audience) != 1:
        raise ValueError("invalid_binding")
    return Archive(
        Path(cfg["directory"]),
        audience,
        grant,
        int(cfg.get("port", 8741)),
        cfg.get("contextual") is True,
    )


def evidence(item: Data, index: int) -> Data:
    link = item.get("url") or ""
    if (
        item.get("source_deleted")
        or item.get("removed_at")
        or not re.fullmatch(r"https://t\.me/[A-Za-z][A-Za-z0-9_]{3,31}/[1-9]\d*", link)
    ):
        link = ""
    return {
        "id": index,
        "title": str(item.get("source", item.get("title", "")))[:128],
        "url": link,
        "coverage": "partial_text",
        "published": item["published_at"],
        "event": next((m["event"] for m in item.get("matched", []) if "event" in m), None),
        "deleted": bool(item.get("source_deleted")),
        "text": str(item.get("body", item.get("excerpt", "")))[:1200],
        "revision": item["revision"],
        "post": item.get("post_id", item.get("id")),
        "focus": next(
            (str(m["value"])[:256] for m in item.get("matched", []) if m.get("value")), ""
        ),
    }


def reduce_page(state: Data, rows: list[Data]) -> None:
    seen = set(state["seen"])
    known = state["groups"]
    for row in rows:
        identity = str(row["post_id"])
        if identity in seen or row["ordinal"] <= state["last"]:
            raise ValueError("duplicate_page")
        state["last"] = row["ordinal"]
        seen.add(identity)
        state["seen"][identity] = row["revision"]
        source = evidence(row, len(seen))
        body = source["text"]
        digest = hashlib.sha256(
            json.dumps([body, source["event"]], sort_keys=True).encode()
        ).hexdigest()
        if body and not row.get("truncated") and digest in known:
            first = state["sources"][known[digest]]
            if not first["url"] and source["url"]:
                for k in ("title", "url", "published", "revision", "post", "deleted"):
                    first[k], source[k] = source[k], first[k]
            first["reposts"].append(
                {k: source[k] for k in ("id", "title", "url", "published", "revision")}
            )
        else:
            if body and not row.get("truncated"):
                known[digest] = len(state["sources"])
            state["sources"].append({**source, "reposts": []})
        state["truncated"] |= bool(row.get("truncated"))

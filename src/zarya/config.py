import os
from dataclasses import dataclass, field
from pathlib import Path

PORTAL_PERMISSIONS = frozenset({
    "settings", "owner", "behavior", "stop", "memory", "memory_delete", "memory_share",
    "telegram", "operations", "recorded", "paid", "integration", "notifications",
    "notifications_paid", "originals", "export", "diagnostics",
    "configuration", "configuration_apply", "configuration_sync",
    "obsidian", "obsidian_edit", "obsidian_sync",
})


def parse_permissions(raw: str) -> frozenset[str]:
    names = raw.split(",") if raw else []
    if len(names) != len(set(names)):
        raise ValueError("Повторный допуск внешней панели")
    return frozenset(names)


@dataclass(frozen=True)
class Config:
    data_dir: Path
    web_dir: Path
    host: str = "127.0.0.1"
    port: int = 8787
    session_seconds: int = 8 * 60 * 60
    dev_ui: bool = False
    telegram_token: str = field(default="", repr=False)
    openai_api_key: str = field(default="", repr=False)
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    prompts_file: Path | None = None
    obsidian_file: Path | None = None
    vpn_source: str = ""
    vpn_token: str = field(default="", repr=False)
    group_history_offset: str = "+03:00"
    portal_host: str = ""
    portal_port: int = 18788
    portal_permissions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.portal_permissions <= PORTAL_PERMISSIONS:
            raise ValueError("Неизвестный допуск внешней панели")
        if "owner" in self.portal_permissions and "settings" not in self.portal_permissions:
            raise ValueError("Для изменения владельца необходим допуск settings")

        required = {
            "configuration": {"settings"},
            "configuration_apply": {"configuration"},
            "configuration_sync": {"configuration"},
            "obsidian_edit": {"obsidian", "memory"},
            "obsidian_sync": {"obsidian"},
        }
        for permission, dependencies in required.items():
            if permission in self.portal_permissions and not dependencies.issubset(
                self.portal_permissions
            ):
                raise ValueError("Неполный набор прав внешней панели")

    @property
    def origins(self) -> set[str]:
        return {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}

    @classmethod
    def from_env(cls) -> "Config":
        root = Path(__file__).resolve().parents[2]
        data_dir = Path(os.environ.get("ZARYA_DATA_DIR", root / "data")).resolve()
        token = os.environ.get("ZARYA_TELEGRAM_TOKEN", "").strip()
        token_file = data_dir / "telegram-token.txt"
        if not token and token_file.is_file():
            token = token_file.read_text(encoding="utf-8-sig").strip()
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        key_file = data_dir / "openai-api-key.txt"
        if not api_key and key_file.is_file():
            api_key = key_file.read_text(encoding="utf-8-sig").strip()
        vpn_file = data_dir / "vpn-bridge-token.txt"
        vpn_source = os.environ.get("ZARYA_VPN_SOURCE", "")
        return cls(
            data_dir=data_dir,
            web_dir=Path(os.environ.get("ZARYA_WEB_DIR", root / "web" / "dist")).resolve(),
            port=int(os.environ.get("ZARYA_PORT", "8787")),
            dev_ui=os.environ.get("ZARYA_DEV_UI") == "1",
            telegram_token=token,
            openai_api_key=api_key,
            ffmpeg_path=os.environ.get("ZARYA_FFMPEG", ""),
            ffprobe_path=os.environ.get("ZARYA_FFPROBE", ""),
            prompts_file=Path(
                os.environ.get("ZARYA_PROMPTS_FILE", data_dir / "prompts.json")
            ).resolve(),
            obsidian_file=data_dir / "obsidian.local.json",
            vpn_source=vpn_source,
            vpn_token=vpn_file.read_text(encoding="utf-8-sig").strip()
            if vpn_source and vpn_file.is_file()
            else "",
            group_history_offset=os.environ.get("ZARYA_HISTORY_UTC_OFFSET", "+03:00"),
            portal_host=os.environ.get("ZARYA_PORTAL_HOST", ""),
            portal_port=int(os.environ.get("ZARYA_PORTAL_PORT", "18788")),
            portal_permissions=parse_permissions(os.environ.get("ZARYA_PORTAL_PERMISSIONS", "")),
        )

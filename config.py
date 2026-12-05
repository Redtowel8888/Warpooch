"""Configuration persistence for War Dogs VC Switcher."""

from __future__ import annotations

import json
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

BindingMode = Literal["switch", "hold"]
ConnectionMode = Literal["server", "direct"]


def _default_config_dir() -> Path:
    """Store config.json next to the .exe when frozen with PyInstaller, else next to config.py."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


DEFAULT_CONFIG_PATH = _default_config_dir() / "config.json"
DEFAULT_SERVER_URL = "http://127.0.0.1:8765"


@dataclass
class KeyBinding:
    id: str
    label: str
    keybind: str
    mode: BindingMode  # "switch" (tap) or "hold" (jump & return on release)
    channel_id: str
    channel_name: str = ""

    @classmethod
    def new(
        cls,
        label: str,
        keybind: str,
        mode: BindingMode,
        channel_id: str,
        channel_name: str = "",
    ) -> "KeyBinding":
        return cls(
            id=str(uuid.uuid4())[:8],
            label=label.strip() or channel_name or "Channel",
            keybind=keybind.strip().lower(),
            mode=mode,
            channel_id=str(channel_id).strip(),
            channel_name=channel_name.strip(),
        )


@dataclass
class AppConfig:
    connection_mode: ConnectionMode = "server"
    server_url: str = DEFAULT_SERVER_URL
    pair_token: str = ""
    bot_token: str = ""
    guild_id: str = ""
    user_id: str = ""
    audio_cues: bool = True
    overlay_enabled: bool = True
    overlay_x: int = 24
    overlay_y: int = 24
    bindings: list[KeyBinding] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["bindings"] = [asdict(b) for b in self.bindings]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "AppConfig":
        raw_bindings = data.get("bindings", [])
        bindings: list[KeyBinding] = []
        for item in raw_bindings:
            if not isinstance(item, dict):
                continue
            mode = item.get("mode", "switch")
            if mode not in ("switch", "hold"):
                mode = "switch"
            bindings.append(
                KeyBinding(
                    id=str(item.get("id") or uuid.uuid4().hex[:8]),
                    label=str(item.get("label", "")),
                    keybind=str(item.get("keybind", "")).strip().lower(),
                    mode=mode,
                    channel_id=str(item.get("channel_id", "")).strip(),
                    channel_name=str(item.get("channel_name", "")),
                )
            )

        bot_token = str(data.get("bot_token", "")).strip()
        raw_conn_mode = str(data.get("connection_mode", "")).strip().lower()
        if raw_conn_mode in ("server", "direct"):
            connection_mode: ConnectionMode = raw_conn_mode  # type: ignore[assignment]
        elif bot_token and not str(data.get("pair_token", "")).strip():
            # Preserve legacy solo configs seamlessly
            connection_mode = "direct"
        else:
            connection_mode = "server"

        server_url = str(data.get("server_url", DEFAULT_SERVER_URL)).strip() or DEFAULT_SERVER_URL
        return cls(
            connection_mode=connection_mode,
            server_url=server_url,
            pair_token=str(data.get("pair_token", "")).strip(),
            bot_token=bot_token,
            guild_id=str(data.get("guild_id", "")).strip(),
            user_id=str(data.get("user_id", "")).strip(),
            audio_cues=bool(data.get("audio_cues", True)),
            overlay_enabled=bool(data.get("overlay_enabled", True)),
            overlay_x=int(data.get("overlay_x", 24)),
            overlay_y=int(data.get("overlay_y", 24)),
            bindings=bindings,
        )


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    if not path.exists():
        return AppConfig()
    try:
        with path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return AppConfig()
        return AppConfig.from_dict(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return AppConfig()


def save_config(config: AppConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(config.to_dict(), f, indent=2)
    tmp_path.replace(path)

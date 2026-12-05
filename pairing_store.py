"""Token-based player pairing store for the War Dogs Discord Bot Server."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

DEFAULT_PAIRINGS_PATH = Path(__file__).resolve().parent / "pairings.json"


@dataclass
class PairingRecord:
    token: str
    guild_id: str
    user_id: str
    username: str = ""
    created_at: float = 0.0


class PairingStore:
    """Persists per-user, per-guild pairing tokens so players never share the Bot Token."""

    def __init__(self, path: Path = DEFAULT_PAIRINGS_PATH) -> None:
        self._path = path
        self._by_token: dict[str, PairingRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, dict):
                continue
            token = str(item.get("token", "")).strip()
            guild_id = str(item.get("guild_id", "")).strip()
            user_id = str(item.get("user_id", "")).strip()
            if not token or not guild_id or not user_id:
                continue
            self._by_token[token] = PairingRecord(
                token=token,
                guild_id=guild_id,
                user_id=user_id,
                username=str(item.get("username", "")),
                created_at=float(item.get("created_at", 0.0)),
            )

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        payload = [asdict(rec) for rec in self._by_token.values()]
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def create_or_rotate(self, guild_id: str, user_id: str, username: str = "") -> PairingRecord:
        """Create a new pairing token for (guild_id, user_id), revoking any previous one."""
        g_id = str(guild_id).strip()
        u_id = str(user_id).strip()
        self.revoke_user(g_id, u_id, _save=False)

        token = f"wd_{secrets.token_urlsafe(24)}"
        record = PairingRecord(
            token=token,
            guild_id=g_id,
            user_id=u_id,
            username=username.strip(),
            created_at=time.time(),
        )
        self._by_token[token] = record
        self._save()
        return record

    def get_by_token(self, token: str) -> Optional[PairingRecord]:
        return self._by_token.get(token.strip())

    def get_by_user(self, guild_id: str, user_id: str) -> Optional[PairingRecord]:
        g_id = str(guild_id).strip()
        u_id = str(user_id).strip()
        for rec in self._by_token.values():
            if rec.guild_id == g_id and rec.user_id == u_id:
                return rec
        return None

    def revoke_user(self, guild_id: str, user_id: str, *, _save: bool = True) -> bool:
        g_id = str(guild_id).strip()
        u_id = str(user_id).strip()
        to_delete = [
            tok
            for tok, rec in self._by_token.items()
            if rec.guild_id == g_id and rec.user_id == u_id
        ]
        if not to_delete:
            return False
        for tok in to_delete:
            self._by_token.pop(tok, None)
        if _save:
            self._save()
        return True

    def count(self) -> int:
        return len(self._by_token)

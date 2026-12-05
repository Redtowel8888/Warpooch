"""WebSocket client bridge connecting the PC Hotkey App to the shared War Dogs Bot Server."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Callable, Optional

import aiohttp

from audio import AudioCues
from discord_client import VoiceChannelInfo


def build_ws_url(server_url: str) -> str:
    """Convert a user-supplied server URL (http/https/ws/wss or bare host) to a /ws URL."""
    raw = server_url.strip().rstrip("/")
    if not raw:
        return ""
    if raw.startswith("http://"):
        base = "ws://" + raw[len("http://") :]
    elif raw.startswith("https://"):
        base = "wss://" + raw[len("https://") :]
    elif raw.startswith(("ws://", "wss://")):
        base = raw
    else:
        base = "ws://" + raw

    if not base.endswith("/ws"):
        base = f"{base}/ws"
    return base


class RemoteBotBridge:
    """Runs an aiohttp WebSocket client in a background thread with auto-reconnect."""

    def __init__(
        self,
        on_log: Callable[[str], None],
        on_connection_change: Callable[[bool, str], None],
        on_channels_updated: Callable[[list[VoiceChannelInfo]], None],
        on_voice_state: Callable[[Optional[str], bool], None],
        audio: Optional[AudioCues] = None,
    ) -> None:
        self._on_log = on_log
        self._on_connection_change = on_connection_change
        self._on_channels_updated = on_channels_updated
        self._on_voice_state = on_voice_state
        self._audio = audio

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._stop_event: Optional[asyncio.Event] = None

        self._connected = False
        self._stopping = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_active(self) -> bool:
        return bool(self._connected or (self._thread and self._thread.is_alive()))

    def connect(self, server_url: str, pair_token: str) -> None:
        if self._thread and self._thread.is_alive():
            self._on_log("Already connected or connecting.")
            return

        ws_url = build_ws_url(server_url)
        token = pair_token.strip()
        if not ws_url:
            self._on_log("Error: Bot Server URL is required (e.g., http://127.0.0.1:8765).")
            self._on_connection_change(False, "Missing Server URL")
            return
        if not token:
            self._on_log("Error: Pairing Token is required. Run /pair in your Discord server.")
            self._on_connection_change(False, "Missing Pair Token")
            return

        self._stopping = False
        self._on_connection_change(False, "Connecting...")
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(ws_url, token),
            daemon=True,
        )
        self._thread.start()

    def disconnect(self) -> None:
        self._stopping = True
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(self._signal_stop)
        self._connected = False
        self._on_connection_change(False, "Disconnected")
        self._on_voice_state(None, False)

    def _signal_stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._ws is not None and not self._ws.closed:
            asyncio.create_task(self._ws.close())

    def trigger_switch(self, channel_id: str, label: str) -> None:
        self._send_json({"type": "switch", "channel_id": channel_id, "label": label})

    def trigger_hold_start(self, binding_id: str, channel_id: str, label: str) -> None:
        self._send_json(
            {
                "type": "hold_start",
                "binding_id": binding_id,
                "channel_id": channel_id,
                "label": label,
            }
        )

    def trigger_hold_end(self, binding_id: str) -> None:
        self._send_json({"type": "hold_end", "binding_id": binding_id})

    def _send_json(self, payload: dict) -> None:
        loop = self._loop
        ws = self._ws
        if not self._connected or not loop or not ws or ws.closed or not loop.is_running():
            return
        asyncio.run_coroutine_threadsafe(ws.send_json(payload), loop)

    def _run_loop(self, ws_url: str, token: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._stop_event = asyncio.Event()

        try:
            loop.run_until_complete(self._connect_forever(ws_url, token))
        finally:
            self._connected = False
            self._ws = None
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            self._loop = None
            self._stop_event = None

    async def _connect_forever(self, ws_url: str, token: str) -> None:
        headers = {"Authorization": f"Bearer {token}"}
        backoff = 2.0

        async with aiohttp.ClientSession() as session:
            while not self._stopping:
                try:
                    async with session.ws_connect(
                        ws_url,
                        headers=headers,
                        heartbeat=20.0,
                        timeout=aiohttp.ClientWSTimeout(ws_close=5.0),
                    ) as ws:
                        self._ws = ws
                        self._connected = True
                        backoff = 2.0
                        self._on_connection_change(True, "Connected to Bot")

                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                self._handle_server_message(msg.data)
                            elif msg.type == aiohttp.WSMsgType.ERROR:
                                self._on_log(f"Connection error: {ws.exception()}")
                                break

                        close_code = ws.close_code
                        self._ws = None
                        self._connected = False
                        if close_code == 4001:
                            self._on_log("Disconnected by bot: pairing token was revoked or rotated. Run /pair again.")
                            self._on_connection_change(False, "Unpaired")
                            self._on_voice_state(None, False)
                            return

                except aiohttp.WSServerHandshakeError as exc:
                    self._connected = False
                    if exc.status == 401:
                        self._on_log("Invalid or expired Pairing Token. Run /pair in your Discord server.")
                        self._on_connection_change(False, "Invalid Token")
                        return
                    if exc.status == 404:
                        self._on_log("Discord server not found by bot. Make sure the bot is in your server.")
                        self._on_connection_change(False, "Server Not Found")
                        return
                    self._on_log(f"Bot server rejected connection (HTTP {exc.status}).")
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    self._connected = False
                    if not self._stopping:
                        self._on_log(f"Could not reach bot server ({exc}). Retrying in {int(backoff)}s...")
                        self._on_connection_change(False, "Reconnecting...")
                except Exception as exc:
                    self._connected = False
                    if not self._stopping:
                        self._on_log(f"Unexpected connection error: {exc}")

                if self._stopping:
                    break

                self._on_voice_state(None, False)
                if self._stop_event is not None:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                        break
                    except asyncio.TimeoutError:
                        pass
                backoff = min(backoff * 1.5, 10.0)

    def _handle_server_message(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        msg_type = data.get("type")
        if msg_type == "welcome":
            guild_name = str(data.get("guild_name", "Discord"))
            self._on_connection_change(True, f"Connected • {guild_name}")
        elif msg_type == "channels":
            raw_chs = data.get("channels", [])
            channels = [
                VoiceChannelInfo(
                    id=str(ch.get("id", "")),
                    name=str(ch.get("name", "")),
                    category=str(ch.get("category", "")),
                )
                for ch in raw_chs
                if isinstance(ch, dict) and ch.get("id")
            ]
            self._on_channels_updated(channels)
        elif msg_type == "voice_state":
            text = data.get("text")
            holding = bool(data.get("holding", False))
            self._on_voice_state(str(text) if text else None, holding)
        elif msg_type == "log":
            message = str(data.get("message", "")).strip()
            if message:
                self._on_log(message)
        elif msg_type == "cue" and self._audio:
            cue = data.get("cue")
            if cue == "switch_ok":
                self._audio.switch_ok()
            elif cue == "hold_in":
                self._audio.hold_in()
            elif cue == "hold_out":
                self._audio.hold_out()
            elif cue == "error":
                self._audio.error()

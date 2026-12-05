"""Discord voice channel switching controller and Gateway/REST bridge."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from audio import AudioCues

try:
    import discord
except ImportError:  # Allows unit testing VoiceSwitchController without discord.py installed
    discord = None  # type: ignore[assignment]


@dataclass(frozen=True)
class VoiceChannelInfo:
    id: str
    name: str
    category: str = ""

    @property
    def display_name(self) -> str:
        return f"{self.category} / {self.name}" if self.category else self.name


class VoiceSwitchController:
    """Async state machine for tap-switch and hold-and-return voice channel moves.

    Designed to be decoupled from discord.py so it can be unit-tested deterministically.
    """

    def __init__(
        self,
        move_fn: Callable[[str], Awaitable[bool]],
        get_current_channel_fn: Callable[[], Optional[str]],
        on_log: Callable[[str], None],
        on_status: Callable[[str, bool], None],
        audio: Optional[AudioCues] = None,
    ) -> None:
        self._move_fn = move_fn
        self._get_current_channel_fn = get_current_channel_fn
        self._on_log = on_log
        self._on_status = on_status
        self._audio = audio

        # Serializes Discord move requests so rapid press/release never races.
        self._lock = asyncio.Lock()
        self._active_hold_id: Optional[str] = None
        self._return_channel_id: Optional[str] = None
        self._pending_release_ids: set[str] = set()

    @property
    def is_holding(self) -> bool:
        return self._active_hold_id is not None

    @property
    def return_channel_id(self) -> Optional[str]:
        return self._return_channel_id

    async def switch_to(self, channel_id: str, label: str) -> bool:
        """Permanently move the user to channel_id."""
        async with self._lock:
            current = self._get_current_channel_fn()
            if current is None:
                self._on_log("Cannot switch: join a Discord voice channel first.")
                if self._audio:
                    self._audio.error()
                return False

            # Clear any active hold state since the user explicitly switched rooms.
            self._active_hold_id = None
            self._return_channel_id = None
            self._pending_release_ids.clear()

            if current == channel_id:
                self._on_log(f"Already in {label}.")
                return True

            t0 = time.perf_counter()
            ok = await self._move_fn(channel_id)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if ok:
                self._on_log(f"Switched to {label} ({elapsed_ms} ms).")
                self._on_status(f"In: {label}", False)
                if self._audio:
                    self._audio.switch_ok()
            else:
                if self._audio:
                    self._audio.error()
            return ok

    async def hold_start(self, binding_id: str, channel_id: str, label: str) -> bool:
        """Jump to channel_id while a hold key is pressed; remember home channel."""
        # Clear any stale pending release for this binding before acquiring lock.
        self._pending_release_ids.discard(binding_id)

        async with self._lock:
            current = self._get_current_channel_fn()
            if current is None:
                self._on_log("Cannot hold-talk: join a Discord voice channel first.")
                if self._audio:
                    self._audio.error()
                return False

            # Remember original home channel only if we aren't already in a hold.
            if self._return_channel_id is None:
                self._return_channel_id = current

            self._active_hold_id = binding_id

            # Check if the user already released the key while waiting for the lock.
            if binding_id in self._pending_release_ids:
                self._pending_release_ids.discard(binding_id)
                self._active_hold_id = None
                self._return_channel_id = None
                return False

            if current == channel_id:
                self._on_status(f"RADIO → {label}", True)
                if self._audio:
                    self._audio.hold_in()
                return True

            t0 = time.perf_counter()
            ok = await self._move_fn(channel_id)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if ok:
                self._on_log(f"Radio ON → {label} ({elapsed_ms} ms).")
                self._on_status(f"RADIO → {label}", True)
                if self._audio:
                    self._audio.hold_in()
            else:
                self._active_hold_id = None
                self._return_channel_id = None
                if self._audio:
                    self._audio.error()
                return False

            # If key was released *while* the move API call was in flight, snap back now!
            if binding_id in self._pending_release_ids:
                self._pending_release_ids.discard(binding_id)
                await self._return_home_locked()
            return True

    async def hold_end(self, binding_id: str) -> bool:
        """Snap back to the original channel when the hold key is released."""
        # Mark pending release immediately in case hold_start is currently mid-request.
        self._pending_release_ids.add(binding_id)

        async with self._lock:
            if binding_id not in self._pending_release_ids:
                # Already handled inside hold_start's post-move check.
                return True
            self._pending_release_ids.discard(binding_id)

            if self._active_hold_id != binding_id:
                return False

            return await self._return_home_locked()

    async def _return_home_locked(self) -> bool:
        target = self._return_channel_id
        self._active_hold_id = None
        self._return_channel_id = None

        if not target:
            return False

        current = self._get_current_channel_fn()
        if current is None:
            return False

        if current == target:
            if self._audio:
                self._audio.hold_out()
            return True

        t0 = time.perf_counter()
        ok = await self._move_fn(target)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        if ok:
            self._on_log(f"Radio OFF ← returned to home VC ({elapsed_ms} ms).")
            if self._audio:
                self._audio.hold_out()
        else:
            if self._audio:
                self._audio.error()
        return ok


class DiscordVoiceBridge:
    """Runs discord.py in a background thread and exposes thread-safe move actions."""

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
        self._client: Optional[object] = None
        self._controller: Optional[VoiceSwitchController] = None

        self._guild_id: int = 0
        self._user_id: int = 0
        self._connected = False
        self._current_channel_id: Optional[str] = None
        self._channel_names: dict[str, str] = {}

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self, bot_token: str, guild_id: str, user_id: str) -> None:
        if discord is None:
            self._on_log("Error: discord.py is not installed. Run: pip install -r requirements.txt")
            return
        if self._thread and self._thread.is_alive():
            self._on_log("Already connected or connecting.")
            return

        try:
            self._guild_id = int(guild_id.strip())
            self._user_id = int(user_id.strip())
        except ValueError:
            self._on_log("Error: Server ID and User ID must be numeric Discord IDs.")
            self._on_connection_change(False, "Invalid IDs")
            return

        token = bot_token.strip()
        if not token:
            self._on_log("Error: Bot Token is required.")
            self._on_connection_change(False, "Missing Token")
            return

        self._on_connection_change(False, "Connecting...")
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(token,),
            daemon=True,
        )
        self._thread.start()

    def disconnect(self) -> None:
        loop = self._loop
        client = self._client
        if loop and client and loop.is_running():
            asyncio.run_coroutine_threadsafe(client.close(), loop)
        self._connected = False
        self._current_channel_id = None
        self._on_connection_change(False, "Disconnected")
        self._on_voice_state(None, False)

    def trigger_switch(self, channel_id: str, label: str) -> None:
        if not self._connected or not self._loop or not self._controller:
            return
        asyncio.run_coroutine_threadsafe(
            self._controller.switch_to(channel_id, label),
            self._loop,
        )

    def trigger_hold_start(self, binding_id: str, channel_id: str, label: str) -> None:
        if not self._connected or not self._loop or not self._controller:
            return
        asyncio.run_coroutine_threadsafe(
            self._controller.hold_start(binding_id, channel_id, label),
            self._loop,
        )

    def trigger_hold_end(self, binding_id: str) -> None:
        if not self._connected or not self._loop or not self._controller:
            return
        asyncio.run_coroutine_threadsafe(
            self._controller.hold_end(binding_id),
            self._loop,
        )

    def _run_loop(self, token: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop

        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True

        client = discord.Client(intents=intents)
        self._client = client

        bridge = self

        self._controller = VoiceSwitchController(
            move_fn=self._move_member,
            get_current_channel_fn=lambda: self._current_channel_id,
            on_log=self._on_log,
            on_status=lambda text, holding: self._on_voice_state(text, holding),
            audio=self._audio,
        )

        @client.event
        async def on_ready() -> None:
            guild = client.get_guild(bridge._guild_id)
            if guild is None:
                bridge._on_log(
                    f"Connected as {client.user}, but Server ID {bridge._guild_id} was not found. "
                    "Make sure the bot is invited to your server."
                )
                bridge._on_connection_change(False, "Server not found")
                await client.close()
                return

            bridge._connected = True
            bridge._refresh_channels(guild)

            # Check initial voice state for the user
            member = guild.get_member(bridge._user_id)
            if member and member.voice and member.voice.channel:
                bridge._current_channel_id = str(member.voice.channel.id)
                bridge._on_voice_state(f"In: {member.voice.channel.name}", False)
            else:
                bridge._current_channel_id = None
                bridge._on_voice_state("Not in VC", False)

            bridge._on_log(
                f"Connected as {client.user} to '{guild.name}' "
                f"({len(bridge._channel_names)} voice channels found)."
            )
            bridge._on_connection_change(True, f"Connected • {guild.name}")

        @client.event
        async def on_voice_state_update(member, _before, after) -> None:
            if member.guild.id != bridge._guild_id or member.id != bridge._user_id:
                return
            if after.channel is not None:
                bridge._current_channel_id = str(after.channel.id)
                holding = bool(bridge._controller and bridge._controller.is_holding)
                prefix = "RADIO → " if holding else "In: "
                bridge._on_voice_state(f"{prefix}{after.channel.name}", holding)
            else:
                bridge._current_channel_id = None
                bridge._on_voice_state("Not in VC", False)

        @client.event
        async def on_guild_channel_create(channel) -> None:
            if channel.guild.id == bridge._guild_id:
                bridge._refresh_channels(channel.guild)

        @client.event
        async def on_guild_channel_delete(channel) -> None:
            if channel.guild.id == bridge._guild_id:
                bridge._refresh_channels(channel.guild)

        @client.event
        async def on_guild_channel_update(_before, after) -> None:
            if after.guild.id == bridge._guild_id:
                bridge._refresh_channels(after.guild)

        try:
            loop.run_until_complete(client.start(token))
        except discord.LoginFailure:
            self._on_log("Login failed: invalid Bot Token.")
            self._on_connection_change(False, "Invalid Token")
        except Exception as exc:
            self._on_log(f"Discord connection error: {exc}")
            self._on_connection_change(False, "Connection Error")
        finally:
            self._connected = False
            self._current_channel_id = None
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            self._loop = None
            self._client = None

    def _refresh_channels(self, guild) -> None:
        channels: list[VoiceChannelInfo] = []
        self._channel_names.clear()
        for ch in guild.voice_channels:
            cat_name = ch.category.name if ch.category else ""
            info = VoiceChannelInfo(id=str(ch.id), name=ch.name, category=cat_name)
            channels.append(info)
            self._channel_names[info.id] = info.name
        self._on_channels_updated(channels)

    async def _move_member(self, channel_id: str) -> bool:
        if self._client is None:
            return False
        guild = self._client.get_guild(self._guild_id)
        if guild is None:
            self._on_log("Error: Guild not available.")
            return False

        target_channel = guild.get_channel(int(channel_id))
        if target_channel is None:
            self._on_log(f"Error: Voice channel {channel_id} not found.")
            return False

        member = guild.get_member(self._user_id)
        if member is None:
            try:
                member = await guild.fetch_member(self._user_id)
            except Exception as exc:
                self._on_log(f"Error fetching your Discord member: {exc}")
                return False

        try:
            await member.move_to(target_channel, reason="War Dogs VC Switcher")
            self._current_channel_id = str(target_channel.id)
            return True
        except discord.Forbidden:
            self._on_log(
                "Permission denied: make sure the bot has the 'Move Members' permission "
                "and access to both voice channels."
            )
            return False
        except discord.HTTPException as exc:
            self._on_log(f"Discord API error while moving: {exc}")
            return False

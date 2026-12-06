"""War Dogs Shared Discord Bot Server + Real-Time WebSocket Relay.

Run this once for your Discord server (locally on your PC for testing, or on a host later).
Players run `/pair` in Discord to get their own personal Pairing Token and connect
their lightweight PC Hotkey Client without ever needing the Discord Bot Token.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from typing import Awaitable, Callable, Optional

from aiohttp import WSMsgType, web

from discord_client import VoiceChannelInfo, VoiceSwitchController
from pairing_store import DEFAULT_PAIRINGS_PATH, PairingRecord, PairingStore

try:
    import discord
    from discord import app_commands
except ImportError:
    discord = None  # type: ignore[assignment]
    app_commands = None  # type: ignore[assignment]

LOG = logging.getLogger("wardogs.bot_server")
DEFAULT_ENV_PATH = Path(__file__).resolve().parent / ".env"


def load_dotenv(path: Path = DEFAULT_ENV_PATH) -> None:
    """Minimal .env loader (no external dependency required). Existing env vars win."""
    if not path.exists():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


class _RemoteAudioProxy:
    """Forwards VoiceSwitchController audio cue calls to a player's WebSocket client(s)."""

    def __init__(self, emit_cue: Callable[[str], None]) -> None:
        self._emit = emit_cue

    def switch_ok(self) -> None:
        self._emit("switch_ok")

    def hold_in(self) -> None:
        self._emit("hold_in")

    def hold_out(self) -> None:
        self._emit("hold_out")

    def error(self) -> None:
        self._emit("error")


class DiscordGuildBackend:
    """Interface between BotRelayServer and Discord (real discord.py or test double)."""

    def get_guild_name(self, guild_id: str) -> Optional[str]:
        raise NotImplementedError

    def get_channels(self, guild_id: str) -> list[VoiceChannelInfo]:
        raise NotImplementedError

    def get_user_voice_channel(self, guild_id: str, user_id: str) -> tuple[Optional[str], Optional[str]]:
        """Return (channel_id, channel_name) or (None, None) if user is not in VC."""
        raise NotImplementedError

    async def move_member(
        self,
        guild_id: str,
        user_id: str,
        channel_id: str,
        on_log: Callable[[str], None],
    ) -> bool:
        raise NotImplementedError

    def bot_summary(self) -> dict:
        return {"bot": "unknown", "guilds": 0}


class LiveDiscordBackend(DiscordGuildBackend):
    """Real discord.py backend backed by a running discord.Client."""

    def __init__(self, client: "discord.Client") -> None:
        self._client = client

    def get_guild_name(self, guild_id: str) -> Optional[str]:
        try:
            guild = self._client.get_guild(int(guild_id))
        except ValueError:
            return None
        return guild.name if guild else None

    def get_channels(self, guild_id: str) -> list[VoiceChannelInfo]:
        try:
            guild = self._client.get_guild(int(guild_id))
        except ValueError:
            return []
        if guild is None:
            return []
        result: list[VoiceChannelInfo] = []
        for ch in guild.voice_channels:
            cat_name = ch.category.name if ch.category else ""
            result.append(VoiceChannelInfo(id=str(ch.id), name=ch.name, category=cat_name))
        return result

    def get_user_voice_channel(self, guild_id: str, user_id: str) -> tuple[Optional[str], Optional[str]]:
        try:
            guild = self._client.get_guild(int(guild_id))
            u_id = int(user_id)
        except ValueError:
            return None, None
        if guild is None:
            return None, None
        member = guild.get_member(u_id)
        if member and member.voice and member.voice.channel:
            return str(member.voice.channel.id), member.voice.channel.name
        return None, None

    async def move_member(
        self,
        guild_id: str,
        user_id: str,
        channel_id: str,
        on_log: Callable[[str], None],
    ) -> bool:
        try:
            g_id = int(guild_id)
            u_id = int(user_id)
            c_id = int(channel_id)
        except ValueError:
            on_log("Error: Invalid Discord ID.")
            return False

        guild = self._client.get_guild(g_id)
        if guild is None:
            on_log("Error: Discord server not available to bot.")
            return False

        target_channel = guild.get_channel(c_id)
        if target_channel is None:
            on_log(f"Error: Voice channel {channel_id} not found.")
            return False

        member = guild.get_member(u_id)
        if member is None:
            try:
                member = await guild.fetch_member(u_id)
            except Exception as exc:
                on_log(f"Error fetching Discord member: {exc}")
                return False

        try:
            await member.move_to(target_channel, reason="War Dogs VC Switcher")
            return True
        except discord.Forbidden:
            on_log(
                "Permission denied: make sure the bot has 'Move Members' and 'View Channel' "
                "permissions on both voice channels."
            )
            return False
        except discord.HTTPException as exc:
            on_log(f"Discord API error while moving: {exc}")
            return False

    def bot_summary(self) -> dict:
        return {
            "bot": str(self._client.user) if self._client.user else "starting",
            "guilds": len(self._client.guilds),
        }


class BotRelayServer:
    """WebSocket + HTTP server that authenticates paired PC clients and isolates per-user state."""

    def __init__(self, backend: DiscordGuildBackend, pairings: PairingStore) -> None:
        self._backend = backend
        self._pairings = pairings

        # Keyed by (guild_id, user_id)
        self._sockets: dict[tuple[str, str], set[web.WebSocketResponse]] = {}
        self._controllers: dict[tuple[str, str], VoiceSwitchController] = {}
        self._cached_vc: dict[tuple[str, str], Optional[str]] = {}

        self.app = web.Application()
        self.app.router.add_get("/health", self._handle_health)
        self.app.router.add_get("/ws", self._handle_ws)

    def is_user_connected(self, guild_id: str, user_id: str) -> bool:
        return bool(self._sockets.get((str(guild_id), str(user_id))))

    def _get_or_create_controller(self, guild_id: str, user_id: str) -> VoiceSwitchController:
        key = (guild_id, user_id)
        ctrl = self._controllers.get(key)
        if ctrl is not None:
            return ctrl

        def emit_log(msg: str) -> None:
            self._schedule_send(key, {"type": "log", "message": msg})

        def emit_status(text: str, holding: bool) -> None:
            self._schedule_send(key, {"type": "voice_state", "text": text, "holding": holding})

        def emit_cue(cue: str) -> None:
            self._schedule_send(key, {"type": "cue", "cue": cue})

        def get_current() -> Optional[str]:
            # Prefer live Discord cache; fall back to last known channel after a move.
            ch_id, _ = self._backend.get_user_voice_channel(guild_id, user_id)
            if ch_id is not None:
                self._cached_vc[key] = ch_id
                return ch_id
            return self._cached_vc.get(key)

        async def do_move(channel_id: str) -> bool:
            ok = await self._backend.move_member(guild_id, user_id, channel_id, emit_log)
            if ok:
                self._cached_vc[key] = channel_id
            return ok

        ctrl = VoiceSwitchController(
            move_fn=do_move,
            get_current_channel_fn=get_current,
            on_log=emit_log,
            on_status=emit_status,
            audio=_RemoteAudioProxy(emit_cue),  # type: ignore[arg-type]
        )
        self._controllers[key] = ctrl
        return ctrl

    def _schedule_send(self, key: tuple[str, str], payload: dict) -> None:
        sockets = list(self._sockets.get(key, ()))
        if not sockets:
            return
        data = json.dumps(payload)
        for ws in sockets:
            if not ws.closed:
                asyncio.create_task(self._safe_send_str(ws, data))

    @staticmethod
    async def _safe_send_str(ws: web.WebSocketResponse, data: str) -> None:
        try:
            await ws.send_str(data)
        except Exception:
            pass

    async def disconnect_user(self, guild_id: str, user_id: str, reason: str = "Unpaired") -> None:
        """Forcibly close any active PC client sockets for (guild_id, user_id)."""
        key = (str(guild_id), str(user_id))
        sockets = list(self._sockets.pop(key, set()))
        self._controllers.pop(key, None)
        self._cached_vc.pop(key, None)
        for ws in sockets:
            if not ws.closed:
                try:
                    await ws.close(code=4001, message=reason.encode("utf-8"))
                except Exception:
                    pass

    def notify_voice_state_update(
        self,
        guild_id: str,
        user_id: str,
        channel_id: Optional[str],
        channel_name: Optional[str],
    ) -> None:
        """Called by discord.py on_voice_state_update to push live VC state to the player."""
        key = (str(guild_id), str(user_id))
        self._cached_vc[key] = channel_id
        if not self._sockets.get(key):
            return
        ctrl = self._controllers.get(key)
        holding = bool(ctrl and ctrl.is_holding)
        if channel_id is not None and channel_name is not None:
            prefix = "RADIO → " if holding else "In: "
            text = f"{prefix}{channel_name}"
        else:
            text = "Not in VC"
            holding = False
        self._schedule_send(
            key,
            {
                "type": "voice_state",
                "channel_id": channel_id,
                "text": text,
                "holding": holding,
            },
        )

    def notify_channels_changed(self, guild_id: str) -> None:
        """Called when voice channels are added, removed, or renamed in a guild."""
        g_id = str(guild_id)
        channels = [asdict(ch) for ch in self._backend.get_channels(g_id)]
        payload = {"type": "channels", "channels": channels}
        for key in list(self._sockets.keys()):
            if key[0] == g_id:
                self._schedule_send(key, payload)

    def _extract_token(self, request: web.Request) -> str:
        auth = request.headers.get("Authorization", "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return request.query.get("token", "").strip()

    async def _handle_health(self, _request: web.Request) -> web.Response:
        info = self._backend.bot_summary()
        info["ok"] = True
        info["paired_users"] = self._pairings.count()
        info["connected_clients"] = sum(len(s) for s in self._sockets.values())
        return web.json_response(info)

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        token = self._extract_token(request)
        record: Optional[PairingRecord] = self._pairings.get_by_token(token) if token else None
        if record is None:
            return web.json_response(
                {"error": "Invalid or expired pairing token. Run /pair in Discord."},
                status=401,
            )

        guild_name = self._backend.get_guild_name(record.guild_id)
        if guild_name is None:
            return web.json_response(
                {"error": "Discord server not found. Make sure the bot is in your server."},
                status=404,
            )

        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)

        key = (record.guild_id, record.user_id)
        self._sockets.setdefault(key, set()).add(ws)
        ctrl = self._get_or_create_controller(record.guild_id, record.user_id)

        # Send initial snapshot immediately
        channels = [asdict(ch) for ch in self._backend.get_channels(record.guild_id)]
        ch_id, ch_name = self._backend.get_user_voice_channel(record.guild_id, record.user_id)
        self._cached_vc[key] = ch_id

        await ws.send_json(
            {
                "type": "welcome",
                "guild_id": record.guild_id,
                "guild_name": guild_name,
                "user_id": record.user_id,
                "username": record.username,
            }
        )
        await ws.send_json({"type": "channels", "channels": channels})
        await ws.send_json(
            {
                "type": "voice_state",
                "channel_id": ch_id,
                "text": f"In: {ch_name}" if ch_name else "Not in VC",
                "holding": False,
            }
        )
        await ws.send_json(
            {
                "type": "log",
                "message": f"Connected to War Dogs Bot • '{guild_name}' ({len(channels)} voice channels).",
            }
        )

        LOG.info("PC client connected: user=%s guild=%s", record.user_id, guild_name)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._dispatch_client_message(ctrl, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    LOG.warning("WebSocket error for user=%s: %s", record.user_id, ws.exception())
        finally:
            sock_set = self._sockets.get(key)
            if sock_set is not None:
                sock_set.discard(ws)
                if not sock_set:
                    self._sockets.pop(key, None)
            LOG.info("PC client disconnected: user=%s guild=%s", record.user_id, guild_name)

        return ws

    async def _dispatch_client_message(self, ctrl: VoiceSwitchController, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        action = data.get("type")
        if action == "switch":
            channel_id = str(data.get("channel_id", "")).strip()
            label = str(data.get("label", channel_id)).strip() or channel_id
            if channel_id:
                asyncio.create_task(ctrl.switch_to(channel_id, label))
        elif action == "hold_start":
            binding_id = str(data.get("binding_id", "")).strip()
            channel_id = str(data.get("channel_id", "")).strip()
            label = str(data.get("label", channel_id)).strip() or channel_id
            if binding_id and channel_id:
                asyncio.create_task(ctrl.hold_start(binding_id, channel_id, label))
        elif action == "hold_end":
            binding_id = str(data.get("binding_id", "")).strip()
            if binding_id:
                asyncio.create_task(ctrl.hold_end(binding_id))


def build_discord_bot(
    host: str,
    port: int,
    public_url: str,
    dev_guild_id: Optional[int] = None,
    pairings_path: Path = DEFAULT_PAIRINGS_PATH,
) -> tuple["discord.Client", BotRelayServer]:
    """Create the discord.py Client with slash commands + attached BotRelayServer."""
    if discord is None or app_commands is None:
        raise RuntimeError("discord.py is not installed. Run: pip install -r requirements.txt")

    intents = discord.Intents.none()
    intents.guilds = True
    intents.voice_states = True

    class WarDogsBot(discord.Client):
        def __init__(self) -> None:
            super().__init__(intents=intents)
            self.tree = app_commands.CommandTree(self)
            self.pairings = PairingStore(pairings_path)
            self.backend = LiveDiscordBackend(self)
            self.relay = BotRelayServer(self.backend, self.pairings)
            self._web_runner: Optional[web.AppRunner] = None
            self._synced = False

        async def setup_hook(self) -> None:
            # Start the aiohttp WebSocket/HTTP relay on the same event loop.
            self._web_runner = web.AppRunner(self.relay.app)
            await self._web_runner.setup()
            site = web.TCPSite(self._web_runner, host=host, port=port)
            await site.start()
            LOG.info("WebSocket relay listening on http://%s:%d (public: %s)", host, port, public_url)

        async def close(self) -> None:
            if self._web_runner is not None:
                await self._web_runner.cleanup()
                self._web_runner = None
            await super().close()

    client = WarDogsBot()

    @client.event
    async def on_ready() -> None:
        LOG.info("Logged into Discord as %s (id=%s)", client.user, client.user.id if client.user else "?")
        LOG.info("Connected to %d server(s): %s", len(client.guilds), [f"{g.name} ({g.id})" for g in client.guilds])

        if not client._synced:
            try:
                if dev_guild_id:
                    guild_obj = discord.Object(id=dev_guild_id)
                    client.tree.copy_global_to(guild=guild_obj)
                    synced = await client.tree.sync(guild=guild_obj)
                    LOG.info("Instant-synced %d slash command(s) to guild %d.", len(synced), dev_guild_id)
                global_synced = await client.tree.sync()
                LOG.info("Synced %d global slash command(s).", len(global_synced))
                client._synced = True
            except Exception as exc:
                LOG.error("Failed to sync slash commands: %s", exc)

    @client.event
    async def on_voice_state_update(member, _before, after) -> None:
        ch_id = str(after.channel.id) if after.channel else None
        ch_name = after.channel.name if after.channel else None
        client.relay.notify_voice_state_update(str(member.guild.id), str(member.id), ch_id, ch_name)

    @client.event
    async def on_guild_channel_create(channel) -> None:
        client.relay.notify_channels_changed(str(channel.guild.id))

    @client.event
    async def on_guild_channel_delete(channel) -> None:
        client.relay.notify_channels_changed(str(channel.guild.id))

    @client.event
    async def on_guild_channel_update(_before, after) -> None:
        client.relay.notify_channels_changed(str(after.guild.id))

    # --- Slash Commands ---

    @client.tree.command(
        name="pair",
        description="Get your personal War Dogs VC Switcher pairing token for your PC hotkey app.",
    )
    async def cmd_pair(interaction: "discord.Interaction") -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Run `/pair` inside your Discord server (not in DMs).",
                ephemeral=True,
            )
            return

        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)
        # Disconnect any previously paired session before rotating token
        await client.relay.disconnect_user(guild_id, user_id, reason="Token rotated")
        record = client.pairings.create_or_rotate(guild_id, user_id, str(interaction.user))

        msg = (
            "**War Dogs VC Switcher — Personal Pairing Ready**\n\n"
            f"**Bot Server URL:** `{public_url}`\n"
            f"**Your Pairing Token:** ||`{record.token}`||\n\n"
            "1. Open **War Dogs VC Switcher** (`WarDogsVCSwitcher.exe` or `run.bat`) on your PC.\n"
            "2. Paste the **Bot Server URL** and **Pairing Token** and click **Save & Connect**.\n"
            "3. Join any voice channel and use your in-game keybinds!\n\n"
            "**Pro Tip (Quiet Radio Switching):** In Discord → **User Settings → Notifications → Sounds**, "
            "toggle OFF **User Join**, **User Leave**, and **User Moved** so rapid channel switching stays quiet.\n\n"
            "*Keep your pairing token private—it can only move **you** in this server. "
            "Run `/pair` again anytime to rotate it, or `/unpair` to revoke it.*"
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @client.tree.command(
        name="unpair",
        description="Revoke your War Dogs VC Switcher pairing token and disconnect your PC app.",
    )
    async def cmd_unpair(interaction: "discord.Interaction") -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Run `/unpair` inside your Discord server.", ephemeral=True)
            return
        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)
        removed = client.pairings.revoke_user(guild_id, user_id)
        await client.relay.disconnect_user(guild_id, user_id, reason="Unpaired by user")
        if removed:
            await interaction.response.send_message(
                "Your pairing token has been revoked and your PC app disconnected.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "You don't currently have an active pairing token in this server.",
                ephemeral=True,
            )

    @client.tree.command(
        name="radio_status",
        description="Check your War Dogs VC Switcher pairing & voice status.",
    )
    async def cmd_radio_status(interaction: "discord.Interaction") -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Run `/radio_status` inside your Discord server.", ephemeral=True)
            return
        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)
        rec = client.pairings.get_by_user(guild_id, user_id)
        connected = client.relay.is_user_connected(guild_id, user_id)
        _, ch_name = client.backend.get_user_voice_channel(guild_id, user_id)

        lines = [
            f"**Paired:** {'Yes' if rec else 'No (run `/pair`)'}",
            f"**PC Hotkey App:** {'🟢 Connected' if connected else '⚪ Offline'}",
            f"**Current Voice Channel:** {ch_name or 'Not in a voice channel'}",
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @client.tree.command(
        name="channels",
        description="List voice channels the War Dogs bot can see and move members into.",
    )
    async def cmd_channels(interaction: "discord.Interaction") -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Run `/channels` inside your Discord server.", ephemeral=True)
            return
        me = interaction.guild.me
        lines: list[str] = []
        for ch in interaction.guild.voice_channels:
            perms = ch.permissions_for(me) if me else None
            can_move = bool(perms and perms.move_members and perms.view_channel)
            badge = "✅" if can_move else "⚠️ missing Move Members"
            cat = f"{ch.category.name} / " if ch.category else ""
            lines.append(f"{badge} **{cat}{ch.name}** (`{ch.id}`)")

        if not lines:
            await interaction.response.send_message("No voice channels found in this server.", ephemeral=True)
            return
        await interaction.response.send_message(
            "**Voice Channels Visible to War Dogs Bot:**\n" + "\n".join(lines[:30]),
            ephemeral=True,
        )

    return client, client.relay


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    load_dotenv()

    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print(
            "\nERROR: DISCORD_BOT_TOKEN is not set.\n"
            "1. Copy .env.example to .env\n"
            "2. Paste your Discord Bot Token into DISCORD_BOT_TOKEN=...\n"
            "3. Run run_bot.bat again.\n"
        )
        raise SystemExit(1)

    host = os.environ.get("BOT_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("PORT") or os.environ.get("BOT_PORT") or "8765")

    public_url = os.environ.get("PUBLIC_SERVER_URL", "").strip().rstrip("/")
    if not public_url:
        # Auto-detect common cloud host URLs if PUBLIC_SERVER_URL wasn't set explicitly
        render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip().rstrip("/")
        if render_url:
            public_url = render_url
        elif railway_domain:
            public_url = f"https://{railway_domain}"
        else:
            public_url = f"http://127.0.0.1:{port}"

    pairings_raw = os.environ.get("PAIRINGS_PATH", "").strip()
    pairings_path = Path(pairings_raw) if pairings_raw else DEFAULT_PAIRINGS_PATH

    dev_guild_raw = os.environ.get("DEV_GUILD_ID", "").strip()
    dev_guild_id = int(dev_guild_raw) if dev_guild_raw.isdigit() else None

    client, _ = build_discord_bot(
        host=host,
        port=port,
        public_url=public_url,
        dev_guild_id=dev_guild_id,
        pairings_path=pairings_path,
    )
    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()

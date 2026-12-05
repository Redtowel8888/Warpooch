"""Unit tests for War Dogs Discord VC Switcher core logic."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot_server import BotRelayServer, DiscordGuildBackend
from config import AppConfig, KeyBinding, load_config, save_config
from discord_client import VoiceChannelInfo, VoiceSwitchController
from hotkeys import HotkeyMatcher, canonicalize_combo, format_keybind, parse_combo
from pairing_store import PairingStore
from remote_client import build_ws_url


class TestConfig(unittest.TestCase):
    def test_save_and_load_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            original = AppConfig(
                bot_token="secret-token",
                guild_id="111222333",
                user_id="444555666",
                audio_cues=False,
                overlay_enabled=True,
                overlay_x=100,
                overlay_y=200,
                bindings=[
                    KeyBinding.new("Command", "mouse_x1", "hold", "999", "Command VC"),
                    KeyBinding.new("Squad 1", "alt+f9", "switch", "888", "Squad 1"),
                ],
            )
            save_config(original, cfg_path)
            loaded = load_config(cfg_path)

            self.assertEqual(loaded.bot_token, "secret-token")
            self.assertEqual(loaded.guild_id, "111222333")
            self.assertEqual(loaded.user_id, "444555666")
            self.assertFalse(loaded.audio_cues)
            self.assertEqual((loaded.overlay_x, loaded.overlay_y), (100, 200))
            self.assertEqual(len(loaded.bindings), 2)
            self.assertEqual(loaded.bindings[0].mode, "hold")
            self.assertEqual(loaded.bindings[1].keybind, "alt+f9")

    def test_missing_or_corrupt_config_returns_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.json"
            self.assertEqual(load_config(missing).bot_token, "")

            corrupt = Path(tmp) / "bad.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(load_config(corrupt).bindings, [])


class TestHotkeys(unittest.TestCase):
    def test_canonicalize_and_format(self) -> None:
        combo = canonicalize_combo({"f9", "shift", "ctrl"})
        self.assertEqual(combo, "ctrl+shift+f9")
        self.assertEqual(format_keybind(combo), "Ctrl + Shift + F9")
        self.assertEqual(format_keybind("mouse_x1"), "Mouse4 (Back)")
        self.assertEqual(parse_combo("alt+1"), (frozenset({"alt"}), "1"))

    def test_repeat_deduplication_and_release(self) -> None:
        matcher = HotkeyMatcher()
        matcher.set_bindings({"b1": "mouse_x1", "b2": "alt+1"})

        # Single key press + repeated OS key-down events should trigger only once
        self.assertEqual(matcher.handle_press("mouse_x1"), ["b1"])
        self.assertEqual(matcher.handle_press("mouse_x1"), [])
        self.assertEqual(matcher.handle_press("mouse_x1"), [])
        self.assertEqual(matcher.handle_release("mouse_x1"), ["b1"])
        self.assertEqual(matcher.handle_release("mouse_x1"), [])

    def test_modifier_combo_release_either_key(self) -> None:
        matcher = HotkeyMatcher()
        matcher.set_bindings({"b2": "alt+1"})

        # Pressing '1' without alt must NOT trigger alt+1
        self.assertEqual(matcher.handle_press("1"), [])
        self.assertEqual(matcher.handle_release("1"), [])

        # Hold alt, press 1 -> triggers
        self.assertEqual(matcher.handle_press("alt"), [])
        self.assertEqual(matcher.handle_press("1"), ["b2"])
        # Releasing alt first should still release the active hold binding
        self.assertEqual(matcher.handle_release("alt"), ["b2"])
        self.assertEqual(matcher.handle_release("1"), [])


class TestVoiceSwitchController(unittest.IsolatedAsyncioTestCase):
    async def test_tap_switch_and_not_in_vc(self) -> None:
        current_vc: list[str | None] = [None]
        moves: list[str] = []
        logs: list[str] = []

        async def fake_move(ch_id: str) -> bool:
            moves.append(ch_id)
            current_vc[0] = ch_id
            return True

        ctrl = VoiceSwitchController(
            move_fn=fake_move,
            get_current_channel_fn=lambda: current_vc[0],
            on_log=logs.append,
            on_status=lambda _t, _h: None,
        )

        # Not in VC -> fails cleanly
        self.assertFalse(await ctrl.switch_to("vc_2", "Squad 2"))
        self.assertEqual(moves, [])

        # Join VC 1, then switch to VC 2
        current_vc[0] = "vc_1"
        self.assertTrue(await ctrl.switch_to("vc_2", "Squad 2"))
        self.assertEqual(moves, ["vc_2"])
        self.assertEqual(current_vc[0], "vc_2")

    async def test_hold_and_snap_back(self) -> None:
        current_vc: list[str | None] = ["vc_squad1"]
        moves: list[str] = []

        async def fake_move(ch_id: str) -> bool:
            moves.append(ch_id)
            current_vc[0] = ch_id
            return True

        ctrl = VoiceSwitchController(
            move_fn=fake_move,
            get_current_channel_fn=lambda: current_vc[0],
            on_log=lambda _m: None,
            on_status=lambda _t, _h: None,
        )

        self.assertTrue(await ctrl.hold_start("cmd", "vc_command", "Command"))
        self.assertTrue(ctrl.is_holding)
        self.assertEqual(current_vc[0], "vc_command")

        self.assertTrue(await ctrl.hold_end("cmd"))
        self.assertFalse(ctrl.is_holding)
        self.assertEqual(current_vc[0], "vc_squad1")
        self.assertEqual(moves, ["vc_command", "vc_squad1"])

    async def test_rapid_release_while_move_in_flight(self) -> None:
        """If key is released before the first Discord API move finishes, it must still return home."""
        current_vc: list[str | None] = ["vc_home"]
        moves: list[str] = []
        move_started = asyncio.Event()
        release_move = asyncio.Event()

        async def slow_first_move(ch_id: str) -> bool:
            moves.append(ch_id)
            if len(moves) == 1:
                move_started.set()
                await release_move.wait()
            current_vc[0] = ch_id
            return True

        ctrl = VoiceSwitchController(
            move_fn=slow_first_move,
            get_current_channel_fn=lambda: current_vc[0],
            on_log=lambda _m: None,
            on_status=lambda _t, _h: None,
        )

        hold_task = asyncio.create_task(ctrl.hold_start("cmd", "vc_cmd", "Command"))
        await move_started.wait()

        # User releases the key BEFORE the first move finishes!
        end_task = asyncio.create_task(ctrl.hold_end("cmd"))
        await asyncio.sleep(0.01)

        # Now the first Discord API call finishes
        release_move.set()
        await asyncio.gather(hold_task, end_task)

        self.assertFalse(ctrl.is_holding)
        self.assertEqual(current_vc[0], "vc_home")
        self.assertEqual(moves, ["vc_cmd", "vc_home"])


class TestPairingStoreAndUrls(unittest.TestCase):
    def test_pairing_lifecycle_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pairings.json"
            store = PairingStore(path)

            rec1 = store.create_or_rotate("g1", "u1", "Dylan")
            self.assertTrue(rec1.token.startswith("wd_"))
            self.assertEqual(store.get_by_token(rec1.token).user_id, "u1")
            self.assertEqual(store.get_by_user("g1", "u1").token, rec1.token)

            # Rotating replaces the old token
            rec2 = store.create_or_rotate("g1", "u1", "Dylan")
            self.assertNotEqual(rec1.token, rec2.token)
            self.assertIsNone(store.get_by_token(rec1.token))
            self.assertEqual(store.get_by_token(rec2.token).user_id, "u1")

            # Reload from disk preserves active token
            reloaded = PairingStore(path)
            self.assertEqual(reloaded.get_by_token(rec2.token).guild_id, "g1")

            # Revoke removes it
            self.assertTrue(reloaded.revoke_user("g1", "u1"))
            self.assertIsNone(reloaded.get_by_token(rec2.token))
            self.assertFalse(reloaded.revoke_user("g1", "u1"))

    def test_build_ws_url(self) -> None:
        self.assertEqual(build_ws_url("http://127.0.0.1:8765"), "ws://127.0.0.1:8765/ws")
        self.assertEqual(build_ws_url("https://radio.example.com/"), "wss://radio.example.com/ws")
        self.assertEqual(build_ws_url("ws://localhost:8765/ws"), "ws://localhost:8765/ws")
        self.assertEqual(build_ws_url("127.0.0.1:8765"), "ws://127.0.0.1:8765/ws")

    def test_config_server_mode_and_legacy_fallback(self) -> None:
        # Legacy dict with bot_token but no connection_mode stays direct
        legacy = AppConfig.from_dict({"bot_token": "abc", "guild_id": "1", "user_id": "2"})
        self.assertEqual(legacy.connection_mode, "direct")

        # Fresh config defaults to server mode
        fresh = AppConfig.from_dict({"server_url": "https://bot.test", "pair_token": "wd_123"})
        self.assertEqual(fresh.connection_mode, "server")
        self.assertEqual(fresh.server_url, "https://bot.test")
        self.assertEqual(fresh.pair_token, "wd_123")


class _FakeDiscordBackend(DiscordGuildBackend):
    def __init__(self) -> None:
        self.channels = [
            VoiceChannelInfo(id="vc_squad1", name="Squad 1", category="War Dogs"),
            VoiceChannelInfo(id="vc_cmd", name="Command", category="War Dogs"),
        ]
        self.user_vc: dict[tuple[str, str], Optional[str]] = {}
        self.moves: list[tuple[str, str, str]] = []

    def get_guild_name(self, guild_id: str) -> str | None:
        return "War Dogs HQ" if guild_id == "guild_1" else None

    def get_channels(self, guild_id: str) -> list[VoiceChannelInfo]:
        return list(self.channels) if guild_id == "guild_1" else []

    def get_user_voice_channel(self, guild_id: str, user_id: str) -> tuple[str | None, str | None]:
        ch_id = self.user_vc.get((guild_id, user_id))
        if not ch_id:
            return None, None
        name = next((c.name for c in self.channels if c.id == ch_id), ch_id)
        return ch_id, name

    async def move_member(self, guild_id: str, user_id: str, channel_id: str, on_log) -> bool:
        self.moves.append((guild_id, user_id, channel_id))
        self.user_vc[(guild_id, user_id)] = channel_id
        return True

    def bot_summary(self) -> dict:
        return {"bot": "WarDogsBot#0001", "guilds": 1}


class TestBotRelayServer(unittest.IsolatedAsyncioTestCase):
    async def test_ws_auth_switch_hold_and_multiuser_isolation(self) -> None:
        import aiohttp
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as tmp:
            pairings = PairingStore(Path(tmp) / "pairings.json")
            rec_a = pairings.create_or_rotate("guild_1", "user_a", "Alpha")
            rec_b = pairings.create_or_rotate("guild_1", "user_b", "Bravo")

            backend = _FakeDiscordBackend()
            backend.user_vc[("guild_1", "user_a")] = "vc_squad1"
            backend.user_vc[("guild_1", "user_b")] = "vc_squad1"

            relay = BotRelayServer(backend, pairings)

            async with TestClient(TestServer(relay.app)) as client:
                # 1. Health endpoint works
                resp = await client.get("/health")
                self.assertEqual(resp.status, 200)
                health = await resp.json()
                self.assertTrue(health["ok"])
                self.assertEqual(health["paired_users"], 2)

                # 2. Bad token is rejected with 401
                bad_resp = await client.get("/ws", headers={"Authorization": "Bearer nope"})
                self.assertEqual(bad_resp.status, 401)

                # 3. Connect both Player A and Player B
                ws_a = await client.ws_connect("/ws", headers={"Authorization": f"Bearer {rec_a.token}"})
                ws_b = await client.ws_connect("/ws", headers={"Authorization": f"Bearer {rec_b.token}"})

                # Drain initial 4 handshake messages for A (welcome, channels, voice_state, log)
                init_a = [await ws_a.receive_json() for _ in range(4)]
                self.assertEqual(init_a[0]["type"], "welcome")
                self.assertEqual(init_a[0]["guild_name"], "War Dogs HQ")
                self.assertEqual(init_a[1]["type"], "channels")
                self.assertEqual(len(init_a[1]["channels"]), 2)
                self.assertEqual(init_a[2]["text"], "In: Squad 1")

                for _ in range(4):
                    await ws_b.receive_json()

                # 4. Player A triggers hold_start -> Command, then hold_end -> Squad 1
                await ws_a.send_json(
                    {"type": "hold_start", "binding_id": "b1", "channel_id": "vc_cmd", "label": "Command"}
                )
                cues_a: list[str] = []
                for _ in range(3):
                    msg = await ws_a.receive_json(timeout=2.0)
                    if msg.get("type") == "cue":
                        cues_a.append(msg["cue"])
                self.assertIn("hold_in", cues_a)

                # Player B was never moved!
                self.assertEqual(backend.user_vc[("guild_1", "user_a")], "vc_cmd")
                self.assertEqual(backend.user_vc[("guild_1", "user_b")], "vc_squad1")

                await ws_a.send_json({"type": "hold_end", "binding_id": "b1"})
                for _ in range(2):
                    msg = await ws_a.receive_json(timeout=2.0)
                    if msg.get("type") == "cue":
                        cues_a.append(msg["cue"])
                self.assertIn("hold_out", cues_a)
                self.assertEqual(backend.user_vc[("guild_1", "user_a")], "vc_squad1")

                # 5. Disconnecting / unpairing Player A closes ws_a with code 4001 while B stays online
                await relay.disconnect_user("guild_1", "user_a", reason="Unpaired")
                close_msg = await ws_a.receive(timeout=2.0)
                self.assertEqual(close_msg.type, aiohttp.WSMsgType.CLOSE)
                self.assertEqual(ws_a.close_code, 4001)
                self.assertTrue(relay.is_user_connected("guild_1", "user_b"))

                await ws_b.close()


if __name__ == "__main__":
    unittest.main()

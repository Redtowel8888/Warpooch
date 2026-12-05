"""Global keyboard & mouse hotkey manager with hold/release & recording support."""

from __future__ import annotations

import threading
from typing import Callable, Optional

try:
    from pynput import keyboard, mouse
except ImportError:  # Allows importing pure helper functions in tests without pynput
    keyboard = None  # type: ignore[assignment]
    mouse = None  # type: ignore[assignment]

MODIFIER_ORDER = ("ctrl", "alt", "shift", "win")
MODIFIER_SET = set(MODIFIER_ORDER)

# Windows virtual-key codes for numpad keys (VK_NUMPAD0..9 = 96..105)
_VK_MAP: dict[int, str] = {
    96: "num_0",
    97: "num_1",
    98: "num_2",
    99: "num_3",
    100: "num_4",
    101: "num_5",
    102: "num_6",
    103: "num_7",
    104: "num_8",
    105: "num_9",
    106: "num_mul",
    107: "num_add",
    109: "num_sub",
    110: "num_dec",
    111: "num_div",
    192: "grave",
    189: "minus",
    187: "equal",
    219: "lbracket",
    221: "rbracket",
    220: "backslash",
    186: "semicolon",
    222: "quote",
    188: "comma",
    190: "period",
    191: "slash",
}

_PRETTY_NAMES: dict[str, str] = {
    "ctrl": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Win",
    "mouse_x1": "Mouse4 (Back)",
    "mouse_x2": "Mouse5 (Forward)",
    "mouse_middle": "Mouse Middle",
    "caps_lock": "Caps Lock",
    "grave": "` (Tilde)",
    "num_0": "Num 0",
    "num_1": "Num 1",
    "num_2": "Num 2",
    "num_3": "Num 3",
    "num_4": "Num 4",
    "num_5": "Num 5",
    "num_6": "Num 6",
    "num_7": "Num 7",
    "num_8": "Num 8",
    "num_9": "Num 9",
    "num_mul": "Num *",
    "num_add": "Num +",
    "num_sub": "Num -",
    "num_dec": "Num .",
    "num_div": "Num /",
}


def canonicalize_combo(parts: set[str] | list[str] | tuple[str, ...]) -> str:
    """Normalize a collection of key tokens into canonical form like 'ctrl+alt+f9'."""
    cleaned = {p.strip().lower() for p in parts if p and p.strip()}
    mods = [m for m in MODIFIER_ORDER if m in cleaned]
    others = sorted(k for k in cleaned if k not in MODIFIER_SET)
    return "+".join(mods + others)


def parse_combo(combo: str) -> tuple[frozenset[str], str]:
    """Split a canonical combo into (required_modifiers, trigger_key)."""
    tokens = [t.strip().lower() for t in combo.split("+") if t.strip()]
    mods = frozenset(t for t in tokens if t in MODIFIER_SET)
    non_mods = [t for t in tokens if t not in MODIFIER_SET]
    if non_mods:
        return mods, non_mods[0]
    if tokens:
        return frozenset(), tokens[0]
    return frozenset(), ""


def format_keybind(combo: str) -> str:
    """Format a canonical keybind for display in the UI."""
    if not combo:
        return "(Unbound)"
    tokens = [t.strip().lower() for t in combo.split("+") if t.strip()]
    pretty = []
    for tok in tokens:
        if tok in _PRETTY_NAMES:
            pretty.append(_PRETTY_NAMES[tok])
        elif tok.startswith("f") and tok[1:].isdigit():
            pretty.append(tok.upper())
        elif len(tok) == 1:
            pretty.append(tok.upper())
        else:
            pretty.append(tok.replace("_", " ").title())
    return " + ".join(pretty)


def normalize_pynput_key(key: object) -> Optional[str]:
    """Convert a pynput keyboard key object to a canonical token string."""
    if keyboard is None:
        return None

    # Special / named keys
    if isinstance(key, keyboard.Key):
        name = key.name or ""
        if name in ("ctrl", "ctrl_l", "ctrl_r"):
            return "ctrl"
        if name in ("alt", "alt_l", "alt_r", "alt_gr"):
            return "alt"
        if name in ("shift", "shift_l", "shift_r"):
            return "shift"
        if name in ("cmd", "cmd_l", "cmd_r"):
            return "win"
        return name.lower()

    # Character / virtual-key KeyCode
    if isinstance(key, keyboard.KeyCode):
        vk = getattr(key, "vk", None)
        if vk in _VK_MAP:
            return _VK_MAP[vk]
        # Prefer VK for A-Z (65..90) and 0-9 (48..57) so Ctrl+A / Shift+1 stay consistent!
        if isinstance(vk, int):
            if 65 <= vk <= 90:
                return chr(vk).lower()
            if 48 <= vk <= 57:
                return chr(vk)
        char = getattr(key, "char", None)
        if char and char.isprintable():
            return char.lower()
    return None


def normalize_pynput_mouse_button(button: object) -> Optional[str]:
    """Convert extra mouse buttons (Mouse4/Mouse5/Middle) to canonical tokens."""
    if mouse is None:
        return None
    if button == mouse.Button.x1:
        return "mouse_x1"
    if button == mouse.Button.x2:
        return "mouse_x2"
    if button == mouse.Button.middle:
        return "mouse_middle"
    # Deliberately ignore left/right click so normal gameplay clicks are never intercepted.
    return None


class HotkeyMatcher:
    """Pure state tracker for key presses, releases, repeat deduplication, and combo matching."""

    def __init__(self) -> None:
        self.pressed: set[str] = set()
        # binding_id -> (mods, trigger_key)
        self._bindings: dict[str, tuple[frozenset[str], str]] = {}
        # binding_id -> currently active (held down)
        self.active_bindings: set[str] = set()

    def set_bindings(self, bindings: dict[str, str]) -> None:
        """Register mapping of {binding_id: canonical_keybind}."""
        self._bindings = {}
        for bid, combo in bindings.items():
            mods, trigger = parse_combo(combo)
            if trigger:
                self._bindings[bid] = (mods, trigger)
        self.active_bindings.intersection_update(self._bindings.keys())

    def handle_press(self, token: str) -> list[str]:
        """Process a key/button press. Returns list of newly activated binding IDs."""
        if not token or token in self.pressed:
            # Ignore OS key-repeat events while already held.
            return []
        self.pressed.add(token)

        current_mods = frozenset(k for k in self.pressed if k in MODIFIER_SET)
        triggered: list[str] = []

        for bid, (req_mods, trigger) in self._bindings.items():
            if bid in self.active_bindings:
                continue
            if token == trigger and current_mods == req_mods:
                self.active_bindings.add(bid)
                triggered.append(bid)
        return triggered

    def handle_release(self, token: str) -> list[str]:
        """Process a key/button release. Returns list of newly deactivated binding IDs."""
        if not token:
            return []
        self.pressed.discard(token)

        released: list[str] = []
        for bid in list(self.active_bindings):
            req_mods, trigger = self._bindings.get(bid, (frozenset(), ""))
            if token == trigger or token in req_mods:
                self.active_bindings.discard(bid)
                released.append(bid)
        return released

    def reset(self) -> list[str]:
        """Clear all pressed state and return any previously active bindings."""
        previously_active = list(self.active_bindings)
        self.pressed.clear()
        self.active_bindings.clear()
        return previously_active


class GlobalHotkeyManager:
    """Listens globally to keyboard & mouse buttons using pynput."""

    def __init__(
        self,
        on_press_binding: Callable[[str], None],
        on_release_binding: Callable[[str], None],
    ) -> None:
        self._on_press_binding = on_press_binding
        self._on_release_binding = on_release_binding
        self._matcher = HotkeyMatcher()
        self._lock = threading.Lock()
        self._enabled = True

        self._record_callback: Optional[Callable[[str], None]] = None
        self._kb_listener: Optional[object] = None
        self._mouse_listener: Optional[object] = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        released: list[str] = []
        with self._lock:
            self._enabled = enabled
            if not enabled:
                released = self._matcher.reset()
        for bid in released:
            self._on_release_binding(bid)

    def update_bindings(self, bindings: dict[str, str]) -> None:
        with self._lock:
            self._matcher.set_bindings(bindings)

    def start_recording(self, callback: Callable[[str], None]) -> None:
        """Capture the next non-modifier key or mouse side button (with any held modifiers)."""
        with self._lock:
            self._matcher.reset()
            self._record_callback = callback

    def cancel_recording(self) -> None:
        with self._lock:
            self._record_callback = None

    def start(self) -> None:
        if keyboard is None or mouse is None:
            raise RuntimeError("pynput is not installed. Run: pip install -r requirements.txt")
        if self._kb_listener is not None:
            return
        self._kb_listener = keyboard.Listener(
            on_press=self._handle_kb_press,
            on_release=self._handle_kb_release,
        )
        self._mouse_listener = mouse.Listener(on_click=self._handle_mouse_click)
        self._kb_listener.start()
        self._mouse_listener.start()

    def stop(self) -> None:
        if self._kb_listener is not None:
            try:
                self._kb_listener.stop()
            except Exception:
                pass
            self._kb_listener = None
        if self._mouse_listener is not None:
            try:
                self._mouse_listener.stop()
            except Exception:
                pass
            self._mouse_listener = None

    def _on_token_press(self, token: Optional[str]) -> None:
        if not token:
            return
        record_cb: Optional[Callable[[str], None]] = None
        recorded_combo: Optional[str] = None
        triggered: list[str] = []

        with self._lock:
            if self._record_callback is not None:
                if token == "esc":
                    # Escape cancels recording
                    record_cb = self._record_callback
                    self._record_callback = None
                    recorded_combo = ""
                elif token in MODIFIER_SET:
                    self._matcher.pressed.add(token)
                else:
                    mods = {k for k in self._matcher.pressed if k in MODIFIER_SET}
                    recorded_combo = canonicalize_combo(mods | {token})
                    record_cb = self._record_callback
                    self._record_callback = None
                    self._matcher.pressed.clear()
            elif self._enabled:
                triggered = self._matcher.handle_press(token)

        if record_cb is not None and recorded_combo is not None:
            record_cb(recorded_combo)
            return

        for bid in triggered:
            self._on_press_binding(bid)

    def _on_token_release(self, token: Optional[str]) -> None:
        if not token:
            return
        released: list[str] = []
        with self._lock:
            if self._record_callback is not None:
                self._matcher.pressed.discard(token)
                return
            if self._enabled:
                released = self._matcher.handle_release(token)

        for bid in released:
            self._on_release_binding(bid)

    def _handle_kb_press(self, key: object) -> None:
        self._on_token_press(normalize_pynput_key(key))

    def _handle_kb_release(self, key: object) -> None:
        self._on_token_release(normalize_pynput_key(key))

    def _handle_mouse_click(self, _x: int, _y: int, button: object, pressed: bool) -> None:
        token = normalize_pynput_mouse_button(button)
        if not token:
            return
        if pressed:
            self._on_token_press(token)
        else:
            self._on_token_release(token)

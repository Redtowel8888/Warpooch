"""War Dogs Discord Voice-Channel Switcher — Desktop GUI & Mini HUD Overlay."""

from __future__ import annotations

import datetime
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional

from audio import AudioCues
from config import AppConfig, BindingMode, ConnectionMode, KeyBinding, load_config, save_config
from discord_client import DiscordVoiceBridge, VoiceChannelInfo
from hotkeys import GlobalHotkeyManager, format_keybind
from remote_client import RemoteBotBridge

# Discord-inspired dark palette
BG_ROOT = "#1E1F22"
BG_CARD = "#2B2D31"
BG_INPUT = "#111214"
FG_TEXT = "#F2F3F5"
FG_MUTED = "#B5BAC1"
ACCENT = "#5865F2"
ACCENT_HOVER = "#4752C4"
GREEN = "#23A55A"
AMBER = "#F0B232"
RED = "#DA373C"
BORDER = "#3F4147"

SETUP_GUIDE_TEXT = """How to connect to the War Dogs Discord Bot:

=== FOR PLAYERS (Shared Bot Server — Recommended) ===
1. Make sure the War Dogs Bot is online in your Discord server.
2. In any text channel on your Discord server, run the slash command:
      /pair
   (The bot replies privately—only you can see your personal token.)
3. Copy the Bot Server URL and your Pairing Token into this app, then click "Save & Connect".
4. Join any voice channel in your server, add your keybinds, and you're live!
   • Tip: Bind Mouse4 / Mouse5 (side thumb buttons), F-keys, Numpad, or combos like Alt+1.
   • Quiet Switching Tip: In Discord → User Settings → Notifications → Sounds, turn OFF "User Join", "User Leave", and "User Moved" so rapid channel switching stays quiet.
   • Run /unpair in Discord anytime to revoke your token.

=== FOR SERVER ADMINS (Running the Bot Server) ===
1. Open the Discord Developer Portal:
   https://discord.com/developers/applications
   Click "New Application" (e.g. "War Dogs Radio").
2. Open the "Bot" tab → click "Reset Token" → copy the Bot Token.
3. Open "OAuth2" → "URL Generator":
   • Scopes: check  bot  AND  applications.commands
   • Bot Permissions: check  Move Members  and  View Channels
   • Open the generated URL to invite the bot to your Discord server.
4. Copy .env.example to .env, paste your DISCORD_BOT_TOKEN (and optional DEV_GUILD_ID for instant slash commands), and double-click run_bot.bat!
"""


class MiniOverlay:
    """Small, draggable, always-on-top HUD pill showing active voice channel / radio state."""

    def __init__(self, master: tk.Tk, x: int, y: int, on_move: callable) -> None:
        self._on_move = on_move
        self.win = tk.Toplevel(master)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        try:
            self.win.attributes("-alpha", 0.88)
        except tk.TclError:
            pass
        self.win.configure(bg=BG_INPUT)
        self.win.geometry(f"+{max(0, x)}+{max(0, y)}")

        self._frame = tk.Frame(
            self.win,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=10,
            pady=5,
        )
        self._frame.pack(fill="both", expand=True)

        self._dot = tk.Label(
            self._frame,
            text="●",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 10, "bold"),
        )
        self._dot.pack(side="left", padx=(0, 6))

        self._label = tk.Label(
            self._frame,
            text="Disconnected",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 9, "bold"),
        )
        self._label.pack(side="left")

        self._drag_x = 0
        self._drag_y = 0
        for widget in (self.win, self._frame, self._dot, self._label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._do_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x
        self._drag_y = event.y

    def _do_drag(self, event: tk.Event) -> None:
        nx = self.win.winfo_x() + (event.x - self._drag_x)
        ny = self.win.winfo_y() + (event.y - self._drag_y)
        self.win.geometry(f"+{nx}+{ny}")

    def _end_drag(self, _event: tk.Event) -> None:
        self._on_move(self.win.winfo_x(), self.win.winfo_y())

    def set_status(self, text: str, state: str = "idle") -> None:
        """state: 'idle' | 'vc' | 'radio' | 'error'"""
        if state == "radio":
            bg, border, dot_fg, text_fg = "#3A2A08", AMBER, AMBER, "#FFE8A3"
        elif state == "vc":
            bg, border, dot_fg, text_fg = BG_CARD, GREEN, GREEN, FG_TEXT
        elif state == "error":
            bg, border, dot_fg, text_fg = BG_CARD, RED, RED, FG_TEXT
        else:
            bg, border, dot_fg, text_fg = BG_CARD, BORDER, FG_MUTED, FG_MUTED

        self._frame.configure(bg=bg, highlightbackground=border)
        self._dot.configure(bg=bg, fg=dot_fg)
        self._label.configure(bg=bg, fg=text_fg, text=text)

    def set_visible(self, visible: bool) -> None:
        if visible:
            self.win.deiconify()
        else:
            self.win.withdraw()


class WarDogsSwitcherApp:
    """Main Tkinter application."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("War Dogs • Discord VC Switcher")
        self.root.geometry("760x680")
        self.root.minsize(680, 600)
        self.root.configure(bg=BG_ROOT)

        self.config: AppConfig = load_config()
        self.channels: list[VoiceChannelInfo] = []
        self._recorded_keybind: str = ""
        self._show_token = False
        self._show_pair_token = False

        self.audio = AudioCues(enabled=self.config.audio_cues)
        self.hotkeys = GlobalHotkeyManager(
            on_press_binding=self._on_hotkey_press,
            on_release_binding=self._on_hotkey_release,
        )
        self.direct_bridge = DiscordVoiceBridge(
            on_log=lambda msg: self.root.after(0, self._log, msg),
            on_connection_change=lambda ok, txt: self.root.after(0, self._on_conn_change, ok, txt),
            on_channels_updated=lambda chs: self.root.after(0, self._on_channels_updated, chs),
            on_voice_state=lambda txt, holding: self.root.after(0, self._on_voice_state, txt, holding),
            audio=self.audio,
        )
        self.remote_bridge = RemoteBotBridge(
            on_log=lambda msg: self.root.after(0, self._log, msg),
            on_connection_change=lambda ok, txt: self.root.after(0, self._on_conn_change, ok, txt),
            on_channels_updated=lambda chs: self.root.after(0, self._on_channels_updated, chs),
            on_voice_state=lambda txt, holding: self.root.after(0, self._on_voice_state, txt, holding),
            audio=self.audio,
        )

        self._configure_styles()
        self._build_ui()

        self.overlay = MiniOverlay(
            self.root,
            self.config.overlay_x,
            self.config.overlay_y,
            on_move=self._on_overlay_moved,
        )
        self.overlay.set_visible(self.config.overlay_enabled)

        self._refresh_bindings_table()
        self._sync_hotkeys()

        try:
            self.hotkeys.start()
            self._log("Global hotkey listener active (works in-game).")
        except Exception as exc:
            self._log(f"Hotkey listener error: {exc}")

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # Auto-connect if credentials for the active mode are already saved
        if self.config.connection_mode == "server":
            if self.config.server_url and self.config.pair_token:
                self.root.after(250, self._connect_clicked)
        else:
            if self.config.bot_token and self.config.guild_id and self.config.user_id:
                self.root.after(250, self._connect_clicked)

    @property
    def bridge(self):
        return self.remote_bridge if self.config.connection_mode == "server" else self.direct_bridge

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Treeview",
            background=BG_INPUT,
            foreground=FG_TEXT,
            fieldbackground=BG_INPUT,
            rowheight=28,
            borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=BG_CARD,
            foreground=FG_MUTED,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Treeview", background=[("selected", ACCENT)])
        style.configure(
            "TCombobox",
            fieldbackground=BG_INPUT,
            background=BG_CARD,
            foreground=FG_TEXT,
            arrowcolor=FG_TEXT,
        )

    def _build_ui(self) -> None:
        # --- Header ---
        header = tk.Frame(self.root, bg=BG_ROOT, padx=16, pady=12)
        header.pack(fill="x")

        tk.Label(
            header,
            text="WAR DOGS • DISCORD VC SWITCHER",
            bg=BG_ROOT,
            fg=FG_TEXT,
            font=("Segoe UI", 13, "bold"),
        ).pack(side="left")

        self.btn_guide = tk.Button(
            header,
            text="Setup Guide",
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BORDER,
            activeforeground=FG_TEXT,
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._show_setup_guide,
        )
        self.btn_guide.pack(side="right", padx=(8, 0))

        self.btn_hotkeys_toggle = tk.Button(
            header,
            text="Hotkeys: ON",
            bg=GREEN,
            fg="#FFFFFF",
            activebackground="#1E8C4C",
            activeforeground="#FFFFFF",
            relief="flat",
            padx=10,
            pady=4,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._toggle_hotkeys,
        )
        self.btn_hotkeys_toggle.pack(side="right")

        # --- Connection Card ---
        conn_card = tk.Frame(self.root, bg=BG_CARD, padx=14, pady=12)
        conn_card.pack(fill="x", padx=16, pady=(0, 10))

        top_row = tk.Frame(conn_card, bg=BG_CARD)
        top_row.pack(fill="x", pady=(0, 8))

        tk.Label(
            top_row,
            text="Discord Bot Connection",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        self.var_conn_mode = tk.StringVar(value=self.config.connection_mode)
        mode_wrap = tk.Frame(top_row, bg=BG_CARD)
        mode_wrap.pack(side="left", padx=(14, 0))
        tk.Radiobutton(
            mode_wrap,
            text="Shared Bot (/pair)",
            variable=self.var_conn_mode,
            value="server",
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 8, "bold"),
            command=self._on_conn_mode_changed,
        ).pack(side="left", padx=(0, 8))
        tk.Radiobutton(
            mode_wrap,
            text="Direct Token (Solo)",
            variable=self.var_conn_mode,
            value="direct",
            bg=BG_CARD,
            fg=FG_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 8),
            command=self._on_conn_mode_changed,
        ).pack(side="left")

        self.lbl_conn_status = tk.Label(
            top_row,
            text="● Disconnected",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_conn_status.pack(side="right")

        self._form_container = tk.Frame(conn_card, bg=BG_CARD)
        self._form_container.pack(fill="x")

        # Shared Bot Server Form (/pair)
        self.server_form = tk.Frame(self._form_container, bg=BG_CARD)
        self.server_form.columnconfigure(1, weight=1)

        tk.Label(self.server_form, text="Bot Server URL:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=0, column=0, sticky="w", pady=4
        )
        self.var_server_url = tk.StringVar(value=self.config.server_url)
        tk.Entry(
            self.server_form,
            textvariable=self.var_server_url,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 9),
        ).grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=4, ipady=4)

        tk.Label(self.server_form, text="Pairing Token:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=1, column=0, sticky="w", pady=4
        )
        pair_wrap = tk.Frame(self.server_form, bg=BG_CARD)
        pair_wrap.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)
        pair_wrap.columnconfigure(0, weight=1)

        self.var_pair_token = tk.StringVar(value=self.config.pair_token)
        self.ent_pair_token = tk.Entry(
            pair_wrap,
            textvariable=self.var_pair_token,
            show="•",
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 9),
        )
        self.ent_pair_token.grid(row=0, column=0, sticky="ew", ipady=4, padx=(0, 6))

        self.btn_show_pair = tk.Button(
            pair_wrap,
            text="Show",
            bg=BORDER,
            fg=FG_TEXT,
            relief="flat",
            padx=8,
            cursor="hand2",
            command=self._toggle_show_pair_token,
        )
        self.btn_show_pair.grid(row=0, column=1)

        tk.Label(
            self.server_form,
            text="Tip: Run /pair in your Discord server to get your personal Pairing Token.",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8),
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 0))

        # Direct Solo Bot Form (legacy/solo)
        self.direct_form = tk.Frame(self._form_container, bg=BG_CARD)
        self.direct_form.columnconfigure(1, weight=1)
        self.direct_form.columnconfigure(3, weight=1)

        tk.Label(self.direct_form, text="Bot Token:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=0, column=0, sticky="w", pady=4
        )
        token_wrap = tk.Frame(self.direct_form, bg=BG_CARD)
        token_wrap.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(8, 0), pady=4)
        token_wrap.columnconfigure(0, weight=1)

        self.var_token = tk.StringVar(value=self.config.bot_token)
        self.ent_token = tk.Entry(
            token_wrap,
            textvariable=self.var_token,
            show="•",
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 9),
        )
        self.ent_token.grid(row=0, column=0, sticky="ew", ipady=4, padx=(0, 6))

        self.btn_show_token = tk.Button(
            token_wrap,
            text="Show",
            bg=BORDER,
            fg=FG_TEXT,
            relief="flat",
            padx=8,
            cursor="hand2",
            command=self._toggle_show_token,
        )
        self.btn_show_token.grid(row=0, column=1)

        tk.Label(self.direct_form, text="Server ID:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=1, column=0, sticky="w", pady=4
        )
        self.var_guild = tk.StringVar(value=self.config.guild_id)
        tk.Entry(
            self.direct_form,
            textvariable=self.var_guild,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 9),
        ).grid(row=1, column=1, sticky="ew", padx=(8, 12), pady=4, ipady=4)

        tk.Label(self.direct_form, text="Your User ID:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=1, column=2, sticky="w", pady=4
        )
        self.var_user = tk.StringVar(value=self.config.user_id)
        tk.Entry(
            self.direct_form,
            textvariable=self.var_user,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 9),
        ).grid(row=1, column=3, sticky="ew", padx=(8, 0), pady=4, ipady=4)

        self._render_conn_form()

        # Controls row
        ctrl_row = tk.Frame(conn_card, bg=BG_CARD)
        ctrl_row.pack(fill="x", pady=(8, 0))

        self.btn_connect = tk.Button(
            ctrl_row,
            text="Save & Connect",
            bg=ACCENT,
            fg="#FFFFFF",
            activebackground=ACCENT_HOVER,
            activeforeground="#FFFFFF",
            relief="flat",
            padx=14,
            pady=5,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._connect_clicked,
        )
        self.btn_connect.pack(side="left")

        self.var_audio = tk.BooleanVar(value=self.config.audio_cues)
        tk.Checkbutton(
            ctrl_row,
            text="Radio Audio Beeps",
            variable=self.var_audio,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            command=self._on_prefs_changed,
        ).pack(side="left", padx=(16, 8))

        self.var_overlay = tk.BooleanVar(value=self.config.overlay_enabled)
        tk.Checkbutton(
            ctrl_row,
            text="Mini HUD Overlay",
            variable=self.var_overlay,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            command=self._on_prefs_changed,
        ).pack(side="left", padx=(4, 8))

        self.lbl_vc_status = tk.Label(
            ctrl_row,
            text="Voice: —",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_vc_status.pack(side="right")

        # --- Keybinds Card ---
        kb_card = tk.Frame(self.root, bg=BG_CARD, padx=14, pady=12)
        kb_card.pack(fill="both", expand=True, padx=16, pady=(0, 10))

        kb_header = tk.Frame(kb_card, bg=BG_CARD)
        kb_header.pack(fill="x", pady=(0, 6))

        tk.Label(
            kb_header,
            text="Voice Channel Keybinds",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        tk.Button(
            kb_header,
            text="Delete Selected",
            bg=RED,
            fg="#FFFFFF",
            activebackground="#B62D31",
            activeforeground="#FFFFFF",
            relief="flat",
            padx=10,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            command=self._delete_selected_binding,
        ).pack(side="right")

        cols = ("label", "keybind", "mode", "channel")
        self.tree = ttk.Treeview(kb_card, columns=cols, show="headings", height=6)
        self.tree.heading("label", text="Label")
        self.tree.heading("keybind", text="Keybind")
        self.tree.heading("mode", text="Mode")
        self.tree.heading("channel", text="Target Voice Channel")
        self.tree.column("label", width=150)
        self.tree.column("keybind", width=140)
        self.tree.column("mode", width=140)
        self.tree.column("channel", width=220)
        self.tree.pack(fill="both", expand=True, pady=(0, 10))

        # Add Binding Form
        add_frame = tk.Frame(kb_card, bg=BG_ROOT, padx=10, pady=10)
        add_frame.pack(fill="x")
        add_frame.columnconfigure(1, weight=1)
        add_frame.columnconfigure(3, weight=1)

        tk.Label(add_frame, text="Channel:", bg=BG_ROOT, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=0, column=0, sticky="w", pady=3
        )
        self.var_channel = tk.StringVar()
        self.cmb_channel = ttk.Combobox(add_frame, textvariable=self.var_channel, width=26)
        self.cmb_channel.grid(row=0, column=1, sticky="ew", padx=(6, 12), pady=3)

        tk.Label(add_frame, text="Mode:", bg=BG_ROOT, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=0, column=2, sticky="w", pady=3
        )
        self.var_mode = tk.StringVar(value="Hold & Return (Radio)")
        self.cmb_mode = ttk.Combobox(
            add_frame,
            textvariable=self.var_mode,
            values=["Hold & Return (Radio)", "Tap Switch"],
            state="readonly",
            width=22,
        )
        self.cmb_mode.grid(row=0, column=3, sticky="ew", padx=(6, 0), pady=3)

        tk.Label(add_frame, text="Label:", bg=BG_ROOT, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=1, column=0, sticky="w", pady=3
        )
        self.var_label = tk.StringVar()
        tk.Entry(
            add_frame,
            textvariable=self.var_label,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9),
        ).grid(row=1, column=1, sticky="ew", padx=(6, 12), pady=3, ipady=3)

        tk.Label(add_frame, text="Keybind:", bg=BG_ROOT, fg=FG_MUTED, font=("Segoe UI", 9)).grid(
            row=1, column=2, sticky="w", pady=3
        )
        key_wrap = tk.Frame(add_frame, bg=BG_ROOT)
        key_wrap.grid(row=1, column=3, sticky="ew", padx=(6, 0), pady=3)
        key_wrap.columnconfigure(0, weight=1)

        self.btn_record = tk.Button(
            key_wrap,
            text="Click to Record Key / Mouse4-5",
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BORDER,
            activeforeground=FG_TEXT,
            relief="flat",
            padx=8,
            pady=4,
            cursor="hand2",
            command=self._start_record_keybind,
        )
        self.btn_record.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        tk.Button(
            key_wrap,
            text="+ Add",
            bg=GREEN,
            fg="#FFFFFF",
            activebackground="#1E8C4C",
            activeforeground="#FFFFFF",
            relief="flat",
            padx=12,
            pady=4,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._add_binding,
        ).grid(row=0, column=1)

        # --- Activity Log ---
        log_card = tk.Frame(self.root, bg=BG_CARD, padx=14, pady=8)
        log_card.pack(fill="x", padx=16, pady=(0, 14))

        tk.Label(
            log_card,
            text="Activity Log",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w", pady=(0, 4))

        self.txt_log = tk.Text(
            log_card,
            height=5,
            bg=BG_INPUT,
            fg=FG_MUTED,
            relief="flat",
            font=("Consolas", 8),
            state="disabled",
            wrap="word",
        )
        self.txt_log.pack(fill="x")

    # --- Actions & Event Handlers ---

    def _log(self, message: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{ts}] {message}\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _render_conn_form(self) -> None:
        self.server_form.pack_forget()
        self.direct_form.pack_forget()
        if self.var_conn_mode.get() == "server":
            self.server_form.pack(fill="x")
        else:
            self.direct_form.pack(fill="x")

    def _on_conn_mode_changed(self) -> None:
        new_mode: ConnectionMode = "server" if self.var_conn_mode.get() == "server" else "direct"
        if new_mode == self.config.connection_mode:
            return
        # Disconnect active bridge cleanly before switching modes
        if self.bridge.is_connected:
            self.bridge.disconnect()
        self.config.connection_mode = new_mode
        save_config(self.config)
        self._render_conn_form()

    def _toggle_show_token(self) -> None:
        self._show_token = not self._show_token
        self.ent_token.configure(show="" if self._show_token else "•")
        self.btn_show_token.configure(text="Hide" if self._show_token else "Show")

    def _toggle_show_pair_token(self) -> None:
        self._show_pair_token = not self._show_pair_token
        self.ent_pair_token.configure(show="" if self._show_pair_token else "•")
        self.btn_show_pair.configure(text="Hide" if self._show_pair_token else "Show")

    def _toggle_hotkeys(self) -> None:
        new_state = not self.hotkeys.enabled
        self.hotkeys.set_enabled(new_state)
        if new_state:
            self.btn_hotkeys_toggle.configure(text="Hotkeys: ON", bg=GREEN)
            self._log("Hotkeys resumed.")
        else:
            self.btn_hotkeys_toggle.configure(text="Hotkeys: PAUSED", bg=AMBER)
            self._log("Hotkeys paused.")

    def _on_prefs_changed(self) -> None:
        self.config.audio_cues = self.var_audio.get()
        self.config.overlay_enabled = self.var_overlay.get()
        self.audio.enabled = self.config.audio_cues
        self.overlay.set_visible(self.config.overlay_enabled)
        save_config(self.config)

    def _on_overlay_moved(self, x: int, y: int) -> None:
        self.config.overlay_x = x
        self.config.overlay_y = y
        save_config(self.config)

    def _connect_clicked(self) -> None:
        if self.bridge.is_connected or getattr(self.bridge, "is_active", False):
            self.bridge.disconnect()
            return
        self.config.connection_mode = "server" if self.var_conn_mode.get() == "server" else "direct"
        if self.config.connection_mode == "server":
            self.config.server_url = self.var_server_url.get().strip() or "http://127.0.0.1:8765"
            self.config.pair_token = self.var_pair_token.get().strip()
            save_config(self.config)
            self.remote_bridge.connect(self.config.server_url, self.config.pair_token)
        else:
            self.config.bot_token = self.var_token.get().strip()
            self.config.guild_id = self.var_guild.get().strip()
            self.config.user_id = self.var_user.get().strip()
            save_config(self.config)
            self.direct_bridge.connect(self.config.bot_token, self.config.guild_id, self.config.user_id)

    def _on_conn_change(self, connected: bool, status_text: str) -> None:
        if connected:
            self.lbl_conn_status.configure(text=f"● {status_text}", fg=GREEN)
            self.btn_connect.configure(text="Disconnect", bg=RED)
        else:
            is_trying = "connecting" in status_text.lower()
            color = AMBER if is_trying else FG_MUTED
            self.lbl_conn_status.configure(text=f"● {status_text}", fg=color)
            if is_trying:
                self.btn_connect.configure(text="Cancel", bg=RED)
            else:
                self.btn_connect.configure(text="Save & Connect", bg=ACCENT)
            self.overlay.set_status(status_text, "idle")

    def _on_channels_updated(self, channels: list[VoiceChannelInfo]) -> None:
        self.channels = channels
        values = [f"{ch.display_name} ({ch.id})" for ch in channels]
        self.cmb_channel.configure(values=values)
        if values and not self.var_channel.get():
            self.var_channel.set(values[0])

        # Backfill channel names on existing bindings if matched
        by_id = {ch.id: ch.display_name for ch in channels}
        changed = False
        for b in self.config.bindings:
            if b.channel_id in by_id and b.channel_name != by_id[b.channel_id]:
                b.channel_name = by_id[b.channel_id]
                changed = True
        if changed:
            save_config(self.config)
            self._refresh_bindings_table()

    def _on_voice_state(self, text: Optional[str], holding: bool) -> None:
        if not text:
            self.lbl_vc_status.configure(text="Voice: —", fg=FG_MUTED)
            self.overlay.set_status("Disconnected", "idle")
            return
        if holding:
            self.lbl_vc_status.configure(text=text, fg=AMBER)
            self.overlay.set_status(text, "radio")
        elif text == "Not in VC":
            self.lbl_vc_status.configure(text="Voice: Not in VC", fg=FG_MUTED)
            self.overlay.set_status("Not in VC", "idle")
        else:
            self.lbl_vc_status.configure(text=text, fg=GREEN)
            self.overlay.set_status(text.replace("In: ", ""), "vc")

    def _start_record_keybind(self) -> None:
        self.btn_record.configure(
            text="Press key / combo / Mouse4-5 (Esc = cancel)...",
            bg=AMBER,
            fg="#111214",
        )
        self.hotkeys.start_recording(lambda combo: self.root.after(0, self._finish_record_keybind, combo))

    def _finish_record_keybind(self, combo: str) -> None:
        if combo:
            self._recorded_keybind = combo
            self.btn_record.configure(text=format_keybind(combo), bg=ACCENT, fg="#FFFFFF")
        else:
            self.btn_record.configure(
                text=format_keybind(self._recorded_keybind)
                if self._recorded_keybind
                else "Click to Record Key / Mouse4-5",
                bg=BG_CARD,
                fg=FG_TEXT,
            )

    def _resolve_selected_channel(self) -> tuple[str, str]:
        raw = self.var_channel.get().strip()
        if not raw:
            return "", ""
        # Match dropdown format: "Category / Name (123456789)"
        for ch in self.channels:
            if raw == f"{ch.display_name} ({ch.id})" or raw == ch.id:
                return ch.id, ch.display_name
        # Fallback: user typed a numeric channel ID directly
        if raw.isdigit():
            return raw, f"Channel {raw}"
        # Fallback: extract trailing "(12345)"
        if raw.endswith(")") and "(" in raw:
            possible_id = raw[raw.rfind("(") + 1 : -1].strip()
            if possible_id.isdigit():
                name = raw[: raw.rfind("(")].strip()
                return possible_id, name
        return "", ""

    def _add_binding(self) -> None:
        channel_id, channel_name = self._resolve_selected_channel()
        if not channel_id:
            messagebox.showwarning(
                "Select a Voice Channel",
                "Connect to your server and pick a Voice Channel from the dropdown (or enter a numeric Channel ID).",
            )
            return
        if not self._recorded_keybind:
            messagebox.showwarning("Record a Keybind", "Click 'Record Key' and press a key or Mouse4/Mouse5 first.")
            return

        # Warn if duplicate keybind exists
        for existing in self.config.bindings:
            if existing.keybind == self._recorded_keybind:
                messagebox.showwarning(
                    "Duplicate Keybind",
                    f"{format_keybind(self._recorded_keybind)} is already bound to '{existing.label}'.",
                )
                return

        mode: BindingMode = "hold" if "Hold" in self.var_mode.get() else "switch"
        label = self.var_label.get().strip() or channel_name
        binding = KeyBinding.new(
            label=label,
            keybind=self._recorded_keybind,
            mode=mode,
            channel_id=channel_id,
            channel_name=channel_name,
        )
        self.config.bindings.append(binding)
        save_config(self.config)

        # Reset add inputs
        self._recorded_keybind = ""
        self.var_label.set("")
        self.btn_record.configure(text="Click to Record Key / Mouse4-5", bg=BG_CARD, fg=FG_TEXT)

        self._refresh_bindings_table()
        self._sync_hotkeys()
        self._log(f"Added {mode.upper()} keybind {format_keybind(binding.keybind)} → {binding.label}.")

    def _delete_selected_binding(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        ids_to_remove = set(selected)
        self.config.bindings = [b for b in self.config.bindings if b.id not in ids_to_remove]
        save_config(self.config)
        self._refresh_bindings_table()
        self._sync_hotkeys()
        self._log("Removed selected keybind.")

    def _refresh_bindings_table(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for b in self.config.bindings:
            mode_label = "Hold & Return (Radio)" if b.mode == "hold" else "Tap Switch"
            ch_label = b.channel_name or b.channel_id
            self.tree.insert(
                "",
                "end",
                iid=b.id,
                values=(b.label, format_keybind(b.keybind), mode_label, ch_label),
            )

    def _sync_hotkeys(self) -> None:
        self.hotkeys.update_bindings({b.id: b.keybind for b in self.config.bindings if b.keybind})

    def _find_binding(self, binding_id: str) -> Optional[KeyBinding]:
        for b in self.config.bindings:
            if b.id == binding_id:
                return b
        return None

    def _on_hotkey_press(self, binding_id: str) -> None:
        binding = self._find_binding(binding_id)
        if not binding or not binding.channel_id:
            return
        if not self.bridge.is_connected:
            self.root.after(0, self._log, "Ignored keybind: Discord bot is not connected.")
            return
        if binding.mode == "hold":
            self.bridge.trigger_hold_start(binding.id, binding.channel_id, binding.label)
        else:
            self.bridge.trigger_switch(binding.channel_id, binding.label)

    def _on_hotkey_release(self, binding_id: str) -> None:
        binding = self._find_binding(binding_id)
        if not binding or binding.mode != "hold":
            return
        if self.bridge.is_connected:
            self.bridge.trigger_hold_end(binding.id)

    def _show_setup_guide(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Discord Bot Setup Guide")
        win.geometry("560x440")
        win.configure(bg=BG_ROOT)
        win.transient(self.root)

        txt = tk.Text(
            win,
            bg=BG_CARD,
            fg=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9),
            wrap="word",
            padx=14,
            pady=12,
        )
        txt.insert("1.0", SETUP_GUIDE_TEXT.strip())
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, padx=14, pady=(14, 8))

        tk.Button(
            win,
            text="Close",
            bg=ACCENT,
            fg="#FFFFFF",
            relief="flat",
            padx=16,
            pady=5,
            cursor="hand2",
            command=win.destroy,
        ).pack(pady=(0, 14))

    def _on_close(self) -> None:
        self.hotkeys.stop()
        self.remote_bridge.disconnect()
        self.direct_bridge.disconnect()
        self.audio.close()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    WarDogsSwitcherApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

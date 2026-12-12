"""main.py - Jarvis-Lite (DesktopAgent): dark floating Tkinter window.

Voice aur text dono mode chalte hain. Mic na ho / internet na ho to bhi
text input + offline Hinglish parser kaam karta hai.
Run:  python main.py        (GUI)
      python main.py --cli  (terminal fallback, no window)
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox

import config_manager
import security_core
from ai_brain import (AIBrain, AutonomousAgent, DEFAULT_MODEL,
                      DEFAULT_VISION_MODEL, OFFLINE_MODE_LABEL)
from ai_cursor import AICursorOverlay, EmergencyStop
from app_config import (append_history, clear_history as clear_saved_history,
                        load_config, load_history, save_config)
from pc_tools import PCTools
from voice_engine import VoiceEngine, resolve_language, ELEVENLABS_VOICE_ID
from voice_input import VoiceInput
from downloader import DownloadManager
from scheduler import Scheduler

BG = "#111318"
PANEL = "#1B1F27"
TEXT_FG = "#E8EAED"
MUTED = "#9AA0A6"
ACCENT = "#00C2A8"
ENTRY_BG = "#222834"


def _app_icon_path() -> str:
    """app_icon.ico location: PyInstaller bundle (_MEIPASS) or script dir."""
    base = getattr(sys, "_MEIPASS", None) \
        or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "app_icon.ico")

STATUS_COLORS = {
    "Idle": "#8A919C",
    "Listening": "#4DA3FF",
    "Thinking": "#FFB224",
    "Thinking (slow)": "#FFB224",
    "Speaking": "#B388FF",
}

# Isse zyada Thinking rahe to watchdog notice dikhata hai (window hang nahi
# hai - AI timeout hote hi offline fallback jawab dega).
SLOW_THINKING_SECONDS = 15

GREETING = ("Jarvis-Lite ready hai. Mic button dabakar boliye, ya neeche "
            "type karke Send kijiye. Try: 'Chrome kholo', 'Battery batao', "
            "'Volume badhao', 'Screenshot lo'. Autonomous mode mein goal "
            "dijiye - agent screen dekhkar khud steps karega (Stop: Esc). "
            "AI mode Settings (⚙) se badal sakte hain: Online (NVIDIA) ya "
            "Local Offline (Celeron-Safe) - bina internet bhi chalega.")

# Hybrid AI modes (Settings dropdown). The offline label is exact spec
# text: selecting it routes everything to local Ollama on this laptop.
AI_MODE_LABELS = {
    "auto": "Auto (Online -> Offline)",
    "online": "Online (NVIDIA NIM)",
    "offline": OFFLINE_MODE_LABEL,
}
AI_MODE_BY_LABEL = {label: code for code, label in AI_MODE_LABELS.items()}

VOICE_LANGUAGE_LABELS = ["Auto / Hinglish", "English", "Hindi", "Urdu"]
_LABEL_BY_CODE = {"auto": "Auto / Hinglish", "en-IN": "English",
                  "hi-IN": "Hindi", "ur-PK": "Urdu", "ur-IN": "Urdu"}


class JarvisApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.voice = VoiceEngine()
        # Shared emergency-stop flag: a plain threading.Event is the single
        # source of truth for Esc / Stop Agent (never exits the app).
        self.stop_event = EmergencyStop(threading.Event())
        self.ui_queue: queue.Queue = queue.Queue()
        try:
            self.cursor = AICursorOverlay(
                stop=self.stop_event,
                on_emergency=lambda: self.ui_queue.put(("emergency", None)))
        except Exception:
            self.cursor = None  # overlay optional - agent still works headless
        self.tools = PCTools(confirmer=self.confirm_destructive,
                             cursor=self.cursor, stop_event=self.stop_event)
        self.brain = AIBrain(self.tools)
        self.agent = AutonomousAgent(self.tools, brain=self.brain)
        # Phase-6 voice input routing (lazy faster-whisper inside).
        self._voice_input = VoiceInput(self.voice,
                                       confirmer=self.confirm_destructive)
        self._last_user_text = ""
        self._ptt_active = False
        self._ptt_sequences: list = []
        # Phase-7 scheduler: unattended runs are pre-approved
        # non-destructive (collect/read/export) tasks only.
        self._scheduler = Scheduler(executor=self._scheduled_executor)
        self._sched_counter = 0
        # Phase-1 security: central confirmer + global kill switch wired to
        # the shared stop event (agent loops abort, cursor hides via queue).
        try:
            security_core.set_confirmer(self.confirm_destructive)

            def _on_kill_switch(reason):
                self.stop_event.trip(str(reason or "kill switch"))
                self.ui_queue.put(("emergency", None))

            security_core.core.kill_switch.register_callback(_on_kill_switch)
            security_core.core.kill_switch.start()
        except Exception:
            pass  # security overlay optional - never block startup
        self.listening = False
        self._agent_running = False  # True while a command/agent task runs
        # Ek time par sirf ek command process hoti hai - overlapping tool
        # calls / TTS se bachaav, aur Thinking status hamesha sahi rehta hai.
        self._command_lock = threading.Lock()
        self._listen_thread: threading.Thread | None = None
        self._speech_done = threading.Event()
        self._speech_done.set()
        # Worker threads -> GUI thread communication (tkinter is not
        # thread-safe, so everything goes through self.ui_queue above).

        self._build_ui()
        self._load_history_into_chat()
        self._log("system", GREETING)
        try:
            self._check_resume_banner()
            self._show_consent_dialog()
        except Exception:
            pass
        if not self.voice.stt_available or not self.voice.is_mic_available():
            self._log("system", "Microphone detect nahi hua - text mode active hai "
                                "(neeche type karke chat kar sakte hain).")
        self.root.after(120, self._process_ui_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # Emergency stop hotkeys (also polled globally by the overlay).
        self.root.bind_all("<Escape>", lambda _e: self._emergency_stop())
        self.root.bind_all("<Control-Shift-X>", lambda _e: self._emergency_stop())
        self.root.bind_all("<Control-Shift-x>", lambda _e: self._emergency_stop())
        self._bind_ptt(str(load_config().get("ptt_hotkey") or "Ctrl+Space"))

    # ---------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        root = self.root
        root.title("DesktopAgent - Jarvis-Lite")
        try:
            root.iconbitmap(_app_icon_path())
        except Exception:
            pass  # icon is cosmetic - never block startup on it
        root.configure(bg=BG)
        root.geometry("520x620")
        root.minsize(440, 560)

        header = tk.Frame(root, bg=PANEL)
        header.pack(fill="x")
        tk.Label(header, text="DesktopAgent  ·  Jarvis-Lite", bg=PANEL,
                 fg=TEXT_FG, font=("Segoe UI", 13, "bold"),
                 anchor="w").pack(side="left", padx=10, pady=8)
        tk.Button(header, text="⚙ Settings", bg=PANEL, fg=ACCENT,
                  activebackground=PANEL, relief="flat", padx=8, pady=4,
                  font=("Segoe UI", 9, "bold"),
                  command=self._open_settings).pack(side="right", padx=8)
        tk.Button(header, text="View Log", bg=PANEL, fg=MUTED,
                  activebackground=PANEL, relief="flat", padx=8, pady=4,
                  font=("Segoe UI", 9, "bold"),
                  command=self._open_action_log).pack(side="right", padx=2)
        tk.Button(header, text="⬇ Download", bg=PANEL, fg=ACCENT,
                  activebackground=PANEL, relief="flat", padx=8, pady=4,
                  font=("Segoe UI", 9, "bold"),
                  command=self._open_downloader).pack(side="right", padx=2)
        self._header_frame = header
        self.agent_banner = tk.Frame(root, bg="#3A1215")
        tk.Label(self.agent_banner, text="Agent is working...",
                 bg="#3A1215", fg="#FF6B6B", font=("Segoe UI", 10, "bold"),
                 anchor="w").pack(side="left", padx=10, pady=5)
        tk.Button(self.agent_banner, text="Stop", bg=PANEL, fg="#FF6B6B",
                  activebackground=PANEL, relief="flat", padx=12, pady=3,
                  font=("Segoe UI", 9, "bold"),
                  command=self._emergency_stop).pack(side="right", padx=8)
        # Crash-recovery resume banner (shown only if session_state exists)
        self.resume_banner = tk.Frame(root, bg="#232A1A")
        self.resume_label = tk.Label(
            self.resume_banner, text="Unfinished task mila hai.",
            bg="#232A1A", fg="#B8E986", font=("Segoe UI", 9, "bold"),
            anchor="w")
        self.resume_label.pack(side="left", padx=10, pady=5)
        tk.Button(self.resume_banner, text="Resume unfinished task",
                  bg=PANEL, fg="#B8E986", activebackground=PANEL,
                  relief="flat", padx=10, pady=3, font=("Segoe UI", 9, "bold"),
                  command=self._resume_task).pack(side="right", padx=4)
        tk.Button(self.resume_banner, text="Dismiss", bg=PANEL, fg=MUTED,
                  activebackground=PANEL, relief="flat", padx=8, pady=3,
                  font=("Segoe UI", 9),
                  command=self._dismiss_resume).pack(side="right", padx=4)
        self._resume_goal = ""

        status_frame = tk.Frame(root, bg=BG)
        status_frame.pack(fill="x", padx=10, pady=(8, 2))
        self.status_dot = tk.Label(status_frame, text="●", bg=BG,
                                   fg=STATUS_COLORS["Idle"],
                                   font=("Segoe UI", 12))
        self.status_dot.pack(side="left")
        self.status_label = tk.Label(status_frame, text="Idle", bg=BG,
                                     fg=TEXT_FG, font=("Segoe UI", 10, "bold"))
        self.status_label.pack(side="left", padx=4)

        self.topmost_var = tk.BooleanVar(value=True)
        tk.Checkbutton(status_frame, text="Always on top", variable=self.topmost_var,
                       bg=BG, fg=MUTED, selectcolor=PANEL, activebackground=BG,
                       activeforeground=MUTED, font=("Segoe UI", 9),
                       command=lambda: root.attributes(
                           "-topmost", self.topmost_var.get())).pack(side="right")
        root.attributes("-topmost", True)

        log_frame = tk.Frame(root, bg=BG)
        log_frame.pack(fill="both", expand=True, padx=10, pady=4)
        # Explicit small height: default Text height (~24 lines) pushed the
        # bottom Mic/Agent rows off-screen at the default window size.
        self.chat = tk.Text(log_frame, bg="#161A21", fg=TEXT_FG, insertbackground=TEXT_FG,
                            font=("Segoe UI", 10), wrap="word", state="disabled",
                            relief="flat", padx=8, pady=8, height=14)
        scroll = tk.Scrollbar(log_frame, command=self.chat.yview)
        self.chat.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.chat.pack(side="left", fill="both", expand=True)

        input_frame = tk.Frame(root, bg=BG)
        input_frame.pack(fill="x", padx=10, pady=(2, 4))
        self.entry = tk.Entry(input_frame, bg=ENTRY_BG, fg=TEXT_FG,
                              insertbackground=TEXT_FG, font=("Segoe UI", 11),
                              relief="flat")
        self.entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))
        self.entry.bind("<Return>", lambda _e: self._send_text())
        tk.Button(input_frame, text="Send", bg=ACCENT, fg="#06281F",
                  activebackground=ACCENT, relief="flat", padx=12,
                  font=("Segoe UI", 10, "bold"),
                  command=self._send_text).pack(side="right")

        control_frame = tk.Frame(root, bg=BG)
        control_frame.pack(fill="x", padx=10, pady=(0, 10))
        self.mic_button = tk.Button(control_frame, text="🎤 Speak: OFF", bg=PANEL,
                                    fg=TEXT_FG, activebackground=PANEL,
                                    relief="flat", padx=10, pady=4,
                                    font=("Segoe UI", 10, "bold"),
                                    command=self._toggle_mic)
        self.mic_button.pack(side="left")
        self.voice_var = tk.BooleanVar(value=True)
        tk.Checkbutton(control_frame, text="Auto-Speak Replies", variable=self.voice_var,
                       bg=BG, fg=MUTED, selectcolor=PANEL, activebackground=BG,
                       activeforeground=MUTED, font=("Segoe UI", 9)).pack(side="left", padx=8)
        tk.Button(control_frame, text="Clear", bg=PANEL, fg=MUTED,
                  activebackground=PANEL, relief="flat", padx=10, pady=4,
                  font=("Segoe UI", 9),
                  command=self._clear_chat).pack(side="right")
        tk.Button(control_frame, text="Undo Last File Action", bg=PANEL, fg=ACCENT,
                  activebackground=PANEL, relief="flat", padx=10, pady=4,
                  font=("Segoe UI", 9, "bold"),
                  command=self._undo_last_action).pack(side="right", padx=6)

        agent_frame = tk.Frame(root, bg=BG)
        agent_frame.pack(fill="x", padx=10, pady=(0, 10))
        self.autonomous_var = tk.BooleanVar(value=False)
        tk.Checkbutton(agent_frame, text="🤖 Autonomous PC Control",
                       variable=self.autonomous_var, bg=BG, fg=TEXT_FG,
                       selectcolor=PANEL, activebackground=BG,
                       activeforeground=TEXT_FG,
                       font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Button(agent_frame, text="⏹ Stop Agent (Esc)", bg=PANEL,
                  fg="#FF6B6B", activebackground=PANEL, relief="flat",
                  padx=8, pady=3, font=("Segoe UI", 9, "bold"),
                  command=self._emergency_stop).pack(side="left", padx=6)
        tk.Label(agent_frame, text="Voice:", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left", padx=(4, 0))
        saved_lang = load_config().get("voice_language", "auto")
        self.voice_lang_var = tk.StringVar(
            value=_LABEL_BY_CODE.get(str(saved_lang), "Auto / Hinglish"))
        lang_menu = tk.OptionMenu(agent_frame, self.voice_lang_var,
                                  *VOICE_LANGUAGE_LABELS)
        lang_menu.config(bg=PANEL, fg=TEXT_FG, relief="flat", width=12,
                         font=("Segoe UI", 9), highlightthickness=0)
        lang_menu["menu"].config(bg=PANEL, fg=TEXT_FG)
        lang_menu.pack(side="left", padx=2)

    def _set_status(self, status: str) -> None:
        self.status_label.config(text=status)
        self.status_dot.config(fg=STATUS_COLORS.get(status, STATUS_COLORS["Idle"]))

    def _set_agent_banner(self, on: bool) -> None:
        """'Agent is working' banner (GUI thread only)."""
        try:
            if on:
                if not self.agent_banner.winfo_ismapped():
                    self.agent_banner.pack(
                        fill="x", after=self._header_frame)
            else:
                self.agent_banner.pack_forget()
        except Exception:
            pass

    def _scheduled_executor(self, action, payload):
        """Scheduler executor: collect/read/export only (enforced again
        inside Scheduler.run_due before this is ever called)."""
        from explorer import DataCollector, WebExplorer
        payload = payload or {}
        explorer = WebExplorer()
        if action in ("collect", "export"):
            return DataCollector(explorer).collect(
                payload.get("urls") or [],
                fmt=payload.get("format", "csv"))
        if action in ("read", "fetch"):
            r = explorer.fetch(payload.get("url", ""))
            return {"title": r.get("title"), "url": r.get("source_url"),
                    "status": r.get("status")}
        if action == "search":
            r = explorer.fetch(payload.get("url", ""))
            return {"title": r.get("title"), "url": r.get("source_url"),
                    "status": r.get("status")}
        return {"status": "unsupported_scheduled_action"}

    def _scheduler_tick(self) -> None:
        try:
            res = self._scheduler.run_due()
        except Exception:
            return
        for entry in res.get("executed") or []:
            self.ui_queue.put(("log", ("system",
                f"Scheduled task {entry.get('name')} done: "
                f"{entry.get('result') or entry.get('error') or ''}")))
        for entry in res.get("held") or []:
            self.ui_queue.put(("log", ("system",
                f"Scheduled task {entry.get('name')} HELD: "
                f"{entry.get('reason')}")))

    def _open_downloader(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Download - pehle approval, phir download")
        win.configure(bg=BG)
        win.geometry("480x180")
        tk.Label(win, text=("URL dein. Pehle naam/size/URL/warnings wala "
                            "approval dialog aayega - bina Approve ke "
                            "kuch download nahi hoga."),
                 bg=BG, fg=TEXT_FG, font=("Segoe UI", 9),
                 wraplength=440, justify="left").pack(fill="x", padx=14, pady=10)
        url_var = tk.StringVar(value="")
        entry = tk.Entry(win, textvariable=url_var, bg=ENTRY_BG, fg=TEXT_FG,
                         insertbackground=TEXT_FG, font=("Segoe UI", 10),
                         relief="flat")
        entry.pack(fill="x", padx=14, ipady=4)
        entry.focus_set()

        def _go():
            url = url_var.get().strip()
            win.withdraw()
            if not url:
                win.destroy()
                return

            def _work():
                manager = DownloadManager(
                    confirmer=self.confirm_destructive)
                res = manager.download(url)
                self.ui_queue.put(("log", ("system",
                    f"Download {res.get('status')}: "
                    f"{res.get('path') or res.get('info', {}).get('url') or url} "
                    f"sha256={str(res.get('sha256') or '')[:16]}")))

            threading.Thread(target=_work, daemon=True).start()
            win.destroy()

        btn_frame = tk.Frame(win, bg=BG)
        btn_frame.pack(fill="x", padx=14, pady=12)
        tk.Button(btn_frame, text="⬇ Download", bg=ACCENT, fg="#06281F",
                  activebackground=ACCENT, relief="flat", padx=14, pady=5,
                  font=("Segoe UI", 10, "bold"),
                  command=_go).pack(side="left")
        tk.Button(btn_frame, text="Cancel", bg=PANEL, fg=MUTED,
                  activebackground=PANEL, relief="flat", padx=14, pady=5,
                  font=("Segoe UI", 10),
                  command=win.destroy).pack(side="left", padx=8)

    def _open_action_log(self) -> None:
        try:
            path = config_manager.action_log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
            subprocess.Popen(["notepad", str(path)])
        except Exception as exc:
            self._log("system", f"Action log khul nahi paya: {exc}")

    # ------------------------------------------------- Phase-2 privacy/recovery
    def _show_consent_dialog(self) -> None:
        """First-run cloud privacy consent (non-modal Toplevel)."""
        cfg = load_config()
        if cfg.get("cloud_consent_given") or cfg.get("local_only"):
            return
        win = tk.Toplevel(self.root)
        win.title("Cloud Privacy Consent")
        win.configure(bg=BG)
        win.geometry("460x210")
        tk.Label(win, text=("Online mode mein aapke screenshots aur prompts "
                            "NVIDIA NIM cloud AI ko bheje jate hain taaki "
                            "vision/reasoning kaam kare.\n\n"
                            "Banking/password windows auto-blackout hote hain "
                            "aur screenshots task ke baad delete ho jate hain. "
                            "Bina cloud ke chahiye to 'Local-Only' chunein "
                            "(sirf is PC ka Ollama chalega)."),
                 bg=BG, fg=TEXT_FG, font=("Segoe UI", 9), wraplength=420,
                 justify="left").pack(fill="x", padx=14, pady=12)

        def _allow_online():
            save_config({"cloud_consent_given": True})
            win.destroy()

        def _local_only():
            save_config({"cloud_consent_given": True, "local_only": True,
                         "ai_mode": "offline"})
            self.brain.apply_settings(ai_mode="offline")
            security_core.core.apply_config(load_config())
            win.destroy()
            self._log("system", "Local-Only Mode ON kar diya - koi cloud AI "
                                "call nahi jayegi.")

        btn_frame = tk.Frame(win, bg=BG)
        btn_frame.pack(fill="x", padx=14, pady=8)
        tk.Button(btn_frame, text="Online allow karo", bg=ACCENT, fg="#06281F",
                  activebackground=ACCENT, relief="flat", padx=12, pady=5,
                  font=("Segoe UI", 9, "bold"),
                  command=_allow_online).pack(side="left")
        tk.Button(btn_frame, text="Local-Only rakho", bg=PANEL, fg=ACCENT,
                  activebackground=PANEL, relief="flat", padx=12, pady=5,
                  font=("Segoe UI", 9, "bold"),
                  command=_local_only).pack(side="left", padx=8)

    def _check_resume_banner(self) -> None:
        state = config_manager.load_session_state()
        if not state:
            return
        self._resume_goal = str(state.get("goal") or "")
        step = str(state.get("last_step") or "")
        self.resume_label.config(
            text=f"Unfinished task: {self._resume_goal[:70]}"
                 + (f" ({step[:50]})" if step else ""))
        try:
            self.resume_banner.pack(fill="x", after=self._header_frame)
        except Exception:
            pass

    def _resume_task(self) -> None:
        goal = self._resume_goal
        self.resume_banner.pack_forget()
        if not goal:
            return
        try:
            self.autonomous_var.set(True)
        except Exception:
            pass
        self._log("user", goal)
        threading.Thread(target=self._process_command, args=(goal, False),
                         daemon=True).start()

    def _dismiss_resume(self) -> None:
        config_manager.clear_session_state()
        try:
            self.resume_banner.pack_forget()
        except Exception:
            pass

    def _undo_last_action(self) -> None:
        try:
            result = self.tools.undo_last_file_action()
        except Exception as exc:
            result = f"Undo fail hua: {exc}"
        self._log("assistant", result)

    def _delete_all_agent_data(self) -> None:
        if not messagebox.askyesno(
                "Delete All Agent Data",
                "Logs, chat/memory, screenshots, backups aur saved keys "
                "DELETE ho jayenge. Pakka chahte hain?"):
            return
        try:
            deleted = security_core.core.delete_all_agent_data()
            try:
                self.tools._undo_stack.clear()
                self.tools.cleanup_screenshots()
            except Exception:
                pass
            self.brain.apply_settings()
            self._log("system", f"Agent data delete ho gaya ({len(deleted)} "
                                "items). Keys bhi clear kar di gayi hain.")
        except Exception as exc:
            self._log("system", f"Delete All Agent Data fail: {exc}")

    def _log(self, who: str, text: str) -> None:
        prefix = {"user": "You: ", "assistant": "Jarvis: ",
                  "system": "• "}.get(who, "")
        if who == "user":
            self._last_user_text = text
        self.chat.config(state="normal")
        self.chat.insert("end", prefix + text.rstrip() + "\n\n")
        if who == "assistant":
            self._add_reply_actions(text)
        self.chat.config(state="disabled")
        self.chat.see("end")

    def _add_reply_actions(self, text: str) -> None:
        """Listen/Copy/Retry row embedded under every assistant reply."""
        goal_at_reply = getattr(self, "_last_user_text", "")
        frame = tk.Frame(self.chat, bg="#161A21")
        holder = {"speaking": False}
        btn_listen = tk.Button(
            frame, text="🔊 Listen", bg=PANEL, fg=TEXT_FG,
            activebackground=PANEL, relief="flat", padx=8, pady=2,
            font=("Segoe UI", 9),
            command=lambda: self._toggle_listen(holder, btn_listen, text))
        btn_copy = tk.Button(
            frame, text="📋 Copy", bg=PANEL, fg=TEXT_FG,
            activebackground=PANEL, relief="flat", padx=8, pady=2,
            font=("Segoe UI", 9),
            command=lambda: self._copy_reply(btn_copy, text))
        btn_retry = tk.Button(
            frame, text="🔄 Retry", bg=PANEL, fg=TEXT_FG,
            activebackground=PANEL, relief="flat", padx=8, pady=2,
            font=("Segoe UI", 9),
            command=lambda: self._retry_goal(goal_at_reply))
        btn_listen.pack(side="left", padx=(0, 4))
        btn_copy.pack(side="left", padx=(0, 4))
        btn_retry.pack(side="left")
        try:
            self.chat.window_create("end-1c", window=frame)
        except Exception:
            pass

    def _toggle_listen(self, holder: dict, btn, text: str) -> None:
        if holder.get("speaking"):
            try:
                self.voice.stop_speaking()
            except Exception:
                pass
            holder["speaking"] = False
            try:
                btn.config(text="🔊 Listen")
            except Exception:
                pass
            return
        holder["speaking"] = True
        try:
            btn.config(text="⏹ Stop")
        except Exception:
            pass

        def _done():
            self.ui_queue.put(("listen_done", (holder, btn)))

        ok = self.voice.speak(
            text, on_done=_done,
            language=self.voice_lang_var.get(),
            local_only=bool(load_config().get("local_only")))
        if not ok:
            holder["speaking"] = False
            try:
                btn.config(text="🔊 Listen")
            except Exception:
                pass

    def _copy_reply(self, btn, text: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(text))
            self.root.update()
            btn.config(text="✓ Copied")

            def _reset():
                try:
                    btn.config(text="📋 Copy")
                except Exception:
                    pass

            self.root.after(1500, _reset)
        except Exception:
            pass

    def _retry_goal(self, goal: str) -> None:
        goal = str(goal or getattr(self, "_last_user_text", "") or "").strip()
        if not goal:
            self._log("system", "Retry ke liye pehla sawal nahi mila.")
            return
        self._log("user", goal)
        threading.Thread(target=self._process_command, args=(goal, False),
                         daemon=True).start()

    # -------------------------------------------------- history / settings
    def _load_history_into_chat(self) -> None:
        try:
            history = load_history()
        except Exception:
            history = []
        for entry in history[-50:]:
            role = entry.get("role", "system")
            self._log(role if role in ("user", "assistant") else "system",
                      entry.get("text", ""))

    def _clear_chat(self) -> None:
        self.chat.config(state="normal")
        self.chat.delete("1.0", "end")
        self.chat.config(state="disabled")
        try:
            clear_saved_history()
        except Exception:
            pass
        self._log("system", "Chat history clear kar di (saved history bhi delete).")

    def _emergency_stop(self) -> None:
        """Esc / Stop Agent button: abort ONLY the active task.

        Sets the shared stop event, hides the AI pill, and (via the
        'emergency' queue event) logs "Agent stopped by user." in chat.
        The DesktopAgent window stays open and responsive - this path
        never exits the process and never destroys any window.
        """
        if getattr(self, "_agent_running", False):
            if self.cursor is not None:
                self.cursor.trip_emergency("Emergency stop (user hotkey/button)")
            else:
                self.stop_event.trip("Emergency stop (user hotkey/button)")
                self.ui_queue.put(("emergency", None))
        else:
            # Idle: just set the flag (next task resets it) + hide pill.
            self.stop_event.trip("Emergency stop (idle)")
            if self.cursor is not None:
                self.cursor.hide()

    def _open_settings(self) -> None:
        cfg = load_config()
        win = tk.Toplevel(self.root)
        win.title("DesktopAgent Settings")
        win.configure(bg=BG)
        win.geometry("480x760")
        win.transient(self.root)
        win.grab_set()

        def row(label_text, value, show=""):
            tk.Label(win, text=label_text, bg=BG, fg=TEXT_FG,
                     font=("Segoe UI", 10, "bold"), anchor="w").pack(
                         fill="x", padx=14, pady=(10, 2))
            var = tk.StringVar(value=value or "")
            entry = tk.Entry(win, textvariable=var, bg=ENTRY_BG, fg=TEXT_FG,
                             insertbackground=TEXT_FG, font=("Segoe UI", 10),
                             relief="flat", show=show)
            entry.pack(fill="x", padx=14, ipady=4)
            return var

        key_var = row("NVIDIA API Key",
                      security_core.core.get_secret("nvidia")
                      or cfg.get("nvidia_api_key", ""), show="*")
        eleven_var = row("ElevenLabs API Key",
                         security_core.core.get_secret("elevenlabs")
                         or cfg.get("elevenlabs_api_key", ""), show="*")
        eleven_voice_var = row("ElevenLabs Voice ID",
                               cfg.get("elevenlabs_voice_id")
                               or ELEVENLABS_VOICE_ID)
        fast_var = row("Fast (text) model", cfg.get("fast_model") or self.brain.model)
        vision_var = row("Vision model", cfg.get("vision_model") or self.brain.vision_model)
        ollama_var = row("Local model (Ollama)",
                         cfg.get("ollama_model") or self.brain.ollama_model)
        tk.Label(win, text="AI Mode (Online / Offline Hybrid)", bg=BG,
                 fg=TEXT_FG, font=("Segoe UI", 10, "bold"),
                 anchor="w").pack(fill="x", padx=14, pady=(10, 2))
        saved_mode = str(cfg.get("ai_mode") or getattr(self.brain, "ai_mode", "auto"))
        mode_var = tk.StringVar(
            value=AI_MODE_LABELS.get(saved_mode, AI_MODE_LABELS["auto"]))
        mode_menu = tk.OptionMenu(win, mode_var, *AI_MODE_LABELS.values())
        mode_menu.config(bg=ENTRY_BG, fg=TEXT_FG, relief="flat", width=40,
                         font=("Segoe UI", 10), highlightthickness=0,
                         anchor="w")
        mode_menu["menu"].config(bg=PANEL, fg=TEXT_FG)
        mode_menu.pack(fill="x", padx=14, ipady=3)
        tk.Label(win, text="Trust Level (destructive actions hamesha poochhenge)",
                 bg=BG, fg=TEXT_FG, font=("Segoe UI", 10, "bold"),
                 anchor="w").pack(fill="x", padx=14, pady=(10, 2))
        trust_var = tk.StringVar(value=security_core.TRUST_LABELS.get(
            str(cfg.get("trust_level") or security_core.core.trust_level),
            "Balanced"))
        trust_menu = tk.OptionMenu(win, trust_var,
                                   *security_core.TRUST_LABELS.values())
        trust_menu.config(bg=ENTRY_BG, fg=TEXT_FG, relief="flat", width=40,
                          font=("Segoe UI", 10), highlightthickness=0,
                          anchor="w")
        trust_menu["menu"].config(bg=PANEL, fg=TEXT_FG)
        trust_menu.pack(fill="x", padx=14, ipady=3)
        safe_var = tk.BooleanVar(
            value=bool(cfg.get("safe_mode", security_core.core.safe_mode)))
        tk.Checkbutton(win, text="Safe Mode (read-only: clicks/typing/commands block)",
                       variable=safe_var, bg=BG, fg=TEXT_FG, selectcolor=PANEL,
                       activebackground=BG, activeforeground=TEXT_FG,
                       font=("Segoe UI", 10),
                       anchor="w").pack(fill="x", padx=14, pady=(8, 0))
        hotkey_var = row("Kill Switch Hotkey",
                         cfg.get("kill_switch_hotkey") or "Ctrl+Alt+Esc")
        ptt_var = row("Push-to-Talk Hotkey (🎤 Speak)",
                      cfg.get("ptt_hotkey") or "Ctrl+Space")
        local_only_var = tk.BooleanVar(value=bool(cfg.get("local_only")))
        tk.Checkbutton(win, text="Local-Only Mode (Ollama only, zero cloud AI, no ElevenLabs/cloud TTS)",
                       variable=local_only_var, bg=BG, fg=TEXT_FG,
                       selectcolor=PANEL, activebackground=BG,
                       activeforeground=TEXT_FG, font=("Segoe UI", 10),
                       anchor="w").pack(fill="x", padx=14, pady=(8, 0))
        dry_run_var = tk.BooleanVar(value=bool(cfg.get("dry_run")))
        tk.Checkbutton(win, text="Dry-Run Mode (pehle numbered plan, approval ke baad hi execute)",
                       variable=dry_run_var, bg=BG, fg=TEXT_FG,
                       selectcolor=PANEL, activebackground=BG,
                       activeforeground=TEXT_FG, font=("Segoe UI", 10),
                       anchor="w").pack(fill="x", padx=14, pady=(2, 0))
        sensitive_var = row(
            "Sensitive windows (comma keywords)",
            ", ".join(cfg.get("sensitive_window_keywords")
                      or config_manager.PHASE1_DEFAULTS[
                          "sensitive_window_keywords"]))
        tk.Label(win, text=("API keys Windows DPAPI se encrypted (%APPDATA%\\DesktopAgent\\"
                            "config.json mein plain text nahi). Khaali NVIDIA = "
                            "NVIDIA_API_KEY env var fallback. "
                            "'Local Offline (Celeron-Safe)' sirf is PC ka Ollama "
                            "(127.0.0.1:11434, qwen2.5) use karta hai - cloud nahi."),
                 bg=BG, fg=MUTED, font=("Segoe UI", 8), wraplength=440,
                 justify="left").pack(fill="x", padx=14, pady=(10, 0))

        def _save():
            ai_mode = AI_MODE_BY_LABEL.get(mode_var.get(), "auto")
            if local_only_var.get():
                ai_mode = "offline"  # Local-Only overrides cloud modes
            trust_level = security_core.TRUST_BY_LABEL.get(
                trust_var.get(), "balanced")
            # Secrets: DPAPI only, never plain text in config.json.
            security_core.core.set_secret("nvidia", key_var.get().strip())
            security_core.core.set_secret(
                "elevenlabs", eleven_var.get().strip())
            save_config({
                "nvidia_api_key": "",
                "elevenlabs_api_key": "",
                "fast_model": fast_var.get().strip(),
                "vision_model": vision_var.get().strip(),
                "ollama_model": ollama_var.get().strip() or "qwen2.5:1.5b",
                "ai_mode": ai_mode,
                "trust_level": trust_level,
                "safe_mode": bool(safe_var.get()),
                "kill_switch_hotkey": hotkey_var.get().strip()
                or "Ctrl+Alt+Esc",
                "elevenlabs_voice_id": eleven_voice_var.get().strip()
                or ELEVENLABS_VOICE_ID,
                "ptt_hotkey": ptt_var.get().strip() or "Ctrl+Space",
                "local_only": bool(local_only_var.get()),
                "dry_run": bool(dry_run_var.get()),
                "sensitive_window_keywords": [
                    w.strip() for w in sensitive_var.get().split(",")
                    if w.strip()],
                "voice_language": resolve_language(self.voice_lang_var.get()),
            })
            security_core.core.apply_config(load_config())
            self._bind_ptt(ptt_var.get().strip() or "Ctrl+Space")
            self.brain.apply_settings(fast_var.get().strip(),
                                      vision_var.get().strip(),
                                      ai_mode=ai_mode,
                                      ollama_model=ollama_var.get().strip()
                                      or "qwen2.5:1.5b")
            self.agent.fast_model = self.brain.model
            self.agent.vision_model = self.brain.vision_model
            self.agent._client = None
            self.agent._catalog = None
            win.destroy()
            self._log("system", "Settings save ho gayi - agli commands nayi "
                                "key/models use karengi.")

        btn_frame = tk.Frame(win, bg=BG)
        btn_frame.pack(fill="x", padx=14, pady=14)
        tk.Button(btn_frame, text="Save", bg=ACCENT, fg="#06281F",
                  activebackground=ACCENT, relief="flat", padx=16, pady=5,
                  font=("Segoe UI", 10, "bold"), command=_save).pack(side="left")
        tk.Button(btn_frame, text="Cancel", bg=PANEL, fg=MUTED,
                  activebackground=PANEL, relief="flat", padx=16, pady=5,
                  font=("Segoe UI", 10), command=win.destroy).pack(side="left", padx=8)
        tk.Button(btn_frame, text="Delete All Agent Data", bg=PANEL,
                  fg="#FF6B6B", activebackground=PANEL, relief="flat",
                  padx=12, pady=5, font=("Segoe UI", 10, "bold"),
                  command=self._delete_all_agent_data).pack(side="right")

    # ---------------------------------------------------- worker-thread glue
    def _process_ui_queue(self) -> None:
        # Phase-7 scheduler tick (~every 48s of GUI time; worker thread).
        self._sched_counter = getattr(self, "_sched_counter", 0) + 1
        if self._sched_counter >= 400:
            self._sched_counter = 0
            threading.Thread(target=self._scheduler_tick,
                             daemon=True).start()
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "status":
                    self._set_status(payload)
                elif kind == "log":
                    who, text = payload
                    self._log(who, text)
                elif kind == "reply":
                    self._handle_reply(payload)
                elif kind == "agent_step":
                    self._log("system", payload)
                    self._set_status("Thinking")
                elif kind == "emergency":
                    self._set_agent_banner(False)
                    self._set_status("Idle")
                    self._log("system", "Agent stopped by user.")
                elif kind == "agent_banner":
                    self._set_agent_banner(bool(payload))
                elif kind == "speak_done":
                    self._speech_done.set()
                    self._set_status("Listening" if self.listening else "Idle")
                elif kind == "listen_done":
                    holder, btn = payload
                    holder["speaking"] = False
                    try:
                        btn.config(text="🔊 Listen")
                    except Exception:
                        pass
                elif kind == "confirm":
                    message, event, holder = payload
                    holder["result"] = messagebox.askyesno(
                        "Confirm - Jarvis-Lite",
                        message + "\n\n(kya aap pakka chahte hain?)")
                    event.set()
                elif kind == "agent_window":
                    # Hide/show our own window for autonomous runs, on the
                    # GUI thread (worker thread waits on the ack event).
                    hidden, event = payload
                    try:
                        if hidden:
                            self.root.withdraw()
                        else:
                            self.root.deiconify()
                            self.root.attributes(
                                "-topmost", bool(self.topmost_var.get()))
                            self.root.lift()
                            self.entry.focus_set()
                    except Exception:
                        pass
                    event.set()
        except queue.Empty:
            pass
        self.root.after(120, self._process_ui_queue)

    def confirm_destructive(self, message: str) -> bool:
        """Called from worker threads; dialog shown safely on GUI thread."""
        if threading.current_thread() is threading.main_thread():
            return messagebox.askyesno("Confirm - Jarvis-Lite", message)
        event = threading.Event()
        holder = {"result": False}
        self.ui_queue.put(("confirm", (message, event, holder)))
        event.wait(timeout=120)
        return bool(holder["result"])

    def _handle_reply(self, reply: str) -> None:
        self._log("assistant", reply)
        try:
            append_history("assistant", reply)
        except Exception:
            pass
        if self.cursor is not None:
            try:
                self.cursor.hide_after(1800)
            except Exception:
                pass
        if self.voice_var.get() and not str(reply).startswith("EMERGENCY_STOP"):
            self._set_status("Speaking")
            self._speech_done.clear()
            if not self.voice.speak(
                    reply,
                    on_done=lambda: self.ui_queue.put(("speak_done", None)),
                    language=self.voice_lang_var.get(),
                    local_only=bool(load_config().get("local_only"))):
                self._speech_done.set()
                self._set_status("Listening" if self.listening else "Idle")
        else:
            self._speech_done.set()
            self._set_status("Listening" if self.listening else "Idle")

    # ------------------------------------------------------------ interactions
    def _send_text(self) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        self.entry.delete(0, "end")
        self._log("user", text)
        try:
            append_history("user", text)
        except Exception:
            pass
        # Phase-5 resume: 'continue' wakes a user-paused agent at once.
        if text.strip().lower() in ("continue", "jaari rakho", "resume"):
            try:
                if self.cursor is not None and getattr(self.cursor, "watcher", None):
                    self.cursor.watcher.resume_now()
                    self._log("system", "Agent resumed (continue).")
                    return
            except Exception:
                pass
        threading.Thread(target=self._process_command, args=(text, False),
                         daemon=True).start()

    def _bind_ptt(self, spec: str) -> None:
        """(Re)bind the push-to-talk hotkey (configurable, Ctrl+Space
        default). Sequences are stored so a rebind can unbind first."""
        for seq in getattr(self, "_ptt_sequences", []):
            try:
                self.root.unbind_all(seq)
            except Exception:
                pass
        self._ptt_sequences = []
        parts = [p.strip() for p in str(spec or "Ctrl+Space").split("+")
                 if p.strip()]
        if not parts:
            parts = ["Ctrl", "Space"]
        key = parts[-1].lower()
        mods = []
        for m in parts[:-1]:
            mods.append({"ctrl": "Control", "control": "Control",
                         "shift": "Shift", "alt": "Alt"}.get(
                             m.lower(), m.capitalize()))
        for kind in ("KeyPress", "KeyRelease"):
            seq = "<" + "-".join(mods + [f"{kind}-{key}"]) + ">"
            handler = self._ptt_start if kind == "KeyPress" else self._ptt_stop
            self.root.bind_all(seq, lambda _e, h=handler: h())
            self._ptt_sequences.append(seq)

    def _ptt_start(self) -> None:
        if not self.listening:
            self._ptt_active = True
            self._toggle_mic()

    def _ptt_stop(self) -> None:
        if self._ptt_active and self.listening:
            self._ptt_active = False
            self._toggle_mic()

    def _toggle_mic(self) -> None:
        if self.listening:
            self.listening = False
            self.mic_button.config(text="🎤 Speak: OFF")
            self._set_status("Idle")
        else:
            self.listening = True
            self.mic_button.config(text="⏹ Speak: ON")
            self._listen_thread = threading.Thread(
                target=self._listen_loop, daemon=True)
            self._listen_thread.start()

    def _listen_loop(self) -> None:
        last_logged_error = ""
        while self.listening:
            self.ui_queue.put(("status", "Listening"))
            lang_label = self.voice_lang_var.get()
            if lang_label == "English":
                # Windows speech recognition: English only.
                text = self.voice.listen_once(
                    timeout=5, phrase_time_limit=8, language="en-IN")
            else:
                # Hindi/Hinglish/Urdu -> faster-whisper tiny (lazy).
                try:
                    text = self._voice_input.listen_once(
                        lang_label, confirmer=self.confirm_destructive)
                except Exception as exc:
                    text = None
                    self._voice_input.last_error = str(exc)
                if not text and getattr(self._voice_input, "last_error", ""):
                    self.voice.last_error = self._voice_input.last_error
            if not self.listening:
                break
            if not text:
                err = self.voice.last_error
                if err and err != last_logged_error:
                    self.ui_queue.put(("log", ("system",
                        f"Voice input: {err}. Text mode bhi chalega.")))
                    last_logged_error = err
                continue
            self.ui_queue.put(("log", ("user", text)))
            try:
                append_history("user", text)
            except Exception:
                pass
            # Sequential processing: thinking + speaking finish before the
            # mic listens again, so the assistant doesn't hear itself.
            self._process_command(text, from_voice=True)
        self.ui_queue.put(("status", "Idle"))

    def _set_agent_window_hidden(self, hidden: bool) -> None:
        """Hide/restore this window for an autonomous run (GUI-thread safe).

        The agent screenshots the whole desktop; our own always-on-top
        window would cover the centre of the screen (desktop icons
        included) in every observation. The worker thread asks via the
        UI queue and waits for the GUI thread to ack, so screenshots
        taken afterwards really are window-free. Chat keeps logging
        into the hidden window and is visible again on restore.
        """
        done = threading.Event()
        self.ui_queue.put(("agent_window", (hidden, done)))
        done.wait(timeout=5)

    def _process_command(self, text: str, from_voice: bool) -> None:
        with self._command_lock:
            self._agent_running = True
            self.stop_event.reset()  # fresh task clears any idle Esc trip
            self._current_goal = text
            config_manager.save_session_state(
                {"goal": text, "last_step": "started", "done": False})
            self.ui_queue.put(("status", "Thinking"))
            if from_voice:
                self._speech_done.clear()
            done = threading.Event()

            def _slow_notice():
                if not done.is_set():
                    self.ui_queue.put(("status", "Thinking (slow)"))
                    self.ui_queue.put(("log", ("system",
                        "AI/network slow hai - timeout hote hi offline jawab "
                        "aayega. Window hang nahi hui hai.")))

            watchdog = threading.Timer(SLOW_THINKING_SECONDS, _slow_notice)
            watchdog.daemon = True
            watchdog.start()
            try:
                # Dry-Run applies to EVERY command (autonomous or chat):
                # show the numbered plan first, execute only after approval.
                dry_reply = None
                if load_config().get("dry_run"):
                    plan_lines = self.agent.plan(text)
                    plan_text = "\n".join(
                        f"{i + 1}. {line}"
                        for i, line in enumerate(plan_lines))
                    if not self.confirm_destructive(
                            "Dry-Run plan - kuch execute nahi hua hai:\n"
                            f"{plan_text}\n\nApprove karke execute karu?"):
                        dry_reply = ("Dry-Run: plan taiyaar hai, execute "
                                     f"nahi hua.\n{plan_text}")
                if dry_reply is not None:
                    reply = dry_reply
                elif getattr(self, "autonomous_var", None) is not None \
                        and self.autonomous_var.get():
                    self.stop_event.reset()
                    if self.cursor is not None:
                        self.cursor.arm()
                        self.cursor.show_badge("Working (Esc=stop)...")

                    def _on_agent_step(msg):
                        self.ui_queue.put(("agent_step", msg))
                        config_manager.save_session_state(
                            {"goal": text, "last_step": str(msg),
                             "done": False})
                        if self.cursor is not None:
                            self.cursor.show_badge(msg)

                    self.ui_queue.put(("agent_banner", True))
                    # Our window must not occlude the desktop it observes.
                    self._set_agent_window_hidden(True)
                    try:
                        reply = self.agent.run(
                            text, stop_event=self.stop_event,
                            on_step=_on_agent_step)
                    finally:
                        if self.cursor is not None:
                            self.cursor.disarm()
                        self._set_agent_window_hidden(False)
                        self.ui_queue.put(("agent_banner", False))
                else:
                    reply = self.brain.chat(text)
            except Exception as exc:  # brain already guards; belt-and-braces
                reply = f"Sorry, kuch error ho gaya: {exc}"
            finally:
                done.set()
                watchdog.cancel()
                self._agent_running = False
                try:
                    self.tools.cleanup_screenshots()
                except Exception:
                    pass
                if not str(reply).startswith("EMERGENCY_STOP"):
                    config_manager.clear_session_state()
            self.ui_queue.put(("reply", reply))
            if from_voice:
                self._speech_done.wait(timeout=45)

    def _on_close(self) -> None:
        self.listening = False
        try:
            self.tools.cleanup_screenshots()
        except Exception:
            pass
        try:
            security_core.core.kill_switch.stop()
        except Exception:
            pass
        self.stop_event.trip("App closing")
        if self.cursor is not None:
            try:
                self.cursor.shutdown()
            except Exception:
                pass
        self.voice.shutdown()
        self.root.destroy()


def cli_confirmer(message: str) -> bool:
    answer = input(f"\n[CONFIRM] {message} [y/N]: ").strip().lower()
    return answer in ("y", "yes", "haan", "ha", "हाँ")


def run_cli() -> None:
    voice = VoiceEngine()
    brain = AIBrain(PCTools(confirmer=cli_confirmer))
    print("Jarvis-Lite CLI ready. Type commands (quit = exit).")
    print(f"AI mode: {brain.ai_mode} | Online model: {brain.model} | "
          f"Local (Ollama): {brain.ollama_model} @ {brain.ollama_base_url}")
    print("Try: 'Chrome kholo', 'Battery batao', 'Note banao: hello'")
    while True:
        try:
            text = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if text.lower() in ("quit", "exit", "band karo jarvis"):
            break
        if not text:
            continue
        reply = brain.chat(text)
        print(f"Jarvis: {reply}")
        voice.speak_sync(
            reply, local_only=bool(load_config().get("local_only")))
    voice.shutdown()


def main() -> None:
    # Phase-1 startup (folders, validated config, logs, DPI awareness)
    # must run before any Tk window is created.
    try:
        config_manager.ensure_started()
    except Exception:
        pass
    if "--cli" in sys.argv:
        run_cli()
        return
    root = tk.Tk()
    JarvisApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

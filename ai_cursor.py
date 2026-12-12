"""ai_cursor.py - Tiny floating "AI pill" status badge for the agent.

Hardware note (Intel UHD Graphics 600 / Celeron N4000): NO fullscreen
window is ever created here. This module shows ONE small borderless
180x36 pill (dark #0f172a, #38bdf8 border) with crisp status text such
as "AI: Clicking..." / "AI: Typing...". The pill stays hidden while idle,
tracks beside the real cursor (target_x + 20, target_y + 20) during
actions at a throttled 30fps, and hides immediately when finished or
when the emergency stop trips.

Emergency stop: while the agent is armed (`arm()`), pressing Esc or
Ctrl+Shift+X trips the shared stop event (a threading.Event). It NEVER
closes any window - it only sets the event, hides the pill, and notifies
the main app so it can log "Agent stopped by user." and keep running.
"""
from __future__ import annotations

import ctypes
import queue
import threading
import time
import tkinter as tk

PILL_W = 180
PILL_H = 36
PILL_BG = "#0f172a"
PILL_BORDER = "#38bdf8"
PILL_FG = "#ffffff"
STOPPED_MESSAGE = "EMERGENCY_STOP: user ne agent ko roka (hotkey)"

VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_X = 0x58


class EmergencyStop:
    """Thread-safe stop flag wrapping a threading.Event.

    Pass your own threading.Event() to share the exact same event object
    with the GUI/agent: EmergencyStop(threading.Event()).
    """

    def __init__(self, event: threading.Event | None = None):
        self._event = event if event is not None else threading.Event()
        self.reason = ""

    @property
    def event(self) -> threading.Event:
        return self._event

    def reset(self):
        self.reason = ""
        self._event.clear()

    def trip(self, reason: str = "Emergency stop"):
        self.reason = reason
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    @property
    def is_stopped(self) -> bool:
        return self._event.is_set()

    def check(self) -> bool:
        return self._event.is_set()


def _key_down(vk: int) -> bool:
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
    except Exception:
        return False


def _real_cursor_pos():
    try:
        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        pt = POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


def _real_any_key_down() -> bool:
    try:
        user32 = ctypes.windll.user32
        vks = [0x10, 0x11, 0x12, 0x5B, 0x20] \
            + list(range(0x30, 0x3A)) + list(range(0x41, 0x5B))
        return any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks)
    except Exception:
        return False


def _desktop_locked() -> bool:
    """True when the secure desktop (lock screen) owns input."""
    try:
        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        handle = user32.OpenInputDesktop(0, False, 0x0001)
        if not handle:
            return True
        try:
            user32.CloseDesktop(handle)
        except Exception:
            pass
        return False
    except Exception:
        return False


def dpi_scale() -> float:
    """Display DPI scale factor (1.0 = 100%). Coordinates elsewhere in
    the app are physical pixels (process is DPI-aware from Phase 1),
    so this is for reporting/validation on 125%/150% displays."""
    try:
        dpi = int(ctypes.windll.shcore.GetDpiForSystem())
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    try:
        dpi = int(ctypes.windll.user32.GetDeviceCaps(0, 88))  # LOGPIXELSX
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0


def all_monitor_rects() -> list[dict]:
    """All monitors via EnumDisplayMonitors (multi-monitor aware)."""
    rects: list[dict] = []
    try:
        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", ctypes.c_ulong),
                        ("szDevice", ctypes.c_wchar * 32)]

        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.c_size_t)

        def _cb(hmon, _hdc, _rect, _lp):
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(info)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                rects.append({
                    "left": int(r.left), "top": int(r.top),
                    "width": int(r.right - r.left),
                    "height": int(r.bottom - r.top),
                    "primary": bool(info.dwFlags & 0x00000001)})
            return True

        user32.EnumDisplayMonitors(0, 0, CB(_cb), 0)
    except Exception:
        pass
    if not rects:
        try:
            user32 = ctypes.windll.user32
            rects.append({
                "left": 0, "top": 0,
                "width": int(user32.GetSystemMetrics(0) or 1366),
                "height": int(user32.GetSystemMetrics(1) or 768),
                "primary": True})
        except Exception:
            rects.append({"left": 0, "top": 0, "width": 1366,
                          "height": 768, "primary": True})
    return rects


class UserActivityWatcher:
    """Pause the agent while the USER is using the machine.

    Pauses on: mouse movement away from the agent's expected position,
    any key press (outside a short agent-typing suppression window),
    and the lock/secure desktop. Resumes after ~2s with no activity,
    or immediately on resume_now() (the 'continue' command).
    Readers/clock are injectable for tests; defaults use Win32 directly.
    """

    def __init__(self, pos_reader=None, key_reader=None, clock=None,
                 locked_reader=None, idle_resume: float = 2.0,
                 move_threshold: int = 3):
        self.pos_reader = pos_reader or _real_cursor_pos
        self.key_reader = key_reader or _real_any_key_down
        self.clock = clock or time.monotonic
        self.locked_reader = locked_reader or _desktop_locked
        self.idle_resume = float(idle_resume)
        self.move_threshold = int(move_threshold)
        self._expected = None
        self._last_pos = None
        self._paused = False
        self._last_activity = self.clock()
        self._suppress_until = 0.0
        self._lock = threading.Lock()

    def notify_agent_pos(self, x, y) -> None:
        with self._lock:
            self._expected = (int(x), int(y))
            self._last_pos = self._expected

    def suppress_keys(self, seconds: float = 0.35) -> None:
        with self._lock:
            self._suppress_until = self.clock() + float(seconds)

    def resume_now(self) -> None:
        with self._lock:
            self._paused = False
            self._last_activity = self.clock()
            self._suppress_until = self.clock() + 1.0

    @property
    def is_paused(self) -> bool:
        return self._paused

    def poll(self) -> bool:
        with self._lock:
            now = self.clock()
            try:
                locked = bool(self.locked_reader())
            except Exception:
                locked = False
            if locked:
                self._paused = True
                self._last_activity = now
                return True
            activity = False
            try:
                pos = self.pos_reader()
            except Exception:
                pos = None
            if pos is not None:
                pos = (int(pos[0]), int(pos[1]))
                if self._last_pos is None:
                    self._last_pos = pos
                else:
                    dx = abs(pos[0] - self._last_pos[0])
                    dy = abs(pos[1] - self._last_pos[1])
                    moved = max(dx, dy) > self.move_threshold
                    if not self._paused and self._expected is not None \
                            and pos == self._expected:
                        self._last_pos = pos
                        moved = False
                    if moved:
                        activity = True
                        self._last_pos = pos
            if now >= self._suppress_until:
                try:
                    if self.key_reader():
                        activity = True
                except Exception:
                    pass
            if activity:
                self._paused = True
                self._last_activity = now
            elif self._paused and \
                    (now - self._last_activity) >= self.idle_resume:
                self._paused = False
            return self._paused


class AICursorOverlay:
    """Floating AI pill badge (own Tk thread, queue-driven, thread-safe)."""

    def __init__(self, stop: EmergencyStop | None = None, on_emergency=None):
        self.stop = stop or EmergencyStop()
        self.on_emergency = on_emergency
        self._cmds: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._agent_active = False
        self._visible = False  # caller-thread mirror of pill visibility
        self._prev_keys = (False, False)
        self.screen_width = 1920
        self.screen_height = 1080
        self._thread = threading.Thread(target=self._run, name="ai-pill",
                                        daemon=True)
        self.watcher = UserActivityWatcher()
        self.click_through_applied = False
        self._was_paused = False
        self._thread.start()
        self._ready.wait(timeout=6)

    # ------------------------------------------------------- user priority
    def notify_expected_pos(self, x, y) -> None:
        try:
            self.watcher.notify_agent_pos(x, y)
        except Exception:
            pass

    def suppress_agent_keys(self, seconds: float = 0.35) -> None:
        try:
            self.watcher.suppress_keys(seconds)
        except Exception:
            pass

    def is_paused(self) -> bool:
        try:
            return bool(self.watcher.poll())
        except Exception:
            return False

    # ------------------------------------------------------- public API
    @property
    def is_alive(self) -> bool:
        return self._thread.is_alive()

    @property
    def is_visible(self) -> bool:
        return self._visible

    def move_to(self, x, y, badge: str | None = None, duration_ms: int = 280):
        """Slide the pill beside (x, y); optional badge text update."""
        if badge is not None:
            self._cmds.put(("badge", str(badge)))
        self._cmds.put(("move", int(x), int(y), int(duration_ms)))
        self._visible = True

    def click_at(self, x, y, badge: str | None = None):
        self.move_to(x, y, badge=badge, duration_ms=240)
        self._cmds.put(("pulse",))

    def show_badge(self, text: str):
        self._cmds.put(("badge", str(text or "")))
        self._visible = True

    def pulse(self):
        self._cmds.put(("pulse",))
        self._visible = True

    def show(self):
        self._cmds.put(("show",))
        self._visible = True

    def hide(self):
        self._cmds.put(("hide",))
        self._visible = False

    def hide_after(self, ms: int = 1200):
        self._cmds.put(("hide_after", int(ms)))
        self._visible = False

    def arm(self):
        """Agent loop starting: reset stop flag + enable hotkey polling."""
        self.stop.reset()
        self._agent_active = True

    def disarm(self):
        self._agent_active = False

    def trip_emergency(self, reason: str = "Emergency stop (button)"):
        """Set the stop event + hide the pill. NEVER exits/closes the app."""
        self.stop.trip(reason)
        self._agent_active = False
        self._was_paused = False
        self._visible = False
        self._cmds.put(("hide",))
        if self.on_emergency:
            try:
                self.on_emergency()
            except Exception:
                pass

    def shutdown(self):
        """App-closing path only (not used by Esc / Stop Agent)."""
        self._cmds.put(("quit",))
        self._thread.join(timeout=2)

    # ------------------------------------------------------- Tk thread
    def _run(self):
        root = tk.Tk()
        root.withdraw()
        self.screen_width = root.winfo_screenwidth()
        self.screen_height = root.winfo_screenheight()
        root.overrideredirect(True)
        root.configure(bg=PILL_BG)
        root.geometry(f"{PILL_W}x{PILL_H}+0+0")
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        frame = tk.Frame(root, bg=PILL_BG, bd=0,
                         highlightbackground=PILL_BORDER, highlightthickness=1)
        frame.pack(fill="both", expand=True)
        label = tk.Label(frame, bg=PILL_BG, fg=PILL_FG, text="AI",
                         font=("Segoe UI", 10, "bold"), anchor="w", padx=8)
        label.pack(fill="both", expand=True)

        cx = max(0, self.screen_width // 2 - PILL_W // 2)
        cy = max(0, self.screen_height // 2 - PILL_H // 2)
        st = {"x": cx, "y": cy, "tx": cx, "ty": cy, "sx": cx, "sy": cy,
              "t0": 0.0, "dur": 0.28, "anim": False, "shown": False,
              "text": "", "pulse_until": 0.0}

        def clamp(v, limit):
            return max(0, min(limit - 1, int(v)))

        def set_text(text):
            shown_text = ("AI: " + str(text or "")).strip()
            if shown_text == "AI:":
                shown_text = "AI"
            shown_text = shown_text[:28]
            if shown_text != st["text"]:
                st["text"] = shown_text
                try:
                    label.config(text=shown_text)
                except Exception:
                    pass

        def apply_click_through():
            # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW: the
            # pill never eats the user's clicks and stays out of Alt+Tab.
            try:
                hwnd = int(root.winfo_id())
                user32 = ctypes.windll.user32
                style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
                user32.SetWindowLongW(
                    hwnd, -20, style | 0x00080000 | 0x00000020 | 0x00000080)
                self.click_through_applied = True
            except Exception:
                pass

        def show_at_current():
            if not st["shown"]:
                root.deiconify()
                try:
                    root.attributes("-topmost", True)
                    root.lift()
                except Exception:
                    pass
                apply_click_through()
                st["shown"] = True
            try:
                root.geometry(f"{PILL_W}x{PILL_H}+{int(st['x'])}+{int(st['y'])}")
            except Exception:
                pass

        def hide_now():
            st["shown"] = False
            st["anim"] = False
            try:
                root.withdraw()
            except Exception:
                pass

        def poll_hotkeys():
            try:
                esc = _key_down(VK_ESCAPE)
                combo = (_key_down(VK_CONTROL) and _key_down(VK_SHIFT)
                         and _key_down(VK_X))
                if self._agent_active and (esc or combo) \
                        and not (self._prev_keys[0] or self._prev_keys[1]):
                    self.trip_emergency(
                        "Emergency stop: Esc" if esc else
                        "Emergency stop: Ctrl+Shift+X")
                self._prev_keys = (esc, combo)
            except Exception:
                pass
            # User priority: pause badge while the user is active,
            # resume notice once the watcher clears (~2s idle).
            try:
                if self._agent_active:
                    paused_now = self.watcher.poll()
                    if paused_now and not self._was_paused:
                        set_text("Paused (user active)")
                        show_at_current()
                    elif not paused_now and self._was_paused:
                        set_text("Working...")
                        show_at_current()
                    self._was_paused = paused_now
            except Exception:
                pass
            try:
                root.after(100, poll_hotkeys)  # 10Hz is plenty, near-zero CPU
            except Exception:
                pass

        def tick():
            drained = False
            try:
                while True:
                    cmd = self._cmds.get_nowait()
                    drained = True
                    kind = cmd[0]
                    if kind == "quit":  # app closing only
                        root.destroy()
                        return
                    if kind == "hide":
                        hide_now()
                    elif kind == "hide_after":
                        root.after(cmd[1], hide_now)
                    elif kind == "show":
                        show_at_current()
                    elif kind == "badge":
                        set_text(cmd[1].replace("AI:", "").strip())
                        show_at_current()
                    elif kind == "pulse":
                        st["pulse_until"] = time.monotonic() + 0.18
                        try:
                            label.config(fg=PILL_BORDER)
                        except Exception:
                            pass
                        show_at_current()
                    elif kind == "move":
                        _, mx, my, dur_ms = cmd
                        tx = clamp(mx + 20, self.screen_width - PILL_W + 1) \
                            if self.screen_width > PILL_W else clamp(mx + 20, self.screen_width)
                        ty = clamp(my + 20, self.screen_height - PILL_H + 1) \
                            if self.screen_height > PILL_H else clamp(my + 20, self.screen_height)
                        st.update(sx=st["x"], sy=st["y"], tx=tx, ty=ty,
                                  t0=time.monotonic(),
                                  dur=max(0.05, dur_ms / 1000.0), anim=True)
                        show_at_current()
            except queue.Empty:
                pass

            if st["anim"] and st["shown"]:
                age = (time.monotonic() - st["t0"]) / st["dur"]
                if age >= 1:
                    st["x"], st["y"] = st["tx"], st["ty"]
                    st["anim"] = False
                else:
                    e = 1 - (1 - age) ** 3  # ease-out cubic
                    st["x"] = st["sx"] + (st["tx"] - st["sx"]) * e
                    st["y"] = st["sy"] + (st["ty"] - st["sy"]) * e
                try:
                    root.geometry(
                        f"{PILL_W}x{PILL_H}+{int(st['x'])}+{int(st['y'])}")
                except Exception:
                    pass
            if st["pulse_until"] and time.monotonic() > st["pulse_until"]:
                st["pulse_until"] = 0.0
                try:
                    label.config(fg=PILL_FG)
                except Exception:
                    pass
            # 30fps while visible/animating; relaxed 100ms when idle/hidden.
            delay = 33 if (st["shown"] or drained) else 100
            try:
                root.after(delay, tick)
            except Exception:
                pass

        self._ready.set()
        root.after(40, tick)
        root.after(120, poll_hotkeys)
        try:
            root.mainloop()
        except Exception:
            pass

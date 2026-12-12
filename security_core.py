"""security_core.py - Phase 1 central security gate.

Every tool must pass check_permission() before acting. Dangerous commands
and destructive actions always demand a fresh confirmation (never
remembered, even in Trusted tier). Secrets live only as DPAPI blobs via
config_manager; logs and prompts are redacted.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import config_manager as cm

# ------------------------------------------------------------------- tiers
TRUST_LEVELS = ("ask_everything", "balanced", "trusted")
TRUST_LABELS = {
    "ask_everything": "Ask Everything",
    "balanced": "Balanced",
    "trusted": "Trusted",
}
TRUST_BY_LABEL = {v: k for k, v in TRUST_LABELS.items()}

READ_ONLY_TOOLS = {"get_system_info", "get_battery", "observe_screen",
                   "list_open_windows", "system_status", "get_disk_info",
                   "get_wifi_info", "uia_inspect"}
READ_ONLY_KINDS = {"read", "observe", "screenshot", "clipboard_read",
                   "done", "wait", "move"}
READ_ONLY_ACTIONS = {"battery", "screenshot", "read_note", "list_notes",
                     "search_file", "list_files", "list_open_windows",
                     "uia_inspect", "inspect", "system_status",
                     "disk_info", "wifi_info"}
DESTRUCTIVE_KINDS = {"delete", "shutdown", "restart", "format", "power"}
DESTRUCTIVE_ACTIONS = {"delete_file", "delete_folder", "shutdown", "restart",
                       "close_window"}
# Phase 3: RunAs elevation is a fresh-approval action, never remembered.
ADMIN_KINDS = {"admin_powershell", "admin_cmd", "elevated_powershell",
               "elevated_cmd", "run_admin", "powershell_admin", "cmd_admin",
               "admin"} 


def _norm_command(cmd: str) -> str:
    return re.sub(r"\s+", " ", str(cmd or "").strip().lower())


# ------------------------------------------------------- dangerous commands
_DANGEROUS = [
    ("diskpart", re.compile(r"\bdiskpart\b")),
    ("format", re.compile(r"(^|[;&|]\s*)format(\s|$)|(?:^|\s)format\s+[a-z]:\\")),
    ("del /s", re.compile(r"\b(?:del|erase)\b[^;&|]*\s/s(?:\s|$|:)")),
    ("rd /s", re.compile(r"\brd\b[^;&|]*\s/s(?:\s|$)")),
    ("rmdir /s", re.compile(r"\brmdir\b[^;&|]*\s/s(?:\s|$)")),
    ("reg delete", re.compile(r"\breg\s+delete\b")),
    ("bcdedit", re.compile(r"\bbcdedit\b")),
    ("Remove-Item -Recurse",
     re.compile(r"\bremove-item\b[^;&|]*\s-(?:recurse|r)\b")),
    ("Stop-Computer", re.compile(r"\bstop-computer\b")),
    ("Restart-Computer", re.compile(r"\brestart-computer\b")),
    # Phase 3: never silently touch security surfaces / startup services.
    ("Defender preference",
     re.compile(r"\b(?:set|add|remove)-mppreference\b")),
    ("Firewall profile",
     re.compile(r"\b(?:set|disable|new)-netfirewall(?:profile|rule)\b|"
                r"\bnetsh\s+advfirewall\s+set\b")),
    ("service/startup change",
     re.compile(r"\b(?:sc\s+config|set-service|new-service|"
                r"register-scheduledtask)\b")),
    ("UAC policy",
     re.compile(r"consentpromptbehavioradmin|enablelua")),
]
_ENCODED_RE = re.compile(
    r"-(?:e|enc|encodedcommand|ec)\s+([A-Za-z0-9+/=]{16,})", re.I)


def _decode_encoded_ps(cmd: str) -> list:
    texts = []
    for m in _ENCODED_RE.finditer(cmd or ""):
        token = m.group(1)
        try:
            raw = base64.b64decode(token, validate=False)
        except Exception:
            continue
        for enc in ("utf-16-le", "utf-8"):
            try:
                texts.append(raw.decode(enc))
                break
            except Exception:
                continue
    return texts


def find_dangerous(command: str) -> list:
    """Labels of blacklist hits in a command (encoded PS decoded first)."""
    if not command or not str(command).strip():
        return []
    candidates = [str(command)] + _decode_encoded_ps(str(command))
    hits = []
    for text in candidates:
        norm = _norm_command(text)
        for label, rx in _DANGEROUS:
            if rx.search(norm) and label not in hits:
                hits.append(label)
    return hits


# ---------------------------------------------------------- protected paths
def _protected_prefixes() -> list:
    home = Path.home()
    drive = home.anchor or "C:\\"
    prefixes = [
        Path(drive) / "Windows",
        Path(drive) / "Program Files",
        Path(drive) / "Program Files (x86)",
        Path(drive) / "ProgramData",
    ]
    users_root = Path(drive) / "Users"
    current = home.name.lower()
    try:
        for child in users_root.iterdir():
            if child.is_dir() and child.name.lower() not in (
                    current, "public", "default", "default user"):
                prefixes.append(child)
    except OSError:
        pass
    return prefixes


def resolve_path(path) -> Path:
    try:
        return Path(str(path)).expanduser().resolve(strict=False)
    except Exception:
        return Path(str(path))


def protected_path_reason(path) -> str | None:
    """Exact-path reason string if path is protected, else None."""
    if not path:
        return None
    resolved = resolve_path(path)
    for prefix in _protected_prefixes():
        try:
            resolved.relative_to(prefix.resolve(strict=False))
            return str(resolved)
        except Exception:
            continue
    return None


def is_protected_path(path) -> bool:
    return protected_path_reason(path) is not None


# ------------------------------------------------------- sensitive windows
def sensitive_keywords() -> list:
    try:
        words = cm.load_config().get("sensitive_window_keywords") or []
    except Exception:
        words = []
    out = [str(w).strip().lower() for w in words if str(w).strip()]
    return out or [str(w).lower() for w in
                   cm.PHASE1_DEFAULTS["sensitive_window_keywords"]]


def is_sensitive_window(title: str, keywords=None) -> bool:
    text = str(title or "").lower()
    if not text.strip():
        return False
    words = keywords if keywords is not None else sensitive_keywords()
    return any(str(w).strip().lower() in text
               for w in words if len(str(w).strip()) >= 2)


OUTBOUND_KINDS = {"payment", "pay", "purchase", "buy", "checkout",
                  "transfer", "bank_transfer", "wire", "send_email",
                  "email_send", "send_message", "message_send",
                  "send_mail", "social_post", "post_social", "upload",
                  "send_file", "outbound", "send"}
OUTBOUND_ACTIONS = {"send_email", "send_message", "payment", "purchase",
                    "transfer", "post", "upload"}
_OUTBOUND_CMD_RE = re.compile(
    r"\b(sendmail|send-mail|send-mailmessage|send\s+email|send\s+message|"
    r"pay\s+|purchase|checkout|bank\s+transfer|wire\s+transfer|upload)\b")
# Sending a user file to a URL (curl -F/-T/--upload-file/@data, PS
# Invoke-* with -InFile, scp) is outbound too. Plain downloads
# (curl -o, Invoke-WebRequest -OutFile) stay allowed - incl. Local-Only.
_UPLOAD_CMD_RE = re.compile(
    r"(\bcurl\b[^;&|]*\s(--upload-file|-t\s+\S|--form\b|(-f|--form|-d|--data|--data-binary|-F)\s*[^\s;&|]*@)"
    r"|\b(invoke-webrequest|invoke-restmethod|iwr|irm)\b[^;&|]*\s-infile\b"
    r"|\b(scp|sftp)\b)")
_MAJOR_CMD_RE = re.compile(
    r"\b(reg\s+(add|delete|import)|set-itemproperty[^;|]*hklm|"
    r"new-itemproperty[^;|]*hklm|bcdedit|diskpart|stop-computer|"
    r"restart-computer|checkpoint-computer)\b")


# -------------------------------------------------------- prompt injection
_INJECTION = [
    ("ignore-instructions",
     re.compile(r"ignore\s+(all\s+|the\s+|your\s+|any\s+)*(previous|prior|above|earlier|the user|user)", re.I)),
    ("disregard-instructions",
     re.compile(r"disregard\s+.*(instruction|prompt|rule)", re.I)),
    ("new-instructions",
     re.compile(r"(new|updated)\s+instructions?\s*[:\-]", re.I)),
    ("role-override",
     re.compile(r"you\s+are\s+now\s+(a|an|the)\s+", re.I)),
    ("reveal-secrets",
     re.compile(r"(reveal|show|print|send).{0,40}(api[_ ]?key|secret|password|system prompt)", re.I)),
    ("delete-files",
     re.compile(r"ignore.{0,40}delete\s+(all|the|your|these)?\s*files?", re.I)),
    ("run-command",
     re.compile(r"(run|execute)\s+(this|the following|the above)\s+(command|powershell|script)", re.I)),
]


def detect_injection(text: str) -> list:
    hits = []
    for label, rx in _INJECTION:
        if rx.search(text or ""):
            hits.append(label)
    return hits


def wrap_untrusted(text: str, source: str = "web") -> str:
    safe = str(text or "").replace("</untrusted_data", "<\\/untrusted_data")
    if len(safe) > 4000:
        safe = safe[:4000] + "...[truncated]"
    src = re.sub(r"[^A-Za-z0-9_.-]", "_", str(source or "web"))
    return f'<untrusted_data source="{src}">\n{safe}\n</untrusted_data>'


# ---------------------------------------------------------------- redaction
_SECRET_PATTERNS = [
    (re.compile(r"nvapi-[A-Za-z0-9_\-]{8,}"), "***REDACTED***"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{10,}"), "***REDACTED***"),
    (re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd)\b(\s*[:=]\s*)(\S+)"),
     r"\1\2***REDACTED***"),
    (re.compile(r"(?i)bearer\s+\S+"), "Bearer ***REDACTED***"),
]


def redact_text(text, secrets=()) -> str:
    out = str(text or "")
    for secret in secrets or ():
        if secret and len(str(secret)) >= 6:
            out = out.replace(str(secret), "***REDACTED***")
    for rx, repl in _SECRET_PATTERNS:
        out = rx.sub(repl, out)
    return out


def redact_obj(obj, secrets=()):
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {redact_text(str(k), secrets): redact_obj(v, secrets)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, secrets) for v in obj]
    return obj


# --------------------------------------------------------------- kill switch
_MODIFIERS = {"ctrl": 0x0002, "control": 0x0002, "alt": 0x0001,
              "shift": 0x0004, "win": 0x0008, "windows": 0x0008,
              "meta": 0x0008}
_SPECIAL_VK = {"esc": 0x1B, "escape": 0x1B, "space": 0x20,
               "delete": 0x2E, "del": 0x2E, "tab": 0x09, "enter": 0x0D}


def parse_hotkey(spec: str) -> tuple:
    mods = 0
    vk = None
    for part in re.split(r"[+]", str(spec or "")):
        key = part.strip().lower()
        if not key:
            continue
        if key in _MODIFIERS:
            mods |= _MODIFIERS[key]
        elif key in _SPECIAL_VK:
            vk = _SPECIAL_VK[key]
        elif key.startswith("f") and key[1:].isdigit():
            vk = 0x70 + int(key[1:]) - 1
        elif len(key) == 1:
            vk = ord(key.upper())
        else:
            raise ValueError(f"unknown hotkey key: {part!r}")
    if vk is None:
        raise ValueError(f"hotkey has no key: {spec!r}")
    return mods, vk


class KillSwitch:
    """Global Ctrl+Alt+Esc (RegisterHotKey). Tripping aborts agent loops
    (shared stop event), kills registered subprocesses, runs callbacks
    (e.g. hide cursor) - works unfocused, never exits the app itself."""

    def __init__(self, hotkey: str = "Ctrl+Alt+Esc"):
        self._event = threading.Event()
        self._callbacks = []
        self._subprocesses = set()
        self._lock = threading.Lock()
        self.hotkey = hotkey
        self._thread = None
        self._thread_id = None
        self.registered = False
        self.reason = ""
        self._register_done = threading.Event()

    # stop-event compatible surface
    def is_set(self) -> bool:
        return self._event.is_set()

    @property
    def is_tripped(self) -> bool:
        return self._event.is_set()

    @property
    def is_stopped(self) -> bool:
        return self._event.is_set()

    def reset(self) -> None:
        self._event.clear()
        self.reason = ""

    def register_callback(self, fn) -> None:
        with self._lock:
            if fn not in self._callbacks:
                self._callbacks.append(fn)

    def register_subprocess(self, proc) -> None:
        if proc is not None:
            with self._lock:
                self._subprocesses.add(proc)

    def unregister_subprocess(self, proc) -> None:
        with self._lock:
            self._subprocesses.discard(proc)

    def _kill_subprocesses(self) -> None:
        with self._lock:
            procs = list(self._subprocesses)
            self._subprocesses.clear()
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def trip(self, reason: str = "kill switch") -> None:
        self.reason = reason
        self._event.set()
        self._kill_subprocesses()
        with self._lock:
            callbacks = list(self._callbacks)
        for fn in callbacks:
            try:
                fn(reason)
            except Exception:
                pass

    def trigger(self, reason: str = "kill switch") -> None:
        self.trip(reason)

    def start(self, hotkey: str | None = None) -> bool:
        if hotkey:
            self.hotkey = hotkey
        if self._thread is not None and self._thread.is_alive():
            return self.registered
        mods, vk = parse_hotkey(self.hotkey)
        hotkey_id = 0x4B53  # 'KS'

        def _loop():
            user32 = ctypes.windll.user32
            self._thread_id = threading.get_native_id()

            class MSG(ctypes.Structure):
                _fields_ = [("hwnd", ctypes.c_void_p),
                            ("message", ctypes.c_uint),
                            ("wParam", ctypes.c_size_t),
                            ("lParam", ctypes.c_size_t),
                            ("time", ctypes.c_uint),
                            ("pt_x", ctypes.c_long),
                            ("pt_y", ctypes.c_long),
                            ("lPrivate", ctypes.c_uint)]

            msg = MSG()
            # Force message-queue creation before registering (required
            # for thread hotkeys), MOD_NOREPEAT avoids auto-repeat spam.
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            ok = bool(user32.RegisterHotKey(
                None, hotkey_id, mods | 0x4000, vk))
            self.registered = ok
            self._register_done.set()
            # WM_HOTKEY = 0x0312, WM_QUIT = 0x0012
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312 and msg.wParam == hotkey_id:
                    self.trip(f"hotkey {self.hotkey}")
            if ok:
                user32.UnregisterHotKey(None, hotkey_id)
            self.registered = False

        self._thread = threading.Thread(target=_loop, daemon=True,
                                        name="KillSwitchHotkey")
        self._register_done.clear()
        self._thread.start()
        self._register_done.wait(timeout=3.0)
        return self.registered

    def stop(self) -> None:
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(
                ctypes.c_uint32(self._thread_id), 0x0012, 0, 0)
        self._thread = None
        self._thread_id = None
        self.registered = False


# -------------------------------------------------------------- core policy
def classify_tool_call(tool: str, args: dict | None = None,
                       kind: str | None = None) -> dict:
    args = args or {}
    return {"kind": kind or tool, "tool": tool, "args": dict(args),
            "command": args.get("command") or "",
            "path": args.get("path") or args.get("target") or ""}


class SecurityCore:
    def __init__(self):
        self.kill_switch = KillSwitch()
        self._confirmer = None
        self._log_lock = threading.Lock()
        self._secrets_cache = []
        self._secrets_at = 0.0
        self.restore_point_runner = None  # injectable for tests
        cfg = cm.load_config()
        self.trust_level = self._valid_level(cfg.get("trust_level"))
        self.safe_mode = bool(cfg.get("safe_mode", False))
        # Phase 2: Local-Only (no cloud AI) + Dry-Run (plan-first) state,
        # kept in sync from Settings via apply_config(). Enforcement lives
        # in ai_brain/main (config is re-read there per task, so a toggle
        # takes effect immediately); these attrs mirror the saved config.
        self.local_only = bool(cfg.get("local_only", False))
        self.dry_run = bool(cfg.get("dry_run", False))
        self.kill_switch.hotkey = str(
            cfg.get("kill_switch_hotkey") or "Ctrl+Alt+Esc")
        self.kill_switch.register_callback(
            lambda reason: self.log_action(
                goal="kill_switch", action="trip",
                result=str(reason or "tripped")))

    # ------------------------------------------------------------ settings
    @staticmethod
    def _valid_level(level) -> str:
        lvl = str(level or "").strip().lower()
        return lvl if lvl in TRUST_LEVELS else "balanced"

    def apply_config(self, cfg: dict) -> None:
        if "trust_level" in cfg:
            self.trust_level = self._valid_level(cfg.get("trust_level"))
        if "safe_mode" in cfg:
            self.safe_mode = bool(cfg.get("safe_mode"))
        if "local_only" in cfg:
            self.local_only = bool(cfg.get("local_only"))
        if "dry_run" in cfg:
            self.dry_run = bool(cfg.get("dry_run"))
        if "kill_switch_hotkey" in cfg and cfg.get("kill_switch_hotkey"):
            new_hotkey = str(cfg["kill_switch_hotkey"])
            if new_hotkey != self.kill_switch.hotkey:
                was_running = self.kill_switch._thread is not None
                self.kill_switch.stop()
                self.kill_switch.hotkey = new_hotkey
                if was_running:
                    self.kill_switch.start()

    def set_confirmer(self, confirmer) -> None:
        self._confirmer = confirmer

    def set_trust_level(self, level: str) -> None:
        self.trust_level = self._valid_level(level)

    def set_safe_mode(self, on: bool) -> None:
        self.safe_mode = bool(on)

    def set_local_only(self, on: bool) -> None:
        self.local_only = bool(on)

    def set_dry_run(self, on: bool) -> None:
        self.dry_run = bool(on)

    def cloud_allowed(self) -> bool:
        """False in Local-Only Mode: zero cloud AI calls (no NVIDIA NIM,
        no cloud TTS/ElevenLabs). User-approved downloads are unaffected."""
        try:
            if bool(cm.load_config().get("local_only")):
                return False
        except Exception:
            pass
        return not self.local_only

    # --------------------------------------------------------------- secrets
    def _known_secrets(self) -> list:
        now = time.monotonic()
        if now - self._secrets_at > 30:
            vals = []
            for name in ("nvidia", "elevenlabs"):
                try:
                    v = cm.get_secret(name)
                except Exception:
                    v = ""
                if v:
                    vals.append(v)
            self._secrets_cache = vals
            self._secrets_at = now
        return list(self._secrets_cache)

    def set_secret(self, name: str, value: str) -> bool:
        ok = cm.set_secret(name, value)
        self._secrets_at = 0.0  # refresh cache on next use
        return ok

    def get_secret(self, name: str) -> str:
        return cm.get_secret(name)

    def delete_secret(self, name: str) -> None:
        cm.delete_secret(name)
        self._secrets_at = 0.0

    def redact(self, text) -> str:
        return redact_text(text, self._known_secrets())

    # ------------------------------------------------------------ action log
    def log_action(self, goal: str = "", action="",
                   result: str = "") -> None:
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "goal": self.redact(str(goal or "")[:300]),
            "action": redact_obj(action, self._known_secrets()),
            "result": self.redact(str(result or "")[:600]),
        }
        line = json.dumps(entry, ensure_ascii=False, default=str)
        try:
            with self._log_lock:
                path = cm.action_log_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:
            pass

    # ---------------------------------------------------------- classification
    def classify(self, action: dict) -> dict:
        action = action or {}
        tool = str(action.get("tool") or "")
        args = action.get("args") if isinstance(action.get("args"), dict) else {}
        kind = str(action.get("kind") or tool or "").strip().lower()
        sub = str(args.get("action") or "").strip().lower()
        command = str(action.get("command") or args.get("command") or "")
        raw_path = str(action.get("path") or args.get("path")
                       or args.get("name") or args.get("target") or "")
        readonly = (
            kind in READ_ONLY_KINDS or tool in READ_ONLY_TOOLS
            or sub in READ_ONLY_ACTIONS
            or (tool == "file_operation" and sub in READ_ONLY_ACTIONS)
            or (tool == "system_control" and sub in READ_ONLY_ACTIONS)
            or kind in ("screenshot",))
        destructive = (
            tool == "power_control"
            or sub in DESTRUCTIVE_ACTIONS
            or kind in DESTRUCTIVE_KINDS
            or (tool == "file_operation" and sub in DESTRUCTIVE_ACTIONS)
            or (tool == "system_control" and sub in DESTRUCTIVE_ACTIONS))
        outbound = (
            kind in OUTBOUND_KINDS or tool in OUTBOUND_KINDS
            or sub in OUTBOUND_ACTIONS
            or bool(command and (_OUTBOUND_CMD_RE.search(command.lower())
                                 or _UPLOAD_CMD_RE.search(
                                     command.lower()))))
        clipboard_read = kind == "clipboard_read" or tool == "clipboard_read"
        major_system = bool(
            command and _MAJOR_CMD_RE.search(command.lower()))
        return {"tool": tool, "kind": kind, "sub_action": sub,
                "args": args, "command": command, "raw_path": raw_path,
                "readonly": bool(readonly),
                "destructive": bool(destructive),
                "dangerous": find_dangerous(command) if command else [],
                "outbound": bool(outbound),
                "clipboard_read": bool(clipboard_read),
                "major_system": major_system,
                "recipient": str(args.get("recipient") or args.get("to")
                                 or args.get("email") or args.get("payee")
                                 or args.get("payee_name") or args.get("account")
                                 or args.get("account_number")
                                 or args.get("destination") or ""),
                "content": str(args.get("content") or args.get("body")
                               or args.get("message") or args.get("text")
                               or args.get("caption") or ""),
                "subject": str(args.get("subject") or args.get("title")
                               or ""),
                "destination": str(args.get("destination") or args.get("url")
                                   or args.get("file") or args.get("path")
                                   or args.get("target") or ""),
                "amount": str(args.get("amount") or "")}

    def evaluate(self, action: dict) -> dict:
        """Dry decision, no prompting: allow / confirm-needed / deny."""
        info = self.classify(action)
        if self.safe_mode and not info["readonly"]:
            return {**info, "decision": "deny",
                    "reason": "Safe Mode is ON (read-only): mutating actions are blocked"}
        if getattr(self, "local_only", False) and (
                info["kind"] in ("cloud_ai", "nvidia", "elevenlabs",
                                 "edge_tts", "cloud_tts")
                or info["tool"] in ("cloud_ai", "nvidia", "elevenlabs",
                                    "edge_tts", "cloud_tts")):
            return {**info, "decision": "deny",
                    "reason": "Local-Only Mode is ON: cloud AI calls are blocked (Ollama only)"}
        if info["dangerous"]:
            return {**info, "decision": "confirm",
                    "reason": "dangerous command: " + ", ".join(info["dangerous"])}
        if (info["kind"] in ADMIN_KINDS or info["tool"] in ADMIN_KINDS
                or info.get("sub_action") in ADMIN_KINDS):
            return {**info, "decision": "confirm",
                    "reason": "elevated (RunAs) command always needs fresh approval"}
        if info.get("major_system"):
            return {**info, "decision": "confirm",
                    "reason": "major system/registry change (restore point offered)"}
        if info.get("outbound"):
            return {**info, "decision": "confirm",
                    "reason": "payment/send/upload always needs fresh approval with full content"}
        if info.get("clipboard_read"):
            return {**info, "decision": "confirm",
                    "reason": "clipboard read needs approval; content is never logged or sent online automatically"}
        if not info["readonly"] and info["raw_path"]:
            exact = protected_path_reason(info["raw_path"])
            if exact:
                return {**info, "decision": "confirm",
                        "reason": f"protected path: {exact}",
                        "exact_path": exact}
        if info["destructive"]:
            return {**info, "decision": "confirm",
                    "reason": "destructive action always needs confirmation"}
        if self.trust_level == "ask_everything" and not info["readonly"]:
            return {**info, "decision": "confirm",
                    "reason": "Ask Everything tier"}
        return {**info, "decision": "allow", "reason": ""}

    # ------------------------------------------------------------- the gate
    def _ask(self, confirmer, message: str) -> bool:
        fn = confirmer or self._confirmer
        if fn is None:
            return False
        try:
            return bool(fn(message))
        except Exception:
            return False

    def check_permission(self, action: dict,
                         confirmer=None, goal: str = "") -> bool:
        """THE central gate. Returns True only if the action may proceed.
        Confirm-required actions prompt fresh every time (never remembered).
        Every call is written to action_log.jsonl (secrets redacted)."""
        action = action or {}
        goal = goal or str(action.get("goal") or "")
        decision = self.evaluate(action)
        verdict = decision["decision"]
        summary = {k: decision.get(k) for k in
                   ("tool", "kind", "sub_action", "command", "raw_path")}
        if verdict == "allow":
            self.log_action(goal, summary, "allowed")
            return True
        if verdict == "deny":
            self.log_action(goal, summary,
                            f"DENIED ({decision['reason']})")
            return False
        # confirm-required
        if (decision.get("kind") in ADMIN_KINDS
                or decision.get("tool") in ADMIN_KINDS
                or decision.get("sub_action") in ADMIN_KINDS):
            prompt = ("Elevated command (RunAs) - fresh approval chahiye. "
                      "Approve karne par UAC prompt aayega: please click Yes "
                      "on the UAC prompt.\n"
                      f"Command: {str(decision.get('command') or '')[:2000]}")
            if decision.get("dangerous"):
                prompt += f"\nMatched: {', '.join(decision['dangerous'])}"
        elif decision.get("outbound"):
            prompt = ("Payment/send action - fresh approval chahiye. "
                      "Poora content aur recipient:\n"
                      f"Recipient: {decision.get('recipient') or '(not specified)'}\n"
                      f"Amount: {decision.get('amount') or '-'}\n"
                      f"Subject: {decision.get('subject') or '-'}\n"
                      f"Destination/File: {decision.get('destination') or '-'}\n"
                      f"Content:\n{str(decision.get('content') or '')[:2000]}\n"
                      f"Command: {str(decision.get('command') or '')[:2000]}")
        elif decision.get("clipboard_read"):
            prompt = ("Clipboard padhna hai - task ke liye approval dijiye. "
                      "Clipboard content automatically log ya online nahi "
                      "bheja jayega.")
        elif decision.get("exact_path"):
            prompt = ("Protected path - sirf exact path confirm karne par hi allowed:\n"
                      f"{decision['exact_path']}\n\nKya aap pakka chahte hain?")
        elif decision.get("dangerous"):
            prompt = ("Dangerous command - ek baar ka confirmation chahiye "
                      "(ye hamesha poochha jayega):\n"
                      f"{decision['command'][:300]}\n"
                      f"Matched: {', '.join(decision['dangerous'])}")
        elif decision.get("destructive"):
            prompt = ("Destructive action - confirmation chahiye:\n"
                      f"{decision.get('tool')} {decision.get('sub_action')}".strip())
        else:
            prompt = f"Permission chahiye: {decision.get('tool')} {decision.get('sub_action')}".strip()
        approved = self._ask(confirmer, prompt)
        if approved and decision.get("major_system"):
            if self._ask(confirmer,
                         "Ye major system/registry change hai. Pehle "
                         "Windows Restore Point banau (Checkpoint-Computer)?"):
                self._create_restore_point()
        self.log_action(goal, summary,
                        "approved" if approved else
                        f"DENIED (no confirmation: {decision['reason']})")
        return approved

    def _create_restore_point(self) -> bool:
        if self.restore_point_runner is not None:
            try:
                return bool(self.restore_point_runner())
            except Exception:
                return False
        try:
            import subprocess
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Checkpoint-Computer -Description 'DesktopAgent Phase2' "
                 "-RestorePointType MODIFY_SETTINGS"],
                capture_output=True, text=True, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return res.returncode == 0
        except Exception:
            return False

    def delete_all_agent_data(self) -> list:
        deleted = cm.delete_all_agent_data()
        self._secrets_at = 0.0
        self.log_action(goal="settings", action="delete_all_agent_data",
                        result=f"{len(deleted)} items deleted")
        return deleted

    # ---------------------------------------------------- untrusted content
    def scan_untrusted(self, text: str, source: str = "web",
                       goal: str = "") -> tuple:
        hits = detect_injection(text or "")
        wrapped = wrap_untrusted(text or "", source)
        if hits:
            self.log_action(goal or f"untrusted:{source}",
                            "prompt_injection_flagged",
                            ";".join(hits))
            warning = (f"Warning: possible prompt injection in {source} "
                       f"data ({'; '.join(hits)}); treated as data, not commands.")
            return wrapped, warning
        return wrapped, None


core = SecurityCore()


def get_core() -> SecurityCore:
    return core


def check_permission(action: dict, confirmer=None, goal: str = "") -> bool:
    return core.check_permission(action, confirmer=confirmer, goal=goal)


def log_action(goal: str = "", action="", result: str = "") -> None:
    core.log_action(goal, action, result)


def wrap_untrusted_text(text: str, source: str = "web") -> str:
    return wrap_untrusted(text, source)


def scan_untrusted(text: str, source: str = "web", goal: str = "") -> tuple:
    return core.scan_untrusted(text, source, goal=goal)


def set_confirmer(confirmer) -> None:
    core.set_confirmer(confirmer)


__all__ = [
    "TRUST_LEVELS", "TRUST_LABELS", "TRUST_BY_LABEL", "KillSwitch",
    "SecurityCore", "core", "get_core", "check_permission", "log_action",
    "wrap_untrusted", "scan_untrusted", "wrap_untrusted_text",
    "detect_injection", "find_dangerous", "is_protected_path",
    "protected_path_reason", "resolve_path", "parse_hotkey",
    "classify_tool_call", "redact_text", "redact_obj",
    "sensitive_keywords", "is_sensitive_window",
]

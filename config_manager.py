"""config_manager.py - Phase 1: safe config, folders, logs, DPI, DPAPI.

Owns %APPDATA%\\DesktopAgent\\config.json integrity: corrupted files are
backed up (rolling, last 5) and replaced with safe defaults; legacy
plain-text API keys are migrated to DPAPI-encrypted values and scrubbed.
"""
from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import shutil
import sys
import threading
import traceback
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import app_config as _app_config

APP_FOLDER = "DesktopAgent"
FOLDER_NAMES = ("DesktopAgent_Exports", "DesktopAgent_Backup",
                "DesktopAgent_Sandbox", "DesktopAgent_Downloads",
                "crash_logs", "logs")
PHASE1_DEFAULTS = {
    "trust_level": "balanced",
    "safe_mode": False,
    "kill_switch_hotkey": "Ctrl+Alt+Esc",
    "nvidia_api_key_dpapi": "",
    "elevenlabs_api_key": "",
    "elevenlabs_api_key_dpapi": "",
    # Phase 2 privacy / reliability
    "local_only": False,
    "dev_mode": False,
    "dry_run": False,
    "cloud_consent_given": False,
    "sensitive_window_keywords": [
        "keepass", "bitwarden", "1password", "lastpass", "dashlane",
        "nordpass", "keeper", "enpass", "proton pass", "password manager",
        "bank", "hdfc", "sbi ", "icici",
        "axis bank", "kotak", "paytm", "phonepe", "gpay", "google pay",
        "upi", "bhim", "razorpay", "paypal", "wallet", "crypto",
        "freecharge", "bharatpe",
        "netbanking", "internet banking",
    ],
}
_STR_KEYS = {"nvidia_api_key", "vision_model", "fast_model", "ai_mode",
             "ollama_base_url", "ollama_model", "ollama_fallback_model",
             "benchmark_winner", "voice_language", "trust_level",
             "kill_switch_hotkey", "nvidia_api_key_dpapi",
             "elevenlabs_api_key", "elevenlabs_api_key_dpapi",
             "elevenlabs_voice_id", "elevenlabs_model_id", "ptt_hotkey"}
_BOOL_KEYS = {"safe_mode", "local_only", "dry_run", "cloud_consent_given",
              "dev_mode"}
_INT_KEYS = {"ollama_num_ctx", "ollama_num_threads", "benchmark_score",
             "autonomous_max_steps", "usage_limit_nvidia_calls",
             "usage_limit_elevenlabs_calls"}
_FLOAT_KEYS = {"ollama_timeout"}
_LIST_KEYS = {"nvidia_fallback_models", "vision_fallback_models",
              "sensitive_window_keywords"}


def appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / APP_FOLDER


def config_path() -> Path:
    return appdata_dir() / "config.json"


def folder(name: str) -> Path:
    return appdata_dir() / name


def ensure_folders() -> dict:
    paths = {}
    for name in FOLDER_NAMES:
        p = appdata_dir() / name
        p.mkdir(parents=True, exist_ok=True)
        paths[name] = p
    return paths


def action_log_path() -> Path:
    return appdata_dir() / "action_log.jsonl"


def session_state_path() -> Path:
    return appdata_dir() / "session_state.json"


def save_session_state(state: dict | None) -> None:
    try:
        path = session_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not state:
            path.unlink(missing_ok=True)
            return
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def load_session_state() -> dict | None:
    try:
        data = json.loads(session_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("goal") else None
    except Exception:
        return None


def clear_session_state() -> None:
    save_session_state(None)


def user_backup_dir() -> Path:
    return Path.home() / "DesktopAgent_Backup"


def delete_all_agent_data() -> list:
    """Phase-2 'Delete All Agent Data': logs, history, session, crash
    logs, config backups, screenshots and stored keys. config.json itself
    stays (defaults, secrets cleared). Paths are confined to the app
    folders before anything is removed."""
    deleted = []
    # Release the open app.log handle first, otherwise Windows refuses
    # to unlink it mid-run and the log would survive the wipe.
    try:
        if _logger is not None:
            for handler in list(_logger.handlers):
                try:
                    handler.flush()
                    handler.close()
                except Exception:
                    pass
                _logger.removeHandler(handler)
    except Exception:
        pass
    save_config({"nvidia_api_key": "", "elevenlabs_api_key": "",
                 "nvidia_api_key_dpapi": "", "elevenlabs_api_key_dpapi": ""})
    targets = [
        action_log_path(),
        appdata_dir() / "chat_history.json",
        session_state_path(),
        appdata_dir() / "memory.json",
        folder("logs") / "app.log",
    ]
    base = appdata_dir().resolve()
    for target in targets:
        try:
            resolved = target.resolve(strict=False)
            if str(resolved).startswith(str(base)) and resolved.exists():
                resolved.unlink()
                deleted.append(str(target))
        except OSError:
            pass
    for name in ("logs", "crash_logs", "DesktopAgent_Backup"):
        try:
            directory = (appdata_dir() / name).resolve()
            if str(directory).startswith(str(base)) and directory.is_dir():
                for child in list(directory.iterdir()):
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                        deleted.append(str(child))
                    elif child.is_file():
                        child.unlink()
                        deleted.append(str(child))
        except OSError:
            pass
    # Phase-2 file backups live in %USERPROFILE%\DesktopAgent_Backup -
    # 'backups' in the Delete-All promise includes those copies too.
    try:
        home_backups = user_backup_dir()
        if home_backups.is_dir():
            for child in list(home_backups.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                    deleted.append(str(child))
                elif child.is_file():
                    child.unlink()
                    deleted.append(str(child))
    except OSError:
        pass
    shots = Path.home() / "Pictures" / "DesktopAgentScreenshots"
    try:
        if shots.is_dir():
            for child in shots.glob("agent_obs_*.jpg"):
                child.unlink()
                deleted.append(str(child))
            for child in shots.glob("screenshot_*.png"):
                child.unlink()
                deleted.append(str(child))
    except OSError:
        pass
    return deleted


def defaults() -> dict:
    cfg = dict(_app_config.DEFAULT_CONFIG)
    cfg.update(PHASE1_DEFAULTS)
    return cfg


def _coerce(cfg: dict) -> dict:
    out = defaults()
    for key, value in (cfg or {}).items():
        if key in _STR_KEYS:
            out[key] = value if isinstance(value, str) else str(out.get(key, ""))
        elif key in _BOOL_KEYS:
            out[key] = value if isinstance(value, bool) else bool(out.get(key, False))
        elif key in _INT_KEYS:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                pass
        elif key in _FLOAT_KEYS:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                pass
        elif key in _LIST_KEYS:
            if isinstance(value, list):
                out[key] = [str(v) for v in value if str(v).strip()]
        else:
            out[key] = value  # unknown keys preserved
    return out


def _write_atomic(cfg: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _backup_file(src: Path, pattern: str, keep: int = 5) -> Path | None:
    try:
        backup_dir = folder("DesktopAgent_Backup")
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = backup_dir / pattern.format(stamp=stamp)
        shutil.copy2(src, dest)
        siblings = sorted(backup_dir.glob(pattern.format(stamp="*")),
                            key=lambda p: p.name)
        for old in siblings[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
        return dest
    except Exception:
        return None


def _backup_corrupt() -> None:
    _backup_file(config_path(), "config_corrupt_{stamp}.json", keep=5)


def _rolling_backup_last_good() -> None:
    try:
        backup_dir = folder("DesktopAgent_Backup")
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(config_path(), backup_dir / "config_backup_last.json")
    except Exception:
        pass


# ------------------------------------------------------------------- DPAPI
def _dpapi_protect(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32),
                    ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    buf = ctypes.create_string_buffer(data, len(data))
    plain = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    encrypted = Blob()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if not crypt32.CryptProtectData(ctypes.byref(plain), None, None, None,
                                     None, 0x01, ctypes.byref(encrypted)):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(encrypted.pbData, encrypted.cbData)
    finally:
        kernel32.LocalFree(encrypted.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32),
                    ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    buf = ctypes.create_string_buffer(data, len(data))
    cipher = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    plain = Blob()
    if not crypt32.CryptUnprotectData(ctypes.byref(cipher), None, None, None,
                                       None, 0x01, ctypes.byref(plain)):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(plain.pbData, plain.cbData)
    finally:
        kernel32.LocalFree(plain.pbData)


def _secret_key_name(name: str) -> str:
    n = str(name or "").strip().lower()
    for suffix in ("_api_key_dpapi", "_api_key"):
        if n.endswith(suffix):
            n = n[: -len(suffix)]
            break
    return f"{n}_api_key_dpapi"


def set_secret(name: str, value: str) -> bool:
    """Store a secret DPAPI-encrypted (base64 in config.json). Never plain."""
    value = (value or "").strip()
    if not value:
        return save_config({_secret_key_name(name): ""}) is not None
    try:
        enc = _dpapi_protect(value.encode("utf-8"))
    except Exception:
        return False
    save_config({_secret_key_name(name): base64.b64encode(enc).decode("ascii")})
    return True


def get_secret(name: str) -> str:
    raw = (load_config().get(_secret_key_name(name)) or "").strip()
    if not raw:
        return ""
    try:
        return _dpapi_unprotect(base64.b64decode(raw)).decode("utf-8")
    except Exception:
        return ""


def delete_secret(name: str) -> None:
    save_config({_secret_key_name(name): ""})


def _migrate_plain_secrets(cfg: dict) -> dict:
    """Legacy plain keys -> DPAPI fields; plain fields scrubbed."""
    changed = False
    for name, plain_key in (("nvidia", "nvidia_api_key"),
                            ("elevenlabs", "elevenlabs_api_key")):
        plain = str(cfg.get(plain_key) or "").strip()
        if plain:
            field = _secret_key_name(name)
            if not str(cfg.get(field) or "").strip():
                try:
                    enc = _dpapi_protect(plain.encode("utf-8"))
                    cfg[field] = base64.b64encode(enc).decode("ascii")
                except Exception:
                    cfg[field] = ""
            cfg[plain_key] = ""
            changed = True
    return cfg if not changed else cfg


# --------------------------------------------------------------- load/save
def load_config() -> dict:
    ensure_folders()
    path = config_path()
    if not path.exists():
        cfg = defaults()
        _write_atomic(cfg)
        return cfg
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config root is not an object")
    except Exception:
        _backup_corrupt()
        cfg = defaults()
        _write_atomic(cfg)
        return cfg
    cfg = _coerce(data)
    before = dict(cfg)
    cfg = _migrate_plain_secrets(cfg)
    if cfg != before:
        _write_atomic(cfg)
    return cfg


def save_config(updates: dict | None = None,
                config: dict | None = None) -> dict:
    cfg = _coerce(dict(config)) if config is not None else load_config()
    if updates:
        cfg = _coerce({**cfg, **updates})
    cfg = _migrate_plain_secrets(cfg)
    if config_path().exists():
        _rolling_backup_last_good()
    _write_atomic(cfg)
    return cfg


# ------------------------------------------------------------------- logs
_logger = None
_started = False


def setup_logging() -> logging.Logger:
    global _logger
    if _logger is not None:
        return _logger
    ensure_folders()
    logger = logging.getLogger("desktopagent")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = RotatingFileHandler(
            folder("logs") / "app.log", maxBytes=10 * 1024 * 1024,
            backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(threadName)s %(message)s"))
        logger.addHandler(handler)
    _logger = logger
    return logger


def get_logger() -> logging.Logger:
    return _logger or setup_logging()


def _write_crash(text: str) -> None:
    try:
        crash_dir = folder("crash_logs")
        crash_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        (crash_dir / f"crash_{stamp}.log").write_text(text, encoding="utf-8")
    except Exception:
        pass


def install_crash_handlers() -> None:
    prev_hook = sys.excepthook

    def hook(exc_type, exc, tb):
        _write_crash("".join(traceback.format_exception(exc_type, exc, tb)))
        try:
            get_logger().error("uncaught", exc_info=(exc_type, exc, tb))
        except Exception:
            pass
        if prev_hook is not None:
            prev_hook(exc_type, exc, tb)

    sys.excepthook = hook

    def thread_hook(args):
        text = "".join(traceback.format_exception(
            args.exc_type, args.exc_value, args.exc_traceback))
        _write_crash(text)

    try:
        threading.excepthook = thread_hook
    except Exception:
        pass


# -------------------------------------------------------------------- DPI
_dpi_done = False


def enable_dpi_awareness() -> bool:
    global _dpi_done
    if _dpi_done:
        return True
    _dpi_done = True
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return True
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return True
    except Exception:
        return False


def ensure_started() -> dict:
    """Idempotent Phase-1 startup: folders, valid config, logs, crash
    handlers, DPI. Call before creating any Tk window."""
    global _started
    ensure_folders()
    cfg = load_config()
    setup_logging()
    if not _started:
        install_crash_handlers()
        _started = True
    enable_dpi_awareness()
    # Phase-9A protected-core manifest: refuse to start on tampering.
    # Missing manifest (fresh install) is allowed; a present-but-stale
    # one raises ProtectedCoreTampered for main() to surface loudly.
    try:
        import self_builder
        self_builder.check_protected_core()
    except Exception as exc:
        if type(exc).__name__ == "ProtectedCoreTampered":
            raise
    return cfg

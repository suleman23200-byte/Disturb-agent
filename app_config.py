"""app_config.py - DesktopAgent settings + persistent chat history.

Location: %APPDATA%\\DesktopAgent\\  (config.json + chat_history.json)
API key resolution: saved config key first, NVIDIA_API_KEY env var as
fallback. No personal key is ever hardcoded in the source.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

APP_NAME = "DesktopAgent"
# Hybrid AI defaults (benchmark-locked Dec 2026 on this Celeron N4000 laptop,
# see benchmark_results.json): the nano-omni model below is the only tested
# candidate that is not retired (llama-3.2-90b / llama-3.3-70b -> HTTP 410,
# qwen2.5-72b -> HTTP 404). Ollama is capped at num_ctx=2048 / num_threads=2
# so the local fallback stays light on 2 cores / 8 GB RAM.
DEFAULT_CONFIG = {
    "nvidia_api_key": "",
    "vision_model": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "fast_model": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "nvidia_fallback_models": ["nvidia/nemotron-3.5-lightning-30b-a3b"],
    "vision_fallback_models": ["nvidia/nemotron-3.5-super-vl-120b-a12b"],
    "ai_mode": "auto",
    "ollama_base_url": "http://127.0.0.1:11434",
    "ollama_model": "qwen2.5:1.5b",
    "ollama_fallback_model": "qwen2.5:0.5b",
    "ollama_num_ctx": 2048,
    "ollama_num_threads": 2,
    "ollama_timeout": 30,
    "benchmark_winner": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "benchmark_score": 50,
    "local_only": False,
    "dev_mode": False,
    "elevenlabs_voice_id": "zmh5xhBvMzqR4ZlXgcgL",
    "elevenlabs_model_id": "eleven_multilingual_v2",
    "ptt_hotkey": "Ctrl+Space",
    "dry_run": False,
    "cloud_consent_given": False,
    "sensitive_window_keywords": [],
    "voice_language": "auto",
    "theme": "dark",
    "font_size": 10,
    "first_run_done": False,
    "reminders_voice": False,
    "update_check_url": "",
    "usage_limit_nvidia_calls": 1000,
    "usage_limit_elevenlabs_calls": 500,
    "autonomous_max_steps": 12,
}
MAX_HISTORY = 300


def appdata_dir() -> Path:
    """%APPDATA%\\DesktopAgent (computed dynamically so tests can redirect)."""
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / APP_NAME


def config_path() -> Path:
    return appdata_dir() / "config.json"


def history_path() -> Path:
    return appdata_dir() / "chat_history.json"


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    return cfg


def save_config(updates: dict | None = None, config: dict | None = None) -> dict:
    cfg = dict(config) if config is not None else load_config()
    if updates:
        cfg.update(updates)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg


def get_api_key() -> str:
    """DPAPI-encrypted Settings key wins; then NVIDIA_API_KEY env var;
    then any legacy plain-text key (config_manager migrates those)."""
    try:
        import config_manager
        secret = config_manager.get_secret("nvidia")
        if secret:
            return secret
    except Exception:
        pass
    return os.environ.get("NVIDIA_API_KEY", "").strip() \
        or (load_config().get("nvidia_api_key") or "").strip()


def get_fast_model() -> str:
    cfg = load_config()
    return (cfg.get("fast_model") or "").strip() \
        or os.environ.get("NVIDIA_MODEL", "").strip()


def get_vision_model() -> str:
    cfg = load_config()
    return (cfg.get("vision_model") or "").strip() \
        or os.environ.get("NVIDIA_VISION_MODEL", "").strip()


AI_MODES = ("auto", "online", "offline")


def get_ai_mode() -> str:
    """auto = NVIDIA first, Ollama/rule-parser on failure; online = NVIDIA
    first (still falls back so the laptop is never dead); offline = local
    Ollama + rule parser only ('Local Offline (Celeron-Safe)')."""
    if load_config().get("local_only"):
        return "offline"  # Phase-2 Local-Only Mode overrides everything
    mode = (os.environ.get("JARVIS_AI_MODE", "").strip().lower()
            or str(load_config().get("ai_mode", "auto")).strip().lower())
    return mode if mode in AI_MODES else "auto"


def get_ollama_settings() -> dict:
    """Celeron-safe Ollama settings: num_ctx capped at 2048 and threads
    capped at 2 no matter what config says, so a stray edit can never
    max out this 2-core / 8 GB laptop."""
    cfg = load_config()
    try:
        num_ctx = int(cfg.get("ollama_num_ctx", 2048))
    except (TypeError, ValueError):
        num_ctx = 2048
    try:
        num_threads = int(cfg.get("ollama_num_threads", 2))
    except (TypeError, ValueError):
        num_threads = 2
    try:
        timeout = float(cfg.get("ollama_timeout", 30))
    except (TypeError, ValueError):
        timeout = 30.0
    return {
        "base_url": (str(cfg.get("ollama_base_url", "")
                         or "http://127.0.0.1:11434").strip().rstrip("/")),
        "model": (str(cfg.get("ollama_model", "") or "").strip()
                  or "qwen2.5:1.5b"),
        "fallback_model": (str(cfg.get("ollama_fallback_model", "") or "").strip()
                           or "qwen2.5:0.5b"),
        "num_ctx": max(512, min(2048, num_ctx)),
        "num_threads": max(1, min(2, num_threads)),
        "timeout": max(5.0, min(60.0, timeout)),
    }


def get_fallback_models() -> list:
    models = load_config().get("nvidia_fallback_models") or []
    return [str(m).strip() for m in models if str(m).strip()] \
        if isinstance(models, list) else []


# ------------------------------------------------------------ chat history
def load_history() -> list:
    try:
        data = json.loads(history_path().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_history(role: str, text: str) -> list:
    text = (text or "").strip()
    if not text:
        return load_history()
    history = load_history()
    history.append({"role": role, "text": text,
                    "ts": datetime.now().isoformat(timespec="seconds")})
    history = history[-MAX_HISTORY:]
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, indent=2, ensure_ascii=False),
                    encoding="utf-8")
    return history


def clear_history() -> None:
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]", encoding="utf-8")

"""downloader.py - Phase-7 approved downloads + quarantine + install.

Rules enforced here:
  * Before EVERY download and install the user sees a dialog (name,
    size, full URL/domain, warning badges) and nothing proceeds
    without Approve. No confirmer == no download.
  * Files land in DesktopAgent_Downloads (quarantine) with SHA-256,
    Authenticode status and a Defender scan recorded; a threat
    (Defender hit or the EICAR signature) blocks install forever.
  * .ps1/.bat/.vbs/.js etc. are NEVER auto-run: contents are shown
    and the caller must run them manually outside the agent.
  * install_history.json records each approved action; one-click
    uninstall is available when an uninstall command was recorded
    (winget installs record theirs).
Network/runner seams are injectable for tests (no real downloads or
installs happen in the test-suite).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

TRUSTED_DOMAINS = ["microsoft.com", "google.com", "github.com",
                   "nvidia.com", "ollama.com", "python.org",
                   "mozilla.org", "apple.com", "amazon.com"]
SCRIPT_SUFFIXES = {".ps1", ".bat", ".cmd", ".vbs", ".js", ".jse",
                   ".wsf", ".hta", ".scr"}
EXECUTABLE_SUFFIXES = {".exe", ".msi", ".dll", ".com"}
EICAR_MARKER = b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024


def _edit_distance(a: str, b: str, cap: int = 3) -> int:
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > cap:
        return cap + 1
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        best = i
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1,
                           prev[j - 1] + (ca != cb)))
            best = min(best, cur[-1])
        if best > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def lookalike_warnings(domain: str) -> list:
    """Warnings for domains impersonating a known brand (any label)."""
    host = str(domain or "").strip().lower().removesuffix(".")
    if not host:
        return ["empty domain"]
    for trusted in TRUSTED_DOMAINS:
        if host == trusted or host.endswith("." + trusted):
            return []
    warns = []
    if "xn--" in host:
        warns.append("punycode lookalike domain")
    labels = [p for p in host.split(".")[:-1] if p]
    for trusted in TRUSTED_DOMAINS:
        core = trusted.split(".")[0]
        for label in labels:
            # Split hyphenated tricks like "micros0ft-login" into pieces.
            pieces = [p for p in re.split(r"[^a-z0-9]+", label) if p] or [label]
            for piece in pieces:
                if piece == core and label != core:
                    warns.append(f"brand '{core}' used in non-{trusted} domain")
                elif piece == core and host.split(".")[0] == core \
                        and not host.endswith(trusted):
                    warns.append(f"brand '{core}' used in non-{trusted} domain")
                elif len(piece) >= 5 and _edit_distance(piece, core, 2) <= 2:
                    warns.append(f"domain looks like {trusted} (lookalike)")
                elif (core in piece or piece in core) and len(core) >= 4 \
                        and len(piece) >= 4:
                    warns.append(f"domain embeds brand '{core}'")
    # de-dupe, preserve order
    out = []
    for w in warns:
        if w not in out:
            out.append(w)
    return out


def human_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _normalize_url(url: str) -> str:
    raw = str(url or "").strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
        raw = "https://" + raw
    return raw


def _safe_name(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_",
                  os.path.basename(str(name or ""))).strip("._")
    return base or "download"


def default_download_dir() -> Path:
    try:
        import config_manager
        d = config_manager.folder("DesktopAgent_Downloads")
    except Exception:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        d = Path(base) / "DesktopAgent" / "DesktopAgent_Downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


class DownloadManager:
    def __init__(self, download_dir=None, confirmer=None,
                 urlopen_func=None, runner=None):
        self.download_dir = Path(download_dir) if download_dir \
            else default_download_dir()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.confirmer = confirmer
        self._urlopen = urlopen_func or urllib.request.urlopen
        self._runner = runner
        try:
            import config_manager
            self.history_path = config_manager.appdata_dir() / "install_history.json"
        except Exception:
            self.history_path = self.download_dir.parent / "install_history.json"

    # ------------------------------------------------------------- helpers
    def _run(self, argv, timeout=60):
        if self._runner is not None:
            return self._runner(argv, timeout=timeout)
        try:
            res = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return res.returncode, ((res.stdout or "") + (res.stderr or ""))
        except subprocess.TimeoutExpired:
            return -1, "timeout"
        except Exception as exc:
            return -1, str(exc)

    def _ask(self, confirmer, message: str) -> bool:
        fn = confirmer or self.confirmer
        if fn is None:
            return False
        try:
            return bool(fn(message))
        except Exception:
            return False

    def inspect_url(self, url: str, probe_size: bool = False) -> dict:
        full = _normalize_url(url)
        parsed = urllib.parse.urlparse(full)
        host = (parsed.hostname or "").lower()
        name = _safe_name(urllib.parse.unquote(parsed.path.rstrip("/"))) \
            if parsed.path.strip("/") else (host or "download")
        warnings = []
        if parsed.scheme.lower() == "http":
            warnings.append("HTTP: connection is not encrypted")
        warnings.extend(lookalike_warnings(host))
        size = None
        if probe_size:
            try:
                req = urllib.request.Request(full, method="HEAD")
                with self._urlopen(req, timeout=12) as resp:
                    headers = getattr(resp, "headers", None) or {}
                    val = headers.get("Content-Length") \
                        if hasattr(headers, "get") else None
                    size = int(val) if val else None
            except Exception:
                size = None
        return {"url": full, "domain": host, "name": name,
                "size_bytes": size, "scheme": parsed.scheme.lower(),
                "warnings": warnings}

    # ------------------------------------------------------------- history
    def history(self) -> list:
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _record(self, entry: dict) -> None:
        try:
            items = self.history()
            items.append(entry)
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.history_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(items[-500:], indent=2,
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.history_path)
        except Exception:
            pass

    def _history_entry_for(self, path) -> dict | None:
        target = str(path)
        for entry in reversed(self.history()):
            if str(entry.get("path") or "") == target:
                return entry
        return None

    # ---------------------------------------------------------------- scans
    def authenticode(self, path) -> dict:
        ps_path = str(path).replace("'", "''")
        code, out = self._run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Get-AuthenticodeSignature -LiteralPath '{ps_path}' | "
             "Select-Object -ExpandProperty Status"],
            timeout=30)
        status = ""
        for line in str(out or "").splitlines():
            line = line.strip()
            if line:
                status = line
        return {"status": status or "unknown",
                "signed": status.lower() == "valid",
                "raw": str(out or "")[:300]}

    def defender_scan(self, path) -> dict:
        exe = None
        roots = [Path(os.environ.get("ProgramData", r"C:\ProgramData"))
                 / "Microsoft" / "Windows Defender" / "Platform"]
        for root in roots:
            try:
                found = sorted(root.glob("*/MpCmdRun.exe"))
                if found:
                    exe = str(found[-1])
                    break
            except Exception:
                continue
        if not exe:
            return {"status": "scanner_unavailable", "threat": False}
        code, out = self._run([exe, "-Scan", "-ScanType", "3", "-File",
                               str(path)], timeout=180)
        low = str(out or "").lower()
        if "no threats found" in low or "no threat" in low:
            return {"status": "clean", "threat": False, "raw": str(out)[:300]}
        if "threat" in low or "malware" in low or "infected" in low:
            return {"status": "threat_found", "threat": True,
                    "raw": str(out)[:300]}
        if code == 0:
            return {"status": "clean", "threat": False, "raw": str(out)[:300]}
        return {"status": "scan_error", "threat": False, "raw": str(out)[:300]}

    # -------------------------------------------------------------- download
    def download(self, url: str, confirmer=None, install: bool = False) -> dict:
        info = self.inspect_url(url, probe_size=True)
        prompt = (
            "Download approve karein?\n"
            f"File: {info['name']}\n"
            f"Size: {human_size(info['size_bytes']) if info['size_bytes'] else 'unknown'}"
            + (f" ({info['size_bytes']} bytes)" if info["size_bytes"] else "") + "\n"
            f"URL: {info['url']}\n"
            f"Domain: {info['domain']}\n"
            f"Warnings: {'; '.join(info['warnings']) if info['warnings'] else 'none'}")
        if not self._ask(confirmer, prompt):
            return {"status": "blocked_no_approval", "info": info}

        dest = self.download_dir / info["name"]
        if dest.exists():
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = self.download_dir / f"{dest.stem}_{stamp}{dest.suffix}"
        sha = hashlib.sha256()
        total = 0
        sample = b""
        last_exc = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    info["url"],
                    headers={"User-Agent": "DesktopAgent/1.0"})
                with self._urlopen(req, timeout=12) as resp:
                    with open(dest, "wb") as fh:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            if len(sample) < 65536:
                                sample += chunk[:65536 - len(sample)]
                            sha.update(chunk)
                            fh.write(chunk)
                            total += len(chunk)
                            if total > MAX_DOWNLOAD_BYTES:
                                raise ValueError("download too large")
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                try:
                    dest.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        if last_exc is not None:
            return {"status": "download_failed", "info": info,
                    "error": str(last_exc)}

        signature = self.authenticode(dest)
        scan = self.defender_scan(dest)
        is_eicar = EICAR_MARKER in sample
        threat = bool(is_eicar or scan.get("threat"))
        suffix = dest.suffix.lower()
        script_contents = None
        if suffix in SCRIPT_SUFFIXES:
            try:
                script_contents = dest.read_text(
                    encoding="utf-8", errors="ignore")[:4000]
            except OSError:
                script_contents = ""
            status = "downloaded_script_requires_approval"
        elif threat:
            status = "blocked_threat"
        else:
            status = "downloaded"
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "action": "download", "url": info["url"],
            "domain": info["domain"], "name": dest.name,
            "path": str(dest), "sha256": sha.hexdigest(),
            "size_bytes": total, "warnings": info["warnings"],
            "signature_status": signature.get("status"),
            "scan_status": scan.get("status"), "threat": threat,
            "eicar": is_eicar, "status": status, "uninstall_cmd": None,
        }
        self._record(entry)
        result = {"status": status, "info": info, "path": str(dest),
                  "sha256": sha.hexdigest(), "size_bytes": total,
                  "signature": signature, "scan": scan, "threat": threat}
        if script_contents is not None:
            result["script_contents"] = script_contents
        if install and status == "downloaded":
            result["install"] = self.install_file(dest, confirmer=confirmer)
        return result

    # --------------------------------------------------------------- install
    def install_file(self, path, confirmer=None) -> dict:
        p = Path(path)
        if not p.is_file():
            return {"status": "not_found", "path": str(p)}
        entry = self._history_entry_for(p) or {}
        if entry.get("threat") or entry.get("status") == "blocked_threat":
            return {"status": "blocked_threat", "path": str(p)}
        suffix = p.suffix.lower()
        if suffix in SCRIPT_SUFFIXES:
            try:
                contents = p.read_text(encoding="utf-8",
                                       errors="ignore")[:4000]
            except OSError:
                contents = ""
            prompt = (
                "Script file hai - agent isko auto-run NAHI karega.\n"
                f"File: {p.name}\nContents:\n{contents}\n\n"
                "Khud run karna chahen to file kholkar dekhein. "
                "Timeout/OK dabane par bhi agent isko execute nahi karega.")
            self._ask(confirmer, prompt)  # shown for acknowledgement
            return {"status": "script_requires_manual_run", "path": str(p),
                    "script_contents": contents}
        signature = self.authenticode(p)
        scan = self.defender_scan(p)
        if scan.get("threat"):
            return {"status": "blocked_threat", "path": str(p), "scan": scan}
        prompt = (
            "Install approve karein?\n"
            f"File: {p.name}\n"
            f"Path: {p}\n"
            f"URL/Domain: {entry.get('url') or entry.get('domain') or '(local file)'}\n"
            f"SHA-256: {entry.get('sha256') or '(unknown)'}\n"
            f"Signature: {signature.get('status')}\n"
            f"Defender scan: {scan.get('status')}\n"
            f"Warnings: {'; '.join(entry.get('warnings') or []) or 'none'}"
            + ("" if signature.get("signed")
               else "\nWarning: file unsigned hai."))
        if not self._ask(confirmer, prompt):
            return {"status": "blocked_no_approval", "path": str(p)}
        code, out = self._run([str(p)], timeout=600)
        status = "installed" if code == 0 else "install_failed"
        self._record({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "action": "install", "path": str(p), "name": p.name,
            "url": entry.get("url"), "sha256": entry.get("sha256"),
            "signature_status": signature.get("status"),
            "scan_status": scan.get("status"), "status": status,
            "uninstall_cmd": entry.get("uninstall_cmd")})
        return {"status": status, "path": str(p), "output": str(out)[:500]}

    def install_via_winget(self, package_id: str, confirmer=None) -> dict:
        pkg = str(package_id or "").strip()
        if not pkg:
            return {"status": "no_package_id"}
        prompt = (f"winget install approve karein?\nPackage: {pkg}\n"
                  "Ye official winget source se download+install karega.")
        if not self._ask(confirmer, prompt):
            return {"status": "blocked_no_approval", "package": pkg}
        code, out = self._run(
            ["winget", "install", "--id", pkg, "--accept-package-agreements",
             "--accept-source-agreements"], timeout=600)
        status = "installed" if code == 0 else "install_failed"
        self._record({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "action": "install_winget", "name": pkg, "package_id": pkg,
            "status": status,
            "uninstall_cmd": ["winget", "uninstall", "--id", pkg]})
        return {"status": status, "package": pkg, "output": str(out)[:500]}

    def uninstall(self, name_or_path, confirmer=None) -> dict:
        target = str(name_or_path or "")
        entry = None
        for cand in reversed(self.history()):
            if cand.get("uninstall_cmd") and target in (
                    str(cand.get("name") or ""), str(cand.get("path") or ""),
                    str(cand.get("package_id") or "")):
                entry = cand
                break
        if entry is None:
            return {"status": "no_uninstall_cmd", "target": target}
        prompt = (f"Uninstall approve karein?\n{entry.get('name') or target}\n"
                  f"Command: {' '.join(entry['uninstall_cmd'])}")
        if not self._ask(confirmer, prompt):
            return {"status": "blocked_no_approval", "target": target}
        code, out = self._run(list(entry["uninstall_cmd"]), timeout=600)
        return {"status": "uninstalled" if code == 0 else "uninstall_failed",
                "target": target, "output": str(out)[:500]}

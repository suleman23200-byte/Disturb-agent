"""explorer.py - Phase-7 Web Explorer + Data Collector.

Explorer fetches public pages (stdlib only), always reporting the exact
source URL per fact, honouring robots.txt and a >=2s per-domain rate
limit, and PAUSING (never interacting) on login/OTP/CAPTCHA pages.
Collector deduplicates results and exports CSV / JSON / XLSX into
DesktopAgent_Exports. Fetch seams are injectable for tests.
"""
from __future__ import annotations

import csv
import html
import io
import json
import re
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from downloader import lookalike_warnings

_PAUSE_MARKERS = ("captcha", "verify you are human", "not a robot",
                  "one-time password", "enter otp", "verification code",
                  "sign in to continue", "login to continue")
_SKIP_TAGS = {"script", "style", "noscript"}


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip = 0
        self.text_parts: list[str] = []
        self.links: list[dict] = []
        self._link_href = None
        self._link_text: list[str] = []
        self.has_password_input = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "input" and str(a.get("type", "")).lower() == "password":
            self.has_password_input = True
        elif tag == "a" and a.get("href"):
            self._link_href = a["href"]
            self._link_text = []

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._link_href:
            txt = "".join(self._link_text).strip()
            if txt:
                self.links.append({"href": self._link_href, "text": txt[:200]})
            self._link_href = None
            self._link_text = []

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._skip:
            return
        if self._link_href is not None:
            self._link_text.append(data)
        if data.strip():
            self.text_parts.append(data.strip())


def _canonical(url: str) -> str:
    p = urllib.parse.urlparse(str(url or ""))
    host = (p.hostname or "").lower()
    path = p.path.rstrip("/") or "/"
    return f"{p.scheme.lower()}://{host}{path}" \
        + (f"?{p.query}" if p.query else "")


class WebExplorer:
    def __init__(self, confirmer=None, urlopen_func=None,
                 min_interval: float = 2.0, clock=None, sleeper=None):
        self.confirmer = confirmer
        self._urlopen = urlopen_func or urllib.request.urlopen
        self.min_interval = float(min_interval)
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._last_by_domain: dict[str, float] = {}
        self._robots_cache: dict[str, bool] = {}

    # ------------------------------------------------------------- fetching
    def _fetch(self, url: str, timeout: float = 12, retries: int = 2):
        last_exc = None
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "DesktopAgent/1.0"})
                with self._urlopen(req, timeout=timeout) as resp:
                    body = resp.read()
                    final = resp.geturl() if hasattr(resp, "geturl") else url
                    return body, final or url
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    self._sleeper(0.5 * (attempt + 1))
        raise last_exc  # type: ignore[misc]

    def _wait_domain(self, host: str) -> None:
        now = self._clock()
        last = self._last_by_domain.get(host)
        if last is not None:
            wait = self.min_interval - (now - last)
            if wait > 0:
                self._sleeper(wait)
                now = self._clock()
        self._last_by_domain[host] = now

    def _robots_ok(self, url: str, host: str, scheme: str) -> bool:
        if host in self._robots_cache:
            allowed_uri = url
            robots_url_host = host
        else:
            robots_url_host = host
        key = host
        if key not in self._robots_cache:
            allowed = True  # any robots fetch failure -> allow (public fetch)
            try:
                from urllib.robotparser import RobotFileParser
                body, _ = self._fetch(f"{scheme}://{host}/robots.txt",
                                      timeout=8, retries=0)
                parser = RobotFileParser()
                parser.parse(body.decode("utf-8", errors="ignore").splitlines())
                self._robots_cache[key] = parser
            except Exception:
                self._robots_cache[key] = None
        parser = self._robots_cache.get(key)
        if parser is None:
            return True
        try:
            return bool(parser.can_fetch("*", url))
        except Exception:
            return True

    def fetch(self, url: str) -> dict:
        raw = str(url or "").strip()
        if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
            raw = "https://" + raw
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        scheme = parsed.scheme.lower() or "https"
        warnings = []
        if scheme == "http":
            warnings.append("non-HTTPS URL")
        warnings.extend(lookalike_warnings(host))
        if not self._robots_ok(raw, host, scheme):
            return {"status": "blocked_robots", "url": raw,
                    "source_url": raw, "domain": host, "title": "",
                    "text": "", "links": [], "warnings": warnings,
                    "paused": True}
        self._wait_domain(host)
        try:
            body, final = self._fetch(raw)
        except Exception as exc:
            return {"status": "fetch_failed", "url": raw,
                    "source_url": raw, "domain": host, "title": "",
                    "text": "", "links": [], "warnings": warnings,
                    "error": str(exc), "paused": False}
        page = _PageParser()
        text_html = body.decode("utf-8", errors="ignore") \
            if isinstance(body, (bytes, bytearray)) else str(body)
        try:
            page.feed(text_html)
        except Exception:
            pass
        clean = re.sub(r"\s+", " ", " ".join(page.text_parts)).strip()
        low = (clean + " " + text_html.lower()).lower()
        paused = page.has_password_input or any(
            m in low for m in _PAUSE_MARKERS)
        if paused:
            warnings.append("login/OTP/CAPTCHA page - paused, "
                            "passwords never touched")
        return {"status": "paused_login_or_captcha" if paused else "ok",
                "url": final, "source_url": final, "domain": host,
                "title": page.title.strip(), "text": clean[:8000],
                "links": page.links[:50], "warnings": warnings,
                "paused": paused}

    def compare(self, urls) -> dict:
        facts = []
        for url in urls or []:
            r = self.fetch(url)
            facts.append({
                "source_url": r.get("source_url") or str(url),
                "url": r.get("source_url") or str(url),
                "title": r.get("title") or "",
                "snippet": (r.get("text") or "")[:300],
                "status": r.get("status"),
                "warnings": r.get("warnings") or [],
            })
        return {"facts": facts,
                "sources": [f["source_url"] for f in facts]}

    compare_sources = compare


def _write_xlsx(rows: list[dict], path: Path, headers: list[str]) -> None:
    """Minimal valid OOXML workbook (inline strings) - no openpyxl dep."""
    def col_name(idx: int) -> str:
        name = ""
        idx += 1
        while idx:
            idx, rem = divmod(idx - 1, 26)
            name = chr(65 + rem) + name
        return name

    def cell(ref, value):
        return (f'<c r="{ref}" t="inlineStr"><is><t>'
                f'{xml_escape(str(value))}</t></is></c>')

    sheet_rows = []
    all_rows = [headers] + [[str(r.get(h, "")) for h in headers] for r in rows]
    for ri, row in enumerate(all_rows, 1):
        cells = "".join(cell(f"{col_name(ci)}{ri}", v)
                        for ci, v in enumerate(row))
        sheet_rows.append(f'<row r="{ri}">{cells}</row>')
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
             '<worksheet xmlns="http://schemas.openxmlformats.org/'
             'spreadsheetml/2006/main"><sheetData>'
             + "".join(sheet_rows) + "</sheetData></worksheet>")
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<workbook xmlns="http://schemas.openxmlformats.org/'
                'spreadsheetml/2006/main" xmlns:r="http://schemas.'
                'openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Collector" sheetId="1" r:id="rId1"/>'
                '</sheets></workbook>')
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
        'content-types"><Default Extension="rels" ContentType="application/'
        'vnd.openxmlformats-package.relationships+xml"/><Default '
        'Extension="xml" ContentType="application/xml"/><Override '
        'PartName="/xl/workbook.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType='
        '"application/vnd.openxmlformats-officedocument.spreadsheetml.'
        'worksheet+xml"/></Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>')
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
               '<Relationships xmlns="http://schemas.openxmlformats.org/'
               'package/2006/relationships"><Relationship Id="rId1" '
               'Type="http://schemas.openxmlformats.org/officeDocument/'
               '2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
               '</Relationships>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


class DataCollector:
    def __init__(self, explorer=None, export_dir=None):
        self.explorer = explorer or WebExplorer()
        if export_dir:
            self.export_dir = Path(export_dir)
        else:
            try:
                import config_manager
                self.export_dir = config_manager.folder("DesktopAgent_Exports")
            except Exception:
                base = Path.home() / "AppData" / "Roaming" / "DesktopAgent"
                self.export_dir = base / "DesktopAgent_Exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)

    def collect(self, urls, fmt: str = "csv") -> dict:
        fmt = str(fmt or "csv").strip().lower()
        rows: list[dict] = []
        skipped: list[str] = []
        seen: set[str] = set()
        for url in urls or []:
            canon = _canonical(str(url))
            if canon in seen:
                continue
            seen.add(canon)
            r = self.explorer.fetch(str(url))
            if r.get("status") != "ok":
                skipped.append(str(url))
                continue
            rows.append({
                "source_url": r.get("source_url") or str(url),
                "title": r.get("title") or "",
                "domain": r.get("domain") or "",
                "text_snippet": (r.get("text") or "")[:500],
                "warnings": "; ".join(r.get("warnings") or []),
            })
        headers = ["source_url", "title", "domain", "text_snippet",
                   "warnings"]
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = self.export_dir / f"collect_{stamp}"
        paths: dict[str, str] = {}
        if fmt in ("csv", "all"):
            p = base.with_suffix(".csv")
            with open(p, "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=headers)
                writer.writeheader()
                for row in rows:
                    writer.writerow(row)
            paths["csv"] = str(p)
        if fmt in ("json", "all"):
            p = base.with_suffix(".json")
            p.write_text(json.dumps(rows, indent=2, ensure_ascii=False),
                         encoding="utf-8")
            paths["json"] = str(p)
        if fmt in ("xlsx", "all"):
            p = base.with_suffix(".xlsx")
            _write_xlsx(rows, p, headers)
            paths["xlsx"] = str(p)
        if not paths:
            return {"status": "unsupported_format", "format": fmt,
                    "rows": rows, "count": len(rows), "paths": {},
                    "skipped": skipped}
        return {"status": "ok", "format": fmt, "rows": rows,
                "count": len(rows), "paths": paths, "skipped": skipped}

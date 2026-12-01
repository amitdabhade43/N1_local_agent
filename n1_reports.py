"""Device-domain analysis and downloadable reports.

Domain here means the DNS suffix of a device's ``dnsName`` (``pc-01.corp.contoso.com`` is in
``corp.contoso.com``). The Windows Active Directory ``domain`` field is NOT part of the bulk
device list, so it cannot be counted without one extra API call per device.

Security notes (device names and DNS names are attacker-influenced data):
* CSV cells that a spreadsheet would execute (leading ``= + - @``) are neutralised.
* Reports live only in server memory, are bound to the chat session that created them, expire,
  and are size- and count-limited. A report id is a random token; nothing is read from disk.
"""
from __future__ import annotations

import csv
import io
import re
import secrets
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
MAX_REPORT_ROWS = 50_000
REPORT_HEADERS = ["Device ID", "Device name", "DNS name", "Domain", "Organization ID", "Organization", "Device class"]

PROMPT_DOMAIN_GUIDANCE = """
DOMAIN COUNTS AND REPORTS:
- For "how many devices are in <domain>" questions, call count_devices_by_domain. Never approximate a domain with contains/where filters: they match substrings (notcorp.contoso.com, corp.contoso.com.au) and give wrong numbers.
- "Domain" means the DNS suffix of the device's dnsName. The Windows Active Directory domain is not available in bulk, so say so if the user asks for it.
- If the tool returns needs_selection, show its message to the user exactly as written and wait. After the user chooses, call the tool again with choice=<number> (or scope=<domain>). Do not guess the choice.
- Set report=true only when the user asked for a report, export or file. The user then downloads it from the report card. Emailing reports and scheduled reports are NOT supported: say so plainly instead of pretending.
"""


# --------------------------------------------------------------------------- domains
def normalize_domain(text: object) -> str | None:
    """Lower-case a user-supplied domain; None when it is not a plausible DNS name."""
    value = str(text or "").strip().lower()
    if re.search(r"[\s\x00-\x1f\x7f]", value):  # never silently keep part of a multi-line/odd value
        return None
    value = re.sub(r"^[a-z][a-z0-9+.\-]*://", "", value)
    value = re.split(r"[/?#]", value, maxsplit=1)[0].lstrip("*.").strip(".")
    if not value or len(value) > 253:
        return None
    labels = value.split(".")
    if len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels):
        return None
    return value


def device_domain(dns_name: object) -> str | None:
    """The DNS domain of a device (everything after the host label), or None."""
    labels = str(dns_name or "").strip().lower().rstrip(".").split(".")
    if len(labels) < 3 or not all(_LABEL.fullmatch(label) for label in labels):
        return None
    return ".".join(labels[1:])


def analyse(rows: list[dict], target: str) -> tuple[Counter, int, Counter]:
    """Per-domain counts under ``target`` (exact or any subdomain), the number of devices
    without a DNS domain, and the per-domain counts of the whole fleet (for suggestions)."""
    under: Counter = Counter()
    fleet: Counter = Counter()
    without = 0
    for row in rows:
        domain = device_domain(row.get("dnsName"))
        if domain is None:
            without += 1
            continue
        fleet[domain] += 1
        if domain == target or domain.endswith("." + target):
            under[domain] += 1
    return under, without, fleet


def build_options(target: str, under: Counter) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    if under.get(target):
        options.append({"scope": "exact", "domain": target, "devices": under[target],
                        "label": f"{target} only (devices directly in this domain)"})
    subdomains = sorted(domain for domain in under if domain != target)
    for domain in subdomains:
        options.append({"scope": domain, "domain": domain, "devices": under[domain], "label": domain})
    if subdomains:
        options.append({"scope": "with_subdomains", "domain": target, "devices": sum(under.values()),
                        "label": f"Everything under {target}, including all subdomains"})
    for number, option in enumerate(options, 1):
        option["number"] = number
    return options


def suggestions(target: str, fleet: Counter) -> list[dict[str, Any]]:
    """Fleet domains sharing the registrable label (e.g. 'contoso') with the typed domain."""
    stem = target.split(".")[-2]
    found = [(domain, count) for domain, count in fleet.items() if stem in domain.split(".")]
    found.sort(key=lambda item: (-item[1], item[0]))
    options = [{"scope": domain, "domain": domain, "devices": count, "label": domain}
               for domain, count in found[:8]]
    for number, option in enumerate(options, 1):
        option["number"] = number
    return options


def options_message(intro: str, options: list[dict[str, Any]]) -> str:
    lines = [f"{o['number']}. {o['label']} - {o['devices']} device(s)" for o in options]
    return (intro + "\n" + "\n".join(lines) +
            "\nReply with the option number or the domain name. No count or report has been finalised yet.")


# --------------------------------------------------------------------------- CSV
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def csv_cell(value: Any) -> Any:
    """Make a value safe to open in a spreadsheet (OWASP 'CSV injection')."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return value
    text = str(value).replace("\x00", "")
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def build_csv(rows: list[list[Any]], headers: list[str] = REPORT_HEADERS) -> bytes:
    if len(rows) > MAX_REPORT_ROWS:
        raise ValueError(f"A report may contain at most {MAX_REPORT_ROWS} rows; narrow the scope.")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([csv_cell(value) for value in row])
    return buffer.getvalue().encode("utf-8-sig")  # BOM so Excel reads UTF-8 correctly


def safe_filename(domain: str, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M")
    return f"devices-{re.sub(r'[^a-z0-9.-]', '-', domain.lower())[:80]}-{stamp}.csv"


# --------------------------------------------------------------------------- store
class ReportStore(dict):
    """In-memory, session-bound, expiring report files. Per process: run a single worker."""

    def __init__(self, ttl_seconds: float = 3600, max_reports: int = 50,
                 max_per_session: int = 10, max_bytes: int = 5_000_000) -> None:
        super().__init__()
        self.ttl_seconds, self.max_reports = ttl_seconds, max_reports
        self.max_per_session, self.max_bytes = max_per_session, max_bytes
        self.lock = threading.RLock()

    def _purge(self) -> None:
        now = time.time()
        for key in [k for k, v in self.items() if now > v["expires_at"]]:
            self.pop(key, None)

    def add(self, session_id: str, filename: str, content: bytes, rows: int,
            media_type: str = "text/csv; charset=utf-8") -> dict[str, Any]:
        with self.lock:
            self._purge()
            if len(content) > self.max_bytes:
                raise ValueError("The report is too large to generate; narrow the scope.")
            if len(self) >= self.max_reports or \
                    sum(1 for v in self.values() if v["session_id"] == session_id) >= self.max_per_session:
                raise ValueError("Too many reports are waiting for download; download or wait for one to expire.")
            report_id = secrets.token_urlsafe(24)
            self[report_id] = {"report_id": report_id, "session_id": session_id, "filename": filename,
                               "content": content, "media_type": media_type, "rows": rows,
                               "size_bytes": len(content), "expires_at": time.time() + self.ttl_seconds}
            return self.public(self[report_id])

    def get_for_session(self, report_id: str, session_id: str | None) -> dict[str, Any] | None:
        with self.lock:
            self._purge()
            entry = self.get(report_id)
            if entry is None or session_id is None or entry["session_id"] != session_id:
                return None
            return entry

    @staticmethod
    def public(entry: dict[str, Any]) -> dict[str, Any]:
        return {"report_id": entry["report_id"], "filename": entry["filename"], "rows": entry["rows"],
                "size_bytes": entry["size_bytes"],
                "expires_in_seconds": max(0, int(entry["expires_at"] - time.time()))}


REPORTS = ReportStore()

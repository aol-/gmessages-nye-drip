#!/usr/bin/env python3
"""gmessages-nye-drip — Personalized Google Messages for Web festive drip sender.

Imports Google Contacts (CSV or vCard .vcf), filters out shortcodes, toll-free,
and service/business numbers, provides a local localhost web curator UI, builds a
jittered anti-spam 1-hour schedule with personalized first-name variations, and
delivers messages through a persistent paired Google Messages for Web Chrome
profile using Playwright.

License: GPL-3.0-or-later
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime
import hashlib
import html
import io
import json
import os
import quopri
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

__version__ = "1.1.0"

APP_NAME = "gmessages-nye-drip"
MESSAGES_WEB_URL = "https://messages.google.com/web/conversations"
MESSAGES_NEW_URL = "https://messages.google.com/web/conversations/new"
STANDARD_LINUX_CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RECIPIENT_FIELDS = [
    "enabled",
    "phone_e164",
    "first_name",
    "full_name",
    "phone_label",
    "tier",
    "reason",
    "custom_message",
]

HONORIFIC_RE = re.compile(
    r"^(?:dr|mr|mrs|ms|miss|mx|prof|professor|rev|reverend|hon|sgt|capt|captain|lt|col|gen)\.?\s+",
    re.IGNORECASE,
)

PAREN_TAG_RE = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]\s*")

BUSINESS_KEYWORDS = (
    "pharmacy",
    "dental",
    "dentist",
    "clinic",
    "hospital",
    "doctor",
    "urgent care",
    "medical",
    "pediatric",
    "optometry",
    "chiropractic",
    "veterinary",
    "vet clinic",
    "support",
    "customer service",
    "helpdesk",
    "delivery",
    "bank",
    "credit union",
    "landlord",
    "property management",
    "leasing",
    "spam",
    "scam",
    "do not text",
    "do not call",
    "voicemail",
    "office",
    "insurance",
    "airline",
    "hotel",
    "plumbing",
    "electric",
    "repair",
    "motors",
    "auto body",
    "alert",
    "alerts",
    "noreply",
    "no-reply",
    "verification",
    "dispatch",
    "billing",
    "reception",
    "appointment",
    "appointments",
    "rx",
    "service",
)

BUSINESS_KEYWORD_PATTERNS = [
    re.compile(r"\b" + re.escape(kw) + r"\b", re.IGNORECASE)
    for kw in BUSINESS_KEYWORDS
]

TOLL_FREE_NANP_PREFIXES = (
    "+1800",
    "+1888",
    "+1877",
    "+1866",
    "+1855",
    "+1844",
    "+1833",
    "+1900",
)

NANP_N11_RE = re.compile(r"^\+1[2-9]11\d*$")

SKIP_PHONE_LABELS = ("fax", "pager", "telex", "tty", "tdd", "car")
MOBILE_PHONE_LABELS = ("mobile", "cell", "iphone", "wireless", "android", "sms")
MAIN_PHONE_LABELS = ("main", "pref", "personal", "voice", "primary")
HOME_PHONE_LABELS = ("home",)
WORK_PHONE_LABELS = ("work", "company", "business", "office")


@dataclasses.dataclass
class RawContact:
    first_name: str = ""
    middle_name: str = ""
    last_name: str = ""
    full_name: str = ""
    nickname: str = ""
    org_name: str = ""
    phones: list[tuple[str, str]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Recipient:
    enabled: bool
    phone_e164: str
    first_name: str
    full_name: str
    phone_label: str
    tier: str = "general"
    reason: str = "ok"
    custom_message: str = ""

    def to_row(self) -> dict[str, str]:
        return {
            "enabled": "true" if self.enabled else "false",
            "phone_e164": self.phone_e164,
            "first_name": self.first_name,
            "full_name": self.full_name,
            "phone_label": self.phone_label,
            "tier": self.tier if self.tier in ("general", "close") else "general",
            "reason": self.reason or "ok",
            "custom_message": self.custom_message or "",
        }

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "Recipient":
        enabled_raw = str(row.get("enabled", "")).strip().lower()
        enabled = enabled_raw in ("1", "true", "yes", "y", "on")
        tier_raw = str(row.get("tier", "general")).strip().lower()
        tier = tier_raw if tier_raw in ("general", "close") else "general"
        return cls(
            enabled=enabled,
            phone_e164=str(row.get("phone_e164", "")).strip(),
            first_name=str(row.get("first_name", "")).strip(),
            full_name=str(row.get("full_name", "")).strip(),
            phone_label=str(row.get("phone_label", "")).strip(),
            tier=tier,
            reason=str(row.get("reason", "ok")).strip() or "ok",
            custom_message=str(row.get("custom_message", "")).strip(),
        )


@dataclasses.dataclass
class ScheduledSend:
    index: int
    scheduled_at: datetime.datetime
    recipient: Recipient
    message: str


@dataclasses.dataclass
class SendResult:
    status: str  # sent | dry_run_ok | skipped_existing_draft | skipped_already_greeted | uncertain_sent | failed
    detail: str = ""


COMPLETED_LEDGER_STATUSES = frozenset({"sent", "skipped_already_greeted"})
NO_RETRY_LEDGER_STATUSES = frozenset({"sent", "skipped_already_greeted", "in_flight", "uncertain_sent"})
AMBIGUOUS_LEDGER_STATUSES = frozenset({"in_flight", "uncertain_sent"})
LEDGER_STATUS_PRECEDENCE = {
    "sent": 5,
    "skipped_already_greeted": 4,
    "uncertain_sent": 3,
    "in_flight": 2,
    "skipped_existing_draft": 1,
    "failed": 0,
}
ALLOWED_TEMPLATE_PLACEHOLDERS = frozenset({"first_name", "year"})


# ---------------------------------------------------------------------------
# Path & Directory Helpers
# ---------------------------------------------------------------------------


def default_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / APP_NAME


def default_data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / APP_NAME


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def script_dir() -> Path:
    return Path(__file__).resolve().parent


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_templates(config_dir: Path, create_if_missing: bool = True) -> dict[str, Any]:
    user_templates = config_dir / "templates.json"
    default_templates = script_dir() / "templates.default.json"
    if user_templates.exists():
        return json.loads(user_templates.read_text(encoding="utf-8"))
    if default_templates.exists():
        data = json.loads(default_templates.read_text(encoding="utf-8"))
        if create_if_missing:
            try:
                ensure_private_dir(config_dir)
                atomic_write_text(user_templates, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return data
    # Minimal fallback if launched standalone without templates.default.json
    return {
        "close": ["Happy New Year, {first_name}! 🎉 Wishing you the absolute best in {year}!"],
        "general": ["Happy New Year, {first_name}! 🎉 Wishing you a great {year}!"],
        "no_name": ["Happy New Year! 🎉 Wishing you an awesome {year}!"],
    }


def load_recipients_csv(path: Path) -> list[Recipient]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    recipients: list[Recipient] = []
    for row in reader:
        if not row or not any(str(v or "").strip() for v in row.values()):
            continue
        rec = Recipient.from_row(row)
        if rec.phone_e164:
            recipients.append(rec)
    return recipients


def save_recipients_csv(path: Path, recipients: Sequence[Recipient]) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=RECIPIENT_FIELDS, lineterminator="\n")
    writer.writeheader()
    for rec in recipients:
        writer.writerow(rec.to_row())
    atomic_write_text(path, buf.getvalue(), mode=0o600)


# ---------------------------------------------------------------------------
# Phone Normalization, Name Sanitization & Safety Filtering
# ---------------------------------------------------------------------------


def label_priority(label: str) -> int:
    norm = (label or "").strip().lower()
    if any(tok in norm for tok in SKIP_PHONE_LABELS):
        return -1
    if any(tok in norm for tok in MOBILE_PHONE_LABELS):
        return 100
    if any(tok in norm for tok in MAIN_PHONE_LABELS):
        return 70
    if any(tok in norm for tok in HOME_PHONE_LABELS):
        return 40
    if any(tok in norm for tok in WORK_PHONE_LABELS):
        return 20
    return 50


def normalize_phone(raw: str, country_code: str = "+1") -> tuple[str, bool]:
    """Normalize a phone string to E.164. Returns (normalized, is_valid_length)."""
    s = (raw or "").strip()
    if not s:
        return "", False
    if s.lower().startswith("tel:"):
        s = s[4:].strip()
    # Strip extension suffixes like "ext 123", "x45", ";ext=12"
    s = re.split(r"(?:ext\.?|extension|;\s*ext=|\bx)\s*\d+", s, maxsplit=1, flags=re.IGNORECASE)[0].strip()

    has_plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        return "", False

    cc_digits = re.sub(r"\D", "", country_code) or "1"

    if not has_plus and digits.startswith("00") and len(digits) > 10:
        has_plus = True
        digits = digits[2:]

    if has_plus:
        e164 = f"+{digits}"
        is_valid = 10 <= len(digits) <= 15
        return e164, is_valid

    if cc_digits == "1":
        if len(digits) == 10:
            return f"+1{digits}", True
        if len(digits) == 11 and digits.startswith("1"):
            return f"+{digits}", True
        if len(digits) < 10 or len(digits) > 15:
            return digits, False
        return f"+{digits}", True

    # Non-NANP default country code
    trimmed = digits.lstrip("0") if len(digits) > 7 and digits.startswith("0") else digits
    combined = f"{cc_digits}{trimmed}" if not trimmed.startswith(cc_digits) else trimmed
    is_valid = 10 <= len(combined) <= 15
    return (f"+{combined}" if is_valid else digits), is_valid


def _smart_title_token(token: str) -> str:
    if not token:
        return ""
    if not (token.isupper() or token.islower()):
        return token
    # Handle hyphenated and apostrophe names (Jean-Luc, O'Connor)
    parts = re.split(r"([-'])", token)
    out: list[str] = []
    for p in parts:
        if p in ("-", "'"):
            out.append(p)
        elif p:
            out.append(p[0].upper() + p[1:].lower())
    return "".join(out)


def sanitize_first_name(
    raw_first: str,
    full_name: str,
    nickname: str = "",
    prefer_nickname: bool = False,
) -> str:
    candidates: list[str] = []
    if prefer_nickname and nickname.strip():
        candidates.append(nickname.strip())
    if raw_first.strip():
        candidates.append(raw_first.strip())
    if full_name.strip():
        candidates.append(full_name.strip())

    for cand in candidates:
        cleaned = PAREN_TAG_RE.sub(" ", cand).strip()
        cleaned = HONORIFIC_RE.sub("", cleaned).strip()
        # Strip leading/trailing non-letter symbols (emojis, quotes, bullets)
        cleaned = re.sub(r"^[^\w]+|[^\w]+$", "", cleaned, flags=re.UNICODE).strip()
        if not cleaned or "@" in cleaned:
            continue
        # Take first word if full_name was used
        first_tok = cleaned.split()[0]
        first_tok = re.sub(r"^[^A-Za-zÀ-ÖØ-öø-ÿ]+|[^A-Za-zÀ-ÖØ-öø-ÿ]+$", "", first_tok)
        if not first_tok or any(ch.isdigit() for ch in first_tok):
            continue
        if len(first_tok) == 1 and first_tok.isalpha():
            # Single initial like "J" isn't great for "Happy New Year, J!"
            continue
        return _smart_title_token(first_tok)
    return ""


def sanitize_display_name(raw: str) -> str:
    s = re.sub(r"\s+", " ", (raw or "").strip())
    if s and len(s) > 2 and s.isupper():
        return " ".join(_smart_title_token(tok) for tok in s.split())
    return s


def evaluate_contact_safety(
    phone_e164: str,
    is_valid_phone: bool,
    full_name: str,
    first_name: str,
    org_name: str = "",
) -> tuple[bool, str]:
    """Return (enabled_default, reason)."""
    if not is_valid_phone or not phone_e164.startswith("+"):
        return False, "shortcode_or_invalid"

    digits_only = phone_e164[1:]
    if len(digits_only) < 10 or len(digits_only) > 15:
        return False, "shortcode_or_invalid"

    if any(phone_e164.startswith(pref) for pref in TOLL_FREE_NANP_PREFIXES):
        return False, "toll_free_or_service"
    if NANP_N11_RE.match(phone_e164):
        return False, "toll_free_or_service"

    name_probe = (full_name or "").strip()
    if not name_probe and not first_name:
        return False, "missing_name"
    # Check if display name is just a phone number or email
    if name_probe and ("@" in name_probe or not re.search(r"[A-Za-zÀ-ÖØ-öø-ÿ]", name_probe)):
        return False, "missing_name"

    for pat in BUSINESS_KEYWORD_PATTERNS:
        if pat.search(name_probe):
            return False, "business_keyword"

    # If the contact name is identical to organization name and has multiple words
    # or looks purely corporate (LLC, Inc, Corp)
    if re.search(r"\b(?:llc|inc|corp|ltd|co\.|clinic|pharmacy|dental)\b", name_probe, re.IGNORECASE):
        return False, "business_keyword"
    if org_name.strip() and name_probe.lower() == org_name.strip().lower():
        for pat in BUSINESS_KEYWORD_PATTERNS:
            if pat.search(org_name):
                return False, "business_keyword"

    return True, "ok"


# ---------------------------------------------------------------------------
# Contact Parsers (Google CSV, Outlook CSV, vCard 2.1/3.0/4.0)
# ---------------------------------------------------------------------------


def _split_multi_phone_value(val: str) -> list[str]:
    if not val:
        return []
    # Google Contacts CSV uses " ::: " when multiple values share one column
    return [part.strip() for part in val.split(":::") if part.strip()]


def parse_csv_contacts(text: str) -> list[RawContact]:
    clean_text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(clean_text))
    if not reader.fieldnames:
        return []

    fieldnames = list(reader.fieldnames)
    # Identify Google Contacts CSV "Phone N - Value" / "Phone N - Label|Type" pairs
    phone_slots: list[tuple[str | None, str]] = []
    for col in fieldnames:
        m = re.match(r"^Phone\s+(\d+)\s*-\s*Value$", col.strip(), re.IGNORECASE)
        if m:
            idx = m.group(1)
            label_col = None
            for cand in (f"Phone {idx} - Label", f"Phone {idx} - Type"):
                if cand in fieldnames:
                    label_col = cand
                    break
            phone_slots.append((label_col, col))

    # Outlook CSV fallback columns
    outlook_phone_cols = [
        ("Mobile", "Mobile Phone"),
        ("Main", "Primary Phone"),
        ("Home", "Home Phone"),
        ("Home", "Home Phone 2"),
        ("Work", "Business Phone"),
        ("Work", "Business Phone 2"),
        ("Other", "Other Phone"),
        ("Fax", "Business Fax"),
        ("Fax", "Home Fax"),
        ("Pager", "Pager"),
    ]

    contacts: list[RawContact] = []
    for row in reader:
        if not row or not any(str(v or "").strip() for v in row.values()):
            continue

        first = (row.get("First Name") or row.get("Given Name") or "").strip()
        middle = (row.get("Middle Name") or row.get("Additional Name") or "").strip()
        last = (row.get("Last Name") or row.get("Family Name") or "").strip()
        nickname = (row.get("Nickname") or "").strip()
        org = (row.get("Organization Name") or row.get("Organization 1 - Name") or row.get("Company") or "").strip()

        full = (row.get("Name") or row.get("Display Name") or "").strip()
        if not full:
            parts = [p for p in (first, middle, last) if p]
            full = " ".join(parts)
        if not full and org:
            full = org

        phones: list[tuple[str, str]] = []
        if phone_slots:
            for label_col, val_col in phone_slots:
                lbl = (row.get(label_col) or "").strip() if label_col else ""
                for num in _split_multi_phone_value((row.get(val_col) or "").strip()):
                    phones.append((lbl, num))
        else:
            for lbl, col in outlook_phone_cols:
                val = (row.get(col) or "").strip()
                if val:
                    for num in _split_multi_phone_value(val):
                        phones.append((lbl, num))

        # Generic fallback column names if neither Google nor Outlook header matched
        if not phones:
            for col in fieldnames:
                cl = col.lower()
                if "phone" in cl or "mobile" in cl or "cell" in cl:
                    val = (row.get(col) or "").strip()
                    if val:
                        for num in _split_multi_phone_value(val):
                            phones.append((col, num))

        if phones:
            contacts.append(
                RawContact(
                    first_name=first,
                    middle_name=middle,
                    last_name=last,
                    full_name=full,
                    nickname=nickname,
                    org_name=org,
                    phones=phones,
                )
            )
    return contacts


def _unfold_vcard_lines(text: str) -> list[str]:
    raw_lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded: list[str] = []
    for line in raw_lines:
        if not unfolded:
            unfolded.append(line)
            continue
        # RFC 2426 / 6350 folding (leading space or tab)
        if line.startswith((" ", "\t")):
            unfolded[-1] += line[1:]
        # vCard 2.1 QUOTED-PRINTABLE soft line break ending in '='
        elif "QUOTED-PRINTABLE" in unfolded[-1].upper() and unfolded[-1].endswith("="):
            unfolded[-1] = unfolded[-1][:-1] + line
        else:
            unfolded.append(line)
    return unfolded


def _unescape_vcard_value(val: str) -> str:
    return (
        val.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def _decode_vcard_value(val: str, params: list[str]) -> str:
    is_qp = False
    charset = "utf-8"
    for p in params:
        up = p.upper()
        if "QUOTED-PRINTABLE" in up:
            is_qp = True
        if up.startswith("CHARSET="):
            charset = p.split("=", 1)[1].strip().strip('"') or "utf-8"
    if is_qp:
        try:
            decoded = quopri.decodestring(val.encode("ascii", errors="ignore")).decode(charset, errors="replace")
            return _unescape_vcard_value(decoded)
        except Exception:
            pass
    return _unescape_vcard_value(val)


def parse_vcard_contacts(text: str) -> list[RawContact]:
    lines = _unfold_vcard_lines(text)
    contacts: list[RawContact] = []
    current: RawContact | None = None

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VCARD":
            current = RawContact()
            continue
        if upper == "END:VCARD":
            if current is not None and current.phones:
                if not current.full_name:
                    parts = [p for p in (current.first_name, current.middle_name, current.last_name) if p]
                    current.full_name = " ".join(parts) or current.org_name
                contacts.append(current)
            current = None
            continue
        if current is None or ":" not in line:
            continue

        header, value = line.split(":", 1)
        parts = header.split(";")
        prop_raw = parts[0].strip()
        # Strip Apple vCard grouping prefix like item1.TEL
        prop = prop_raw.split(".")[-1].upper()
        params = parts[1:]

        if prop == "FN":
            current.full_name = _decode_vcard_value(value, params).strip()
        elif prop == "N":
            # N:Last;First;Middle;Prefix;Suffix
            decoded_parts = [_decode_vcard_value(seg, params).strip() for seg in value.split(";")]
            if len(decoded_parts) >= 1 and decoded_parts[0] and not current.last_name:
                current.last_name = decoded_parts[0]
            if len(decoded_parts) >= 2 and decoded_parts[1] and not current.first_name:
                current.first_name = decoded_parts[1]
            if len(decoded_parts) >= 3 and decoded_parts[2] and not current.middle_name:
                current.middle_name = decoded_parts[2]
        elif prop == "NICKNAME":
            current.nickname = _decode_vcard_value(value, params).strip()
        elif prop == "ORG":
            org_parts = [p.strip() for p in _decode_vcard_value(value, params).split(";") if p.strip()]
            current.org_name = " ".join(org_parts)
        elif prop == "TEL":
            type_labels: list[str] = []
            for p in params:
                if "=" in p:
                    k, v = p.split("=", 1)
                    if k.strip().upper() == "TYPE":
                        type_labels.extend(tok.strip() for tok in v.strip('"').split(",") if tok.strip())
                else:
                    # vCard 2.1 bare type token e.g. TEL;CELL;PREF:...
                    tok = p.strip()
                    if tok and tok.upper() not in ("VOICE", "VALUE"):
                        type_labels.append(tok)
            label = ",".join(type_labels) if type_labels else "Other"
            phone_val = _decode_vcard_value(value, params).strip()
            if phone_val:
                current.phones.append((label, phone_val))

    return contacts


def parse_contacts_file(path: Path) -> list[RawContact]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    suffix = path.suffix.lower()
    if suffix in (".vcf", ".vcard") or "BEGIN:VCARD" in text[:4096].upper():
        return parse_vcard_contacts(text)
    return parse_csv_contacts(text)


def select_best_phone(
    phones: Sequence[tuple[str, str]],
    country_code: str = "+1",
) -> tuple[str, str, bool] | None:
    """Choose best phone candidate (preferring Mobile/Cell, skipping Fax/Pager).
    Returns (normalized_phone, label, is_valid_length) or None if all are fax/empty.
    """
    scored: list[tuple[int, int, str, str, bool]] = []
    for idx, (label, raw_val) in enumerate(phones):
        prio = label_priority(label)
        if prio < 0:
            continue
        norm, is_valid = normalize_phone(raw_val, country_code=country_code)
        if not norm:
            continue
        valid_bonus = 1000 if is_valid else 0
        # Prefer higher valid_bonus + prio, preserve original order on tie
        scored.append((valid_bonus + prio, -idx, norm, label or "Other", is_valid))
    if not scored:
        return None
    scored.sort(reverse=True)
    _, _, best_norm, best_label, best_valid = scored[0]
    return best_norm, best_label, best_valid


def canonicalize_phone_key(phone: str, country_code: str = "+1") -> str:
    """Return a canonical E.164 deduplication key when valid, else stripped raw value."""
    raw = (phone or "").strip()
    if not raw:
        return ""
    norm, is_valid = normalize_phone(raw, country_code=country_code)
    if is_valid and norm:
        return norm
    return norm or raw


def deduplicate_recipients(
    recipients: Sequence[Recipient],
    country_code: str = "+1",
) -> tuple[list[Recipient], list[tuple[str, int]]]:
    """Deduplicate Recipients by canonical phone key so a contact can never be scheduled twice.

    Returns (unique_recipients, [(canonical_phone, duplicate_row_count), ...]).
    """
    by_key: dict[str, Recipient] = {}
    counts: dict[str, int] = {}
    order: list[str] = []

    for rec in recipients:
        key = canonicalize_phone_key(rec.phone_e164, country_code=country_code)
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        if key not in by_key:
            copied = dataclasses.replace(rec, phone_e164=key)
            by_key[key] = copied
            order.append(key)
        else:
            prev = by_key[key]
            # Preserve enabled if either row was enabled; enrich missing fields
            if rec.enabled and not prev.enabled:
                prev.enabled = True
                if prev.reason != "ok" and rec.reason == "ok":
                    prev.reason = "ok"
            if not prev.full_name and rec.full_name:
                prev.full_name = rec.full_name
            if not prev.first_name and rec.first_name:
                prev.first_name = rec.first_name
            if not prev.custom_message and rec.custom_message:
                prev.custom_message = rec.custom_message
            if prev.tier != "close" and rec.tier == "close":
                prev.tier = "close"
            if label_priority(rec.phone_label) > label_priority(prev.phone_label):
                prev.phone_label = rec.phone_label

    dupes = [(k, c) for k, c in counts.items() if c > 1]
    return [by_key[k] for k in order], dupes


def convert_raw_contacts(
    raw_contacts: Sequence[RawContact],
    country_code: str = "+1",
    prefer_nickname: bool = False,
    existing_recipients: Sequence[Recipient] | None = None,
) -> list[Recipient]:
    """Convert raw contacts to deduplicated Recipients, preserving existing user edits on merge."""
    by_phone: dict[str, Recipient] = {}
    existing_keys: set[str] = set()
    if existing_recipients:
        deduped_existing, _ = deduplicate_recipients(existing_recipients, country_code=country_code)
        for rec in deduped_existing:
            if rec.phone_e164:
                by_phone[rec.phone_e164] = rec
                existing_keys.add(rec.phone_e164)

    for raw in raw_contacts:
        picked = select_best_phone(raw.phones, country_code=country_code)
        if picked is None:
            continue
        phone_e164, phone_label, is_valid = picked
        phone_key = canonicalize_phone_key(phone_e164, country_code=country_code)

        full_name = sanitize_display_name(raw.full_name)
        first_name = sanitize_first_name(
            raw_first=raw.first_name,
            full_name=full_name,
            nickname=raw.nickname,
            prefer_nickname=prefer_nickname,
        )
        enabled, reason = evaluate_contact_safety(
            phone_e164=phone_key,
            is_valid_phone=is_valid,
            full_name=full_name,
            first_name=first_name,
            org_name=raw.org_name,
        )

        if phone_key in by_phone:
            prev = by_phone[phone_key]
            # Keep user's existing enabled/tier/custom_message/first_name edits;
            # fill in missing metadata if new record is richer.
            if not prev.full_name and full_name:
                prev.full_name = full_name
            if not prev.first_name and first_name:
                prev.first_name = first_name
            if label_priority(phone_label) > label_priority(prev.phone_label):
                prev.phone_label = phone_label
            # Within the same fresh import batch (not pre-existing curated CSV),
            # upgrade a nameless placeholder if a named duplicate appears later.
            if phone_key not in existing_keys and prev.reason == "missing_name" and enabled:
                prev.enabled = True
                prev.reason = reason
            continue

        by_phone[phone_key] = Recipient(
            enabled=enabled,
            phone_e164=phone_key,
            first_name=first_name,
            full_name=full_name,
            phone_label=phone_label,
            tier="general",
            reason=reason,
            custom_message="",
        )

    recipients = list(by_phone.values())
    recipients.sort(key=lambda r: (not r.enabled, (r.full_name or r.phone_e164).lower(), r.phone_e164))
    return recipients


# ---------------------------------------------------------------------------
# Festive Message Engine & Deterministic Anti-Spam Variation
# ---------------------------------------------------------------------------


def default_target_year(now: datetime.datetime | None = None) -> int:
    dt = now or datetime.datetime.now().astimezone()
    if dt.month == 1:
        return dt.year
    return dt.year + 1


def _attach_target_local_tz(
    naive_dt: datetime.datetime,
    fallback_tz: datetime.tzinfo | None = None,
) -> datetime.datetime:
    """Attach timezone rules evaluated at naive_dt's target date (DST-safe).

    Avoids capturing today's fixed UTC offset when scheduling across a DST boundary.
    """
    if fallback_tz is not None:
        return naive_dt.replace(tzinfo=fallback_tz)
    return naive_dt.astimezone()


def default_start_time(now: datetime.datetime | None = None) -> datetime.datetime:
    if now is None:
        dt = datetime.datetime.now().astimezone()
        year = default_target_year(dt)
        return _attach_target_local_tz(datetime.datetime(year, 1, 1, 0, 5, 0))
    year = default_target_year(now)
    naive = datetime.datetime(year, 1, 1, 0, 5, 0)
    if now.tzinfo is None:
        return _attach_target_local_tz(naive)
    # Fixed-offset datetime.timezone obtained from datetime.now().astimezone() reflects only
    # today's DST state (e.g. summer EDT -04:00). If it matches the host local offset at `now`
    # and is not explicit UTC, evaluate OS local TZ rules at Jan 1 instead of stamping today's offset.
    if (
        isinstance(now.tzinfo, datetime.timezone)
        and now.tzinfo != datetime.timezone.utc
        and now.utcoffset() == now.astimezone().utcoffset()
    ):
        return _attach_target_local_tz(naive)
    # Dynamic ZoneInfo (evaluated at Jan 1 automatically) or explicit UTC / custom fixed offset
    return naive.replace(tzinfo=now.tzinfo)


def parse_local_datetime(value: str, fallback_tz: datetime.tzinfo | None = None) -> datetime.datetime:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Timestamp cannot be empty")
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    cleaned = cleaned.replace(" ", "T", 1)
    dt = datetime.datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return _attach_target_local_tz(dt, fallback_tz=fallback_tz)
    return dt


def build_template_deck(templates: dict[str, Any], tier: str) -> list[str]:
    """Build an expanded deduplicated deck of natural festive templates for a tier."""
    base = list(templates.get(tier, []))
    comb = templates.get("combinatorial") or {}
    emojis = list(comb.get("emojis") or ["🎉", "🥂", "✨", "🎆"])

    if tier == "close":
        openers = list(comb.get("close_openers") or [])
        middles = list(comb.get("close_middles") or [])
    elif tier == "general":
        openers = list(comb.get("general_openers") or [])
        middles = list(comb.get("general_middles") or [])
    else:
        openers = []
        middles = []

    expanded: list[str] = []
    seen: set[str] = set()
    for t in base:
        if t not in seen:
            seen.add(t)
            expanded.append(t)

    # Add combinatorial opener + emoji + middle variants for large contact lists (50-120+)
    combo_idx = 0
    for op in openers:
        for mid in middles:
            em = emojis[combo_idx % len(emojis)]
            combo_idx += 1
            variant = f"{op} {em} {mid}"
            if variant not in seen:
                seen.add(variant)
                expanded.append(variant)

    return expanded or ["Happy New Year, {first_name}! 🎉 Wishing you a great {year}!"]


def _format_template(template: str, first_name: str, year: int) -> str:
    rendered = template.replace("{first_name}", first_name).replace("{year}", str(year))
    return re.sub(r"\s{2,}", " ", rendered).strip()


def assign_messages(
    recipients: Sequence[Recipient],
    templates: dict[str, Any],
    year: int,
    seed: int = 2027,
) -> dict[str, str]:
    """Deterministically assign varied, personalized messages to recipients.

    Uses shuffled round-robin decks per tier so across 50-120 recipients,
    practically every person receives a unique message text.
    """
    decks: dict[str, list[str]] = {}
    cursors: dict[str, int] = {}
    for tier in ("close", "general", "no_name"):
        deck = build_template_deck(templates, tier)
        rng = random.Random(f"deck:{year}:{seed}:{tier}")
        rng.shuffle(deck)
        decks[tier] = deck
        cursors[tier] = 0

    # Sort deterministically by salted hash of phone so adding/removing one contact
    # doesn't scramble everything while keeping assignment evenly spread.
    ordered = sorted(
        recipients,
        key=lambda r: hashlib.sha256(f"{seed}:{year}:{r.phone_e164}".encode("utf-8")).hexdigest(),
    )

    result: dict[str, str] = {}
    for rec in ordered:
        if rec.custom_message.strip():
            result[rec.phone_e164] = _format_template(rec.custom_message.strip(), rec.first_name, year)
            continue

        effective_tier = rec.tier if rec.tier in ("close", "general") else "general"
        if not rec.first_name.strip():
            effective_tier = "no_name"

        deck = decks[effective_tier]
        idx = cursors[effective_tier]
        cursors[effective_tier] = idx + 1
        tpl = deck[idx % len(deck)]
        result[rec.phone_e164] = _format_template(tpl, rec.first_name.strip(), year)

    return result


# ---------------------------------------------------------------------------
# Atomic State Ledger (Idempotency / Resume)
# ---------------------------------------------------------------------------


class RunLock:
    """Advisory exclusive file lock preventing overlapping live runs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        ensure_private_dir(self.path.parent)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                holder = ""
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    holder = os.read(fd, 256).decode("utf-8", errors="replace").strip()
                except OSError:
                    pass
                os.close(fd)
                detail = f" ({holder})" if holder else ""
                raise RuntimeError(
                    f"Another live gmessages-nye-drip run holds {self.path}{detail}. "
                    "Aborting to prevent duplicate messages."
                ) from exc
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        payload = f"pid={os.getpid()} started={datetime.datetime.now().astimezone().isoformat(timespec='seconds')}\n"
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def check_run_lock_busy(path: Path) -> tuple[bool, str]:
    """Non-destructively probe whether another process currently holds RunLock."""
    if not path.exists() or fcntl is None:
        return False, ""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return False, ""
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                holder = os.read(fd, 256).decode("utf-8", errors="replace").strip()
            except OSError:
                holder = ""
            return True, holder
        except OSError:
            return False, ""
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False, ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class StateLedger:
    def __init__(self, path: Path, year: int, country_code: str = "+1") -> None:
        self.path = path
        self.year = year
        self.country_code = country_code
        self.entries: dict[str, dict[str, Any]] = {}
        self.load()

    def _key(self, phone: str) -> str:
        return canonicalize_phone_key(phone, country_code=self.country_code)

    def load(self) -> None:
        if not self.path.exists():
            self.entries = {}
            return
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception as exc:
            raise RuntimeError(
                f"Corrupt delivery ledger at {self.path}: {exc}. "
                "Refusing to reset ledger automatically to prevent double-sending."
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries", {}), dict):
            raise RuntimeError(
                f"Invalid delivery ledger structure at {self.path}. "
                "Refusing to continue to prevent double-sending."
            )
        normalized: dict[str, dict[str, Any]] = {}
        for raw_phone, entry in (data.get("entries") or {}).items():
            if not isinstance(entry, dict):
                continue
            key = self._key(str(raw_phone))
            if not key:
                continue
            # If duplicate phone representations exist in an older ledger, keep highest-precedence status
            prev = normalized.get(key)
            if prev is not None:
                prev_rank = LEDGER_STATUS_PRECEDENCE.get(str(prev.get("status", "")), -1)
                new_rank = LEDGER_STATUS_PRECEDENCE.get(str(entry.get("status", "")), -1)
                if prev_rank >= new_rank:
                    continue
            normalized[key] = dict(entry)
        self.entries = normalized

    def save(self) -> None:
        if self.path.exists():
            try:
                bak_path = self.path.with_name(self.path.name + ".bak")
                atomic_write_text(bak_path, self.path.read_text(encoding="utf-8"), mode=0o600)
            except OSError:
                pass
        payload = {
            "schema_version": 2,
            "year": self.year,
            "updated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "entries": self.entries,
        }
        atomic_write_text(self.path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", mode=0o600)

    def get_entry(self, phone_e164: str) -> dict[str, Any] | None:
        key = self._key(phone_e164)
        return self.entries.get(key)

    def is_completed(self, phone_e164: str) -> bool:
        entry = self.get_entry(phone_e164)
        if not entry:
            return False
        return entry.get("status") in COMPLETED_LEDGER_STATUSES

    def blocks_retry(self, phone_e164: str) -> bool:
        """True if retrying this contact could double-send (sent, greeted, in_flight, uncertain_sent)."""
        entry = self.get_entry(phone_e164)
        if not entry:
            return False
        return entry.get("status") in NO_RETRY_LEDGER_STATUSES

    def blocked_phones(self) -> set[str]:
        return {p for p, e in self.entries.items() if e.get("status") in NO_RETRY_LEDGER_STATUSES}

    def ambiguous_entries(self) -> dict[str, dict[str, Any]]:
        return {p: e for p, e in self.entries.items() if e.get("status") in AMBIGUOUS_LEDGER_STATUSES}

    def record_intent(
        self,
        phone_e164: str,
        message: str,
        first_name: str,
    ) -> None:
        """Write-ahead intent persisted atomically BEFORE clicking Send.

        If the process crashes mid-send, 'in_flight' prevents automatic double-sends on resume.
        """
        key = self._key(phone_e164)
        prev = self.entries.get(key) or {}
        if prev.get("status") in NO_RETRY_LEDGER_STATUSES:
            raise RuntimeError(f"Refusing to overwrite protected '{prev.get('status')}' ledger entry for {key}")
        attempts = int(prev.get("attempts") or 0) + 1
        self.entries[key] = {
            "status": "in_flight",
            "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "started_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "message": message,
            "message_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest()[:16],
            "first_name": first_name,
            "error": "",
            "attempts": attempts,
            "pid": os.getpid(),
        }
        self.save()

    def record(
        self,
        phone_e164: str,
        status: str,
        message: str,
        first_name: str,
        error: str = "",
        from_intent: bool = False,
    ) -> None:
        key = self._key(phone_e164)
        prev = self.entries.get(key) or {}
        # Never allow a weaker outcome to overwrite a terminal completed record (sent / skipped_already_greeted)
        # or downgrade an ambiguous uncertain_sent to a retryable failure.
        prev_status = str(prev.get("status") or "")
        if prev_status in COMPLETED_LEDGER_STATUSES and status != prev_status:
            if LEDGER_STATUS_PRECEDENCE.get(status, -1) < LEDGER_STATUS_PRECEDENCE.get(prev_status, -1):
                return
        if prev_status == "uncertain_sent" and status in ("failed", "in_flight", "skipped_existing_draft"):
            return
        prev_attempts = int(prev.get("attempts") or 0)
        attempts = prev_attempts if (from_intent and prev.get("status") == "in_flight") else prev_attempts + 1
        self.entries[key] = {
            "status": status,
            "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "message": message,
            "message_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest()[:16],
            "first_name": first_name,
            "error": error,
            "attempts": max(1, attempts),
        }
        self.save()


# ---------------------------------------------------------------------------
# Jittered 1-Hour Anti-Spam Pacing Planner
# ---------------------------------------------------------------------------


def build_schedule(
    recipients: Sequence[Recipient],
    templates: dict[str, Any],
    start_at: datetime.datetime,
    window_minutes: float = 60.0,
    min_delay_sec: float = 20.0,
    max_per_hour: int = 110,
    year: int | None = None,
    seed: int = 2027,
    completed_phones: set[str] | None = None,
    ui_overhead_sec: float = 6.0,
    shuffle: bool = True,
) -> tuple[list[ScheduledSend], list[str]]:
    """Build a randomized, jittered delivery schedule across window_minutes.

    Returns (schedule_items, warnings).
    """
    if window_minutes <= 0:
        raise ValueError("window_minutes must be positive")
    if min_delay_sec < 0:
        raise ValueError("min_delay_sec cannot be negative")
    if max_per_hour < 1:
        raise ValueError("max_per_hour must be at least 1")

    target_year = year if year is not None else default_target_year(start_at)
    done = {canonicalize_phone_key(p) for p in (completed_phones or set()) if p}

    warnings: list[str] = []
    deduped, dupes = deduplicate_recipients(recipients)
    if dupes:
        dupe_list = ", ".join(f"{p} (x{c})" for p, c in dupes[:5])
        suffix = f" (+{len(dupes) - 5} more)" if len(dupes) > 5 else ""
        warnings.append(
            f"DUPLICATE CONTACT GUARD: collapsed {len(dupes)} duplicate phone number(s) in recipients list: "
            f"{dupe_list}{suffix}"
        )

    pending = [r for r in deduped if r.enabled and r.phone_e164 not in done]

    if not pending:
        return [], warnings

    messages_map = assign_messages(pending, templates, year=target_year, seed=seed)

    ordered = list(pending)
    if shuffle:
        rng_order = random.Random(f"order:{target_year}:{seed}")
        rng_order.shuffle(ordered)

    n = len(ordered)
    window_sec = max(60.0, float(window_minutes) * 60.0)
    min_slot = max(5.0, float(min_delay_sec)) + max(0.0, float(ui_overhead_sec))
    safe_rate_slot = 3600.0 / float(max(1, max_per_hour))

    # Effective span ensures we never violate min_delay_sec or max_per_hour
    if n == 1:
        effective_span = 0.0
    else:
        required_min_span = (n - 1) * max(min_slot, safe_rate_slot)
        projected_per_hour = n / (window_sec / 3600.0)
        if projected_per_hour > max_per_hour:
            warnings.append(
                f"CARRIER/RCS SAFETY WARNING: {n} enabled recipients in {window_minutes:.0f} min "
                f"({projected_per_hour:.0f}/hr) exceeds --max-per-hour ({max_per_hour}/hr). "
                f"Auto-extending schedule span to {required_min_span / 60.0:.1f} min to reduce spam-filter risk."
            )
        elif required_min_span > window_sec:
            warnings.append(
                f"PACING WARNING: {n} recipients with --min-delay-sec {min_delay_sec:.0f}s (+{ui_overhead_sec:.0f}s UI) "
                f"needs at least {required_min_span / 60.0:.1f} min. Extending span gracefully."
            )
        effective_span = max(window_sec - 30.0, required_min_span)

    rng_jitter = random.Random(f"jitter:{target_year}:{seed}")
    offsets: list[float] = [0.0]
    if n > 1:
        raw_gaps = [rng_jitter.uniform(0.65, 1.35) for _ in range(n - 1)]
        total_raw = sum(raw_gaps)
        floor_gap = max(min_slot, safe_rate_slot if (n / (window_sec / 3600.0)) > max_per_hour else 0.0)
        slack = max(0.0, effective_span - (n - 1) * floor_gap)
        cumulative = 0.0
        for g in raw_gaps:
            step = floor_gap + (slack * (g / total_raw) if total_raw > 0 else 0.0)
            cumulative += step
            offsets.append(cumulative)

    schedule: list[ScheduledSend] = []
    for idx, (rec, off) in enumerate(zip(ordered, offsets), start=1):
        when = start_at + datetime.timedelta(seconds=round(off))
        schedule.append(
            ScheduledSend(
                index=idx,
                scheduled_at=when,
                recipient=rec,
                message=messages_map[rec.phone_e164],
            )
        )

    return schedule, warnings


# ---------------------------------------------------------------------------
# Localhost Contact Review Web UI (Pure Stdlib)
# ---------------------------------------------------------------------------

REVIEW_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>gmessages-nye-drip // Contact Curator</title>
<style>
  :root {
    --bg: #070b09;
    --panel: #0d1410;
    --border: #1d3326;
    --green: #00e676;
    --cyan: #00e5ff;
    --amber: #ffb300;
    --red: #ff5252;
    --text: #e3f4ea;
    --muted: #7da18c;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 13px;
  }
  header {
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(7, 11, 9, 0.96);
    border-bottom: 1px solid var(--border);
    padding: 14px 20px;
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    justify-content: space-between;
  }
  .brand { font-size: 15px; font-weight: 700; color: var(--green); }
  .stats { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .pill {
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--panel);
    font-size: 12px;
  }
  .pill.ok { border-color: var(--green); color: var(--green); }
  .pill.warn { border-color: var(--amber); color: var(--amber); }
  .pill.danger { border-color: var(--red); color: var(--red); }
  .toolbar {
    padding: 12px 20px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }
  input, select, button {
    font-family: inherit;
    font-size: 12px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: #060a08;
    color: var(--text);
    padding: 6px 10px;
  }
  input:focus, select:focus { outline: 1px solid var(--cyan); border-color: var(--cyan); }
  button {
    cursor: pointer;
    font-weight: 600;
  }
  button.primary {
    background: var(--green);
    color: #041109;
    border-color: var(--green);
  }
  button.primary:hover { filter: brightness(1.08); }
  button.secondary:hover { border-color: var(--cyan); color: var(--cyan); }
  main { padding: 14px 20px 60px; }
  table {
    width: 100%;
    border-collapse: collapse;
    background: var(--panel);
    border: 1px solid var(--border);
  }
  th, td {
    text-align: left;
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }
  th {
    background: #0a100d;
    color: var(--muted);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  tr.disabled { opacity: 0.56; }
  .phone { color: var(--cyan); font-size: 11px; }
  .reason {
    display: inline-block;
    padding: 2px 6px;
    border-radius: 3px;
    font-size: 11px;
    background: #14221b;
    color: var(--muted);
  }
  .reason.flagged { background: rgba(255, 179, 0, 0.14); color: var(--amber); }
  .preview { color: #c7f0d7; max-width: 360px; white-space: pre-wrap; line-height: 1.4; }
  .fname-input { width: 120px; }
  .custom-input { width: 210px; }
  .toast {
    position: fixed;
    right: 20px;
    bottom: 20px;
    padding: 10px 14px;
    background: #0f2419;
    border: 1px solid var(--green);
    color: var(--green);
    border-radius: 6px;
    display: none;
    z-index: 50;
  }
</style>
</head>
<body>
  <header>
    <div>
      <div class="brand">gmessages-nye-drip // Contact Curator</div>
      <div style="color:var(--muted);font-size:11px;">Localhost-only editor for recipients.csv &bull; Toggle who receives your New Year's text</div>
    </div>
    <div class="stats">
      <span class="pill" id="statTotal">Total: 0</span>
      <span class="pill ok" id="statEnabled">Enabled: 0</span>
      <span class="pill" id="statPace">Pace: —</span>
      <button class="primary" id="btnSave">Save Changes</button>
    </div>
  </header>

  <div class="toolbar">
    <input type="search" id="searchInput" placeholder="Search name, phone, reason..." style="min-width:240px;">
    <select id="filterSelect">
      <option value="all">Show: All</option>
      <option value="enabled">Show: Enabled Only</option>
      <option value="disabled">Show: Disabled Only</option>
      <option value="flagged">Show: Auto-Flagged</option>
    </select>
    <button class="secondary" id="btnEnableVisible">Enable Visible</button>
    <button class="secondary" id="btnDisableVisible">Disable Visible</button>
    <label style="color:var(--muted);">Seed:
      <input type="number" id="seedInput" style="width:82px;">
    </label>
    <button class="secondary" id="btnReroll">Re-roll Previews</button>
  </div>

  <main>
    <table>
      <thead>
        <tr>
          <th style="width:44px;">Send</th>
          <th>Contact &amp; Phone</th>
          <th>First Name</th>
          <th>Tier</th>
          <th>Status</th>
          <th>Custom Message (Optional)</th>
          <th>Rendered New Year's Preview</th>
        </tr>
      </thead>
      <tbody id="rowsBody"></tbody>
    </table>
  </main>

  <div class="toast" id="toast"></div>

<script>
let state = {
  recipients: [],
  previews: {},
  year: 2027,
  seed: 2027,
  window_minutes: 60,
  min_delay_sec: 20,
  max_per_hour: 110
};

function showToast(msg, isError=false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.borderColor = isError ? 'var(--red)' : 'var(--green)';
  el.style.color = isError ? 'var(--red)' : 'var(--green)';
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 3200);
}

function getFiltered() {
  const q = document.getElementById('searchInput').value.trim().toLowerCase();
  const mode = document.getElementById('filterSelect').value;
  return state.recipients.filter(r => {
    if (mode === 'enabled' && !r.enabled) return false;
    if (mode === 'disabled' && r.enabled) return false;
    if (mode === 'flagged' && r.reason === 'ok') return false;
    if (!q) return true;
    const hay = `${r.full_name} ${r.first_name} ${r.phone_e164} ${r.phone_label} ${r.reason} ${r.tier}`.toLowerCase();
    return hay.includes(q);
  });
}

function updateStats() {
  const total = state.recipients.length;
  const enabled = state.recipients.filter(r => r.enabled).length;
  document.getElementById('statTotal').textContent = `Total: ${total}`;
  document.getElementById('statEnabled').textContent = `Enabled: ${enabled}`;
  const paceEl = document.getElementById('statPace');
  if (enabled === 0) {
    paceEl.textContent = 'Pace: 0 msgs';
    paceEl.className = 'pill';
    return;
  }
  const avgSec = (state.window_minutes * 60) / enabled;
  const perHr = enabled / (state.window_minutes / 60);
  paceEl.textContent = `~${avgSec.toFixed(0)}s/msg (${perHr.toFixed(0)}/hr over ${state.window_minutes}m)`;
  if (perHr > state.max_per_hour) {
    paceEl.className = 'pill danger';
  } else if (perHr > 80) {
    paceEl.className = 'pill warn';
  } else {
    paceEl.className = 'pill ok';
  }
}

function renderTable() {
  updateStats();
  const tbody = document.getElementById('rowsBody');
  tbody.innerHTML = '';
  const visible = getFiltered();

  for (const rec of visible) {
    const tr = document.createElement('tr');
    if (!rec.enabled) tr.className = 'disabled';

    const tdChk = document.createElement('td');
    const chk = document.createElement('input');
    chk.type = 'checkbox';
    chk.checked = !!rec.enabled;
    chk.addEventListener('change', () => {
      rec.enabled = chk.checked;
      tr.className = rec.enabled ? '' : 'disabled';
      updateStats();
    });
    tdChk.appendChild(chk);

    const tdName = document.createElement('td');
    const nameDiv = document.createElement('div');
    nameDiv.textContent = rec.full_name || '(No Name)';
    const phoneDiv = document.createElement('div');
    phoneDiv.className = 'phone';
    phoneDiv.textContent = `${rec.phone_e164} · ${rec.phone_label || 'Other'}`;
    tdName.appendChild(nameDiv);
    tdName.appendChild(phoneDiv);

    const tdFirst = document.createElement('td');
    const inpFirst = document.createElement('input');
    inpFirst.className = 'fname-input';
    inpFirst.value = rec.first_name || '';
    inpFirst.addEventListener('change', () => {
      rec.first_name = inpFirst.value.trim();
      refreshPreviews();
    });
    tdFirst.appendChild(inpFirst);

    const tdTier = document.createElement('td');
    const selTier = document.createElement('select');
    for (const optVal of ['general', 'close']) {
      const opt = document.createElement('option');
      opt.value = optVal;
      opt.textContent = optVal;
      if (rec.tier === optVal) opt.selected = true;
      selTier.appendChild(opt);
    }
    selTier.addEventListener('change', () => {
      rec.tier = selTier.value;
      refreshPreviews();
    });
    tdTier.appendChild(selTier);

    const tdReason = document.createElement('td');
    const badge = document.createElement('span');
    badge.className = rec.reason === 'ok' ? 'reason' : 'reason flagged';
    badge.textContent = rec.reason || 'ok';
    tdReason.appendChild(badge);

    const tdCustom = document.createElement('td');
    const inpCustom = document.createElement('input');
    inpCustom.className = 'custom-input';
    inpCustom.placeholder = 'Leave blank for auto template';
    inpCustom.value = rec.custom_message || '';
    inpCustom.addEventListener('change', () => {
      rec.custom_message = inpCustom.value;
      refreshPreviews();
    });
    tdCustom.appendChild(inpCustom);

    const tdPrev = document.createElement('td');
    tdPrev.className = 'preview';
    tdPrev.textContent = state.previews[rec.phone_e164] || '';

    tr.append(tdChk, tdName, tdFirst, tdTier, tdReason, tdCustom, tdPrev);
    tbody.appendChild(tr);
  }
}

async function refreshPreviews() {
  const res = await fetch('/api/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      recipients: state.recipients,
      seed: Number(document.getElementById('seedInput').value) || state.seed
    })
  });
  if (res.ok) {
    const data = await res.json();
    state.previews = data.previews || {};
    renderTable();
  }
}

async function saveRecipients() {
  const res = await fetch('/api/recipients', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      recipients: state.recipients,
      seed: Number(document.getElementById('seedInput').value) || state.seed
    })
  });
  if (!res.ok) {
    showToast('Failed to save recipients.csv', true);
    return;
  }
  const data = await res.json();
  state.previews = data.previews || state.previews;
  renderTable();
  showToast(`Saved ${data.enabled} enabled / ${data.total} total contacts to recipients.csv`);
}

async function loadInitial() {
  const res = await fetch('/api/recipients');
  const data = await res.json();
  state = Object.assign(state, data);
  document.getElementById('seedInput').value = state.seed;
  renderTable();
}

document.getElementById('searchInput').addEventListener('input', renderTable);
document.getElementById('filterSelect').addEventListener('change', renderTable);
document.getElementById('btnSave').addEventListener('click', saveRecipients);
document.getElementById('btnReroll').addEventListener('click', () => {
  const inp = document.getElementById('seedInput');
  inp.value = String((Number(inp.value) || 2027) + 1);
  state.seed = Number(inp.value);
  refreshPreviews();
});
document.getElementById('btnEnableVisible').addEventListener('click', () => {
  for (const r of getFiltered()) r.enabled = true;
  renderTable();
});
document.getElementById('btnDisableVisible').addEventListener('click', () => {
  for (const r of getFiltered()) r.enabled = false;
  renderTable();
});

loadInitial();
</script>
</body>
</html>
"""


def create_review_server(
    recipients_path: Path,
    templates: dict[str, Any],
    year: int,
    seed: int = 2027,
    window_minutes: float = 60.0,
    min_delay_sec: float = 20.0,
    max_per_hour: int = 110,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    lock = threading.Lock()

    class ReviewHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(body.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                raw = REVIEW_UI_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if parsed.path == "/api/recipients":
                with lock:
                    recs = load_recipients_csv(recipients_path)
                previews = assign_messages(recs, templates, year=year, seed=seed)
                self._send_json(
                    {
                        "recipients": [
                            {
                                "enabled": r.enabled,
                                "phone_e164": r.phone_e164,
                                "first_name": r.first_name,
                                "full_name": r.full_name,
                                "phone_label": r.phone_label,
                                "tier": r.tier,
                                "reason": r.reason,
                                "custom_message": r.custom_message,
                            }
                            for r in recs
                        ],
                        "previews": previews,
                        "year": year,
                        "seed": seed,
                        "window_minutes": window_minutes,
                        "min_delay_sec": min_delay_sec,
                        "max_per_hour": max_per_hour,
                    }
                )
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in ("/api/recipients", "/api/preview"):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            try:
                payload = self._read_json_body()
                raw_list = payload.get("recipients")
                if not isinstance(raw_list, list):
                    self._send_json({"error": "recipients must be a list"}, status=HTTPStatus.BAD_REQUEST)
                    return
                req_seed = int(payload.get("seed", seed))
                parsed_recs: list[Recipient] = []
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    phone = str(item.get("phone_e164", "")).strip()
                    if not phone:
                        continue
                    tier_val = str(item.get("tier", "general")).strip().lower()
                    parsed_recs.append(
                        Recipient(
                            enabled=bool(item.get("enabled", False)),
                            phone_e164=phone,
                            first_name=str(item.get("first_name", "")).strip(),
                            full_name=str(item.get("full_name", "")).strip(),
                            phone_label=str(item.get("phone_label", "")).strip(),
                            tier=tier_val if tier_val in ("general", "close") else "general",
                            reason=str(item.get("reason", "ok")).strip() or "ok",
                            custom_message=str(item.get("custom_message", "")).strip(),
                        )
                    )
                parsed_recs, _ = deduplicate_recipients(parsed_recs)
                previews = assign_messages(parsed_recs, templates, year=year, seed=req_seed)
                if parsed.path == "/api/recipients":
                    with lock:
                        save_recipients_csv(recipients_path, parsed_recs)
                enabled_count = sum(1 for r in parsed_recs if r.enabled)
                self._send_json(
                    {
                        "ok": True,
                        "total": len(parsed_recs),
                        "enabled": enabled_count,
                        "previews": previews,
                    }
                )
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return ThreadingHTTPServer((host, port), ReviewHandler)


# ---------------------------------------------------------------------------
# systemd --user Timer Unit Generation
# ---------------------------------------------------------------------------


def render_systemd_units(
    exec_cmd: Sequence[str],
    start_at: datetime.datetime,
    window_minutes: float = 60.0,
    min_delay_sec: float = 20.0,
    max_per_hour: int = 110,
    seed: int = 2027,
    env_vars: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return (service_unit_text, timer_unit_text)."""
    env_lines: list[str] = []
    source_env = env_vars if env_vars is not None else {}
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        val = source_env.get(key)
        if val:
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            env_lines.append(f'Environment="{key}={escaped}"')

    start_iso = start_at.isoformat(timespec="seconds")
    tz_obj = start_at.tzinfo
    if isinstance(tz_obj, ZoneInfo) and getattr(tz_obj, "key", None):
        on_calendar = f"{start_at.strftime('%Y-%m-%d %H:%M:%S')} {tz_obj.key}"
    elif start_at.utcoffset() == datetime.timedelta(0):
        local_at_start = start_at.astimezone()
        if local_at_start.utcoffset() == datetime.timedelta(0):
            on_calendar = start_at.strftime("%Y-%m-%d %H:%M:%S")
        else:
            on_calendar = f"{start_at.strftime('%Y-%m-%d %H:%M:%S')} UTC"
    else:
        local_at_start = start_at.astimezone()
        if start_at.utcoffset() == local_at_start.utcoffset():
            on_calendar = start_at.strftime("%Y-%m-%d %H:%M:%S")
        else:
            on_calendar = f"{start_at.astimezone(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC"
    cmd_parts = list(exec_cmd) + [
        "run",
        "--start-at",
        start_iso,
        "--window-minutes",
        f"{window_minutes:g}",
        "--min-delay-sec",
        f"{min_delay_sec:g}",
        "--max-per-hour",
        str(max_per_hour),
        "--seed",
        str(seed),
    ]
    exec_line = " ".join(f'"{p}"' if " " in p else p for p in cmd_parts)

    service_text = "\n".join(
        [
            "[Unit]",
            "Description=Google Messages Festive New Year Drip Sender",
            "After=graphical-session.target network-online.target",
            "",
            "[Service]",
            "Type=oneshot",
            *env_lines,
            f"ExecStart={exec_line}",
            "TimeoutStartSec=3h",
            "",
        ]
    )

    timer_text = "\n".join(
        [
            "[Unit]",
            "Description=Scheduled New Year's Eve Trigger for gmessages-nye-drip",
            "",
            "[Timer]",
            f"OnCalendar={on_calendar}",
            "Persistent=true",
            "AccuracySec=5s",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return service_text, timer_text


# ---------------------------------------------------------------------------
# Playwright Google Messages for Web Driver (Lazy Import)
# ---------------------------------------------------------------------------


def _check_profile_lock(profile_dir: Path) -> None:
    """Abort cleanly if another live browser process holds SingletonLock."""
    lock_file = profile_dir / "SingletonLock"
    if not lock_file.is_symlink():
        return
    try:
        target = os.readlink(lock_file)
    except OSError:
        return
    if "-" not in target:
        return
    host_part, pid_part = target.rsplit("-", 1)
    if host_part != socket.gethostname():
        return
    try:
        pid = int(pid_part)
        os.kill(pid, 0)
    except (ValueError, ProcessLookupError):
        # Stale lock from crashed Chrome; safe to leave or unlink
        return
    except PermissionError:
        pass
    raise RuntimeError(
        f"Another Chrome process (PID {pid_part}) is currently using {profile_dir}. "
        "Close the existing gmessages-nye-drip browser window before continuing."
    )


class GoogleMessagesDriver:
    START_CHAT_SELECTORS = [
        'a[href="/web/conversations/new"]',
        '[data-e2e-start-button]',
        'mws-fab a',
        'mw-fab-link a',
        'a:has-text("Start chat")',
        'button:has-text("Start chat")',
    ]

    CONTACT_INPUT_SELECTORS = [
        'input[data-e2e-contact-input]',
        'mw-contact-chips-input input',
        'input[placeholder*="Type a name" i]',
        'input[placeholder*="phone number" i]',
        'input[aria-label*="Type a name" i]',
        'input[aria-label*="phone number" i]',
    ]

    CONTACT_OPTION_SELECTORS = [
        'mw-contact-selector-button button',
        'mw-contact-selector-button',
        'mws-contact-selector-button',
        '[data-e2e-contact-row]',
        'button.anon-contact',
        '[role="listbox"] [role="option"]',
        '[role="option"]',
    ]

    COMPOSER_SELECTORS = [
        'textarea[data-e2e-message-input-box]',
        'mws-autosize-textarea textarea',
        'mws-message-compose textarea',
        'textarea[placeholder*="Text message" i]',
        'textarea[placeholder*="RCS message" i]',
        'textarea[placeholder*="message" i]',
        'textarea[aria-label*="message" i]',
        '[contenteditable="true"][role="textbox"]',
    ]

    SEND_BUTTON_SELECTORS = [
        'button[data-e2e-send-button]',
        'mws-message-send-button button',
        'mw-message-send-button button',
        'button[aria-label*="Send" i]',
    ]

    def __init__(self, profile_dir: Path, headless: bool = False) -> None:
        self.profile_dir = ensure_private_dir(profile_dir)
        self.headless = headless
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None

    def __enter__(self) -> "GoogleMessagesDriver":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def open(self) -> None:
        _check_profile_lock(self.profile_dir)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed in this Python environment. "
                "Run ./install.sh or install playwright inside your virtualenv."
            ) from exc

        self._pw = sync_playwright().start()
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "ignore_default_args": ["--enable-automation"],
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            "viewport": {"width": 1280, "height": 900},
        }
        if self.headless:
            launch_kwargs["user_agent"] = STANDARD_LINUX_CHROME_UA

        try:
            self._context = self._pw.chromium.launch_persistent_context(
                channel="chrome",
                **launch_kwargs,
            )
        except Exception as chrome_err:
            err_lower = str(chrome_err).lower()
            if "executable" in err_lower or "channel" in err_lower or "chrome" in err_lower:
                self._context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
            else:
                self._pw.stop()
                self._pw = None
                raise

        pages = self._context.pages
        self._page = pages[0] if pages else self._context.new_page()
        self._page.set_default_timeout(15000)

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None

    def _first_visible(self, selectors: Sequence[str], timeout_ms: int = 8000) -> Any | None:
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in selectors:
                try:
                    loc = self._page.locator(sel).first
                    if loc.is_visible(timeout=200):
                        return loc
                except Exception:
                    continue
            time.sleep(0.25)
        return None

    def _check_phone_disconnected_banner(self) -> str | None:
        assert self._page is not None
        try:
            body_text = self._page.locator("body").inner_text(timeout=1500)
        except Exception:
            return None
        lower = body_text.lower()
        for phrase in (
            "trying to reach your phone",
            "phone not connected",
            "make sure your phone has an internet connection",
            "messages for web is open in another",
        ):
            if phrase in lower:
                return phrase
        return None

    def wait_for_ready(self, timeout_sec: int = 30) -> tuple[bool, str]:
        assert self._page is not None
        if not self._page.url.startswith("https://messages.google.com/web"):
            self._page.goto(MESSAGES_WEB_URL, wait_until="domcontentloaded")

        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            url = self._page.url
            if "/authentication" not in url:
                btn = self._first_visible(self.START_CHAT_SELECTORS, timeout_ms=1500)
                if btn is not None:
                    banner = self._check_phone_disconnected_banner()
                    if banner:
                        return False, f"Google Messages banner detected: '{banner}'"
                    return True, "Authenticated and ready"
            time.sleep(0.5)

        if "/authentication" in self._page.url:
            return False, "Not paired (on /web/authentication). Run: gmessages-nye-drip pair"
        return False, "Timed out waiting for Google Messages 'Start chat' button"

    def pair(self, timeout_sec: int = 300) -> bool:
        assert self._page is not None
        self._page.goto(MESSAGES_WEB_URL, wait_until="domcontentloaded")
        print("\n=== Google Messages for Web Pairing ===")
        print("1. In the browser window, switch ON 'Remember this computer'.")
        print("2. Pair using either QR code scan or Google Account sign-in.")
        print(f"3. Waiting up to {timeout_sec}s for your conversation list to appear...\n")

        ok, detail = self.wait_for_ready(timeout_sec=timeout_sec)
        if ok:
            print("Paired successfully! Waiting 5s to flush session storage...")
            time.sleep(5)
            return True
        print(f"Pairing did not complete: {detail}", file=sys.stderr)
        return False

    def _read_composer_text(self, composer: Any) -> str:
        try:
            tag = composer.evaluate("el => el.tagName.toLowerCase()")
            if tag in ("textarea", "input"):
                return str(composer.input_value() or "")
            return str(composer.inner_text() or "")
        except Exception:
            return ""

    def _has_recent_outbound_nye(
        self,
        target_year: int | None = None,
        planned_message: str = "",
    ) -> bool:
        """Inspect ONLY outgoing message bubbles at the bottom of the thread."""
        assert self._page is not None
        phrases = [
            "happy new year",
            "new year's",
            "new years",
            "brand new year",
        ]
        if target_year is not None:
            phrases.extend(
                [
                    f"happy {target_year}",
                    f"cheers to {target_year}",
                    f"best in {target_year}",
                    f"wishes for {target_year}",
                ]
            )
        norm_planned = re.sub(r"\s+", " ", (planned_message or "").strip().lower())
        planned_snippet = norm_planned[:32] if len(norm_planned) >= 12 else ""

        js = """
        ([phrases, plannedSnippet]) => {
          const selectors = [
            'mws-message-wrapper[is-outgoing="true"]',
            'mws-message-wrapper.outgoing',
            '[data-e2e-message-outgoing]',
            '[aria-label^="You said" i]',
            '[aria-label^="You sent" i]'
          ];
          const seen = new Set();
          const nodes = [];
          for (const sel of selectors) {
            for (const el of document.querySelectorAll(sel)) {
              if (!seen.has(el)) {
                seen.add(el);
                nodes.push(el);
              }
            }
          }
          const tail = nodes.slice(-5);
          for (const el of tail) {
            const raw = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
            const txt = raw.replace(/\\s+/g, ' ').trim();
            for (const phrase of phrases) {
              if (phrase && txt.includes(phrase)) {
                return true;
              }
            }
            if (plannedSnippet && txt.includes(plannedSnippet)) {
              return true;
            }
          }
          return false;
        }
        """
        try:
            return bool(self._page.evaluate(js, [phrases, planned_snippet]))
        except Exception:
            return False

    def send_one_message(
        self,
        phone_e164: str,
        message_text: str,
        skip_if_draft: bool = True,
        skip_if_recent_outbound: bool = True,
        ui_dry_run: bool = False,
        target_year: int | None = None,
    ) -> SendResult:
        assert self._page is not None
        banner = self._check_phone_disconnected_banner()
        if banner:
            return SendResult("failed", f"Phone bridge issue: {banner}")

        # Step 1: Click Start chat (or navigate directly to /web/conversations/new)
        start_btn = self._first_visible(self.START_CHAT_SELECTORS, timeout_ms=5000)
        if start_btn is not None:
            start_btn.click()
        else:
            self._page.goto(MESSAGES_NEW_URL, wait_until="domcontentloaded")

        # Step 2: Locate recipient input and enter E.164 number
        contact_input = self._first_visible(self.CONTACT_INPUT_SELECTORS, timeout_ms=10000)
        if contact_input is None:
            return SendResult("failed", "Could not locate recipient input box")

        contact_input.click()
        contact_input.fill("")
        contact_input.type(phone_e164, delay=25)
        time.sleep(0.8)

        # Step 3: Select single-contact dropdown option (never 'Create group')
        digits_tail = re.sub(r"\D", "", phone_e164)[-10:]
        clicked_option = False
        for sel in self.CONTACT_OPTION_SELECTORS:
            try:
                options = self._page.locator(sel)
                count = min(options.count(), 8)
                for i in range(count):
                    opt = options.nth(i)
                    if not opt.is_visible(timeout=200):
                        continue
                    txt = (opt.inner_text(timeout=500) or "").strip()
                    low = txt.lower()
                    if "create group" in low or "group chat" in low or "new group" in low:
                        continue
                    opt_digits = re.sub(r"\D", "", txt)
                    if "send to" in low or (digits_tail and digits_tail in opt_digits) or i == 0:
                        opt.click()
                        clicked_option = True
                        break
            except Exception:
                continue
            if clicked_option:
                break

        if not clicked_option:
            contact_input.press("Enter")

        # Step 4: Wait for 1-on-1 message composer & verify NOT a multi-recipient group
        composer = self._first_visible(self.COMPOSER_SELECTORS, timeout_ms=15000)
        if composer is None:
            return SendResult("failed", f"Message composer did not open for {phone_e164}")

        try:
            chip_count = self._page.locator("mw-contact-chip").count()
            if chip_count > 1:
                return SendResult("failed", f"Aborted: detected {chip_count} recipient chips (group-chat guard)")
        except Exception:
            pass

        # Step 5: Safety Guard 1 — Existing unsent draft in composer
        if skip_if_draft:
            existing_draft = self._read_composer_text(composer).strip()
            if existing_draft:
                return SendResult("skipped_existing_draft", "Existing unfinished draft preserved")

        # Step 6: Safety Guard 2 — Outbound thread dedupe
        if skip_if_recent_outbound and self._has_recent_outbound_nye(
            target_year=target_year,
            planned_message=message_text,
        ):
            return SendResult("skipped_already_greeted", "Recent outbound New Year greeting already in thread")

        # Step 7: Enter message cleanly (Shift+Enter for multi-line)
        composer.click()
        lines = message_text.split("\n")
        if len(lines) == 1:
            composer.fill(message_text)
        else:
            for idx, line in enumerate(lines):
                if idx > 0:
                    composer.press("Shift+Enter")
                if line:
                    composer.type(line, delay=10)

        if ui_dry_run:
            time.sleep(0.5)
            try:
                composer.fill("")
            except Exception:
                composer.press("Control+A")
                composer.press("Backspace")
            return SendResult("dry_run_ok", "UI dry-run reached composer cleanly (message cleared)")

        # Step 8: Wait for enabled Send button, click, verify composer clears
        send_btn = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            for sel in self.SEND_BUTTON_SELECTORS:
                try:
                    cand = self._page.locator(sel).first
                    if cand.is_visible(timeout=200) and cand.is_enabled(timeout=200):
                        send_btn = cand
                        break
                except Exception:
                    continue
            if send_btn is not None:
                break
            time.sleep(0.2)

        if send_btn is not None:
            send_btn.click()
        else:
            composer.press("Enter")

        # Once Send has been dispatched, any unexpected browser/DOM exception during
        # confirmation MUST return 'uncertain_sent' (never retryable 'failed') to prevent double-sends.
        try:
            # Verify composer clears within 8s
            clear_deadline = time.monotonic() + 8.0
            cleared = False
            while time.monotonic() < clear_deadline:
                if not self._read_composer_text(composer).strip():
                    cleared = True
                    break
                time.sleep(0.25)

            if not cleared:
                return SendResult("failed", "Composer did not clear after clicking Send")

            time.sleep(1.5)
            banner_after = self._check_phone_disconnected_banner()
            if banner_after:
                return SendResult(
                    "uncertain_sent",
                    f"Composer cleared (likely submitted), then disconnected: {banner_after}",
                )

            return SendResult("sent", "Delivered to Google Messages web relay")
        except Exception as post_exc:
            return SendResult(
                "uncertain_sent",
                f"Send dispatched, but post-click verification errored: {post_exc}",
            )


# ---------------------------------------------------------------------------
# Notifications & Sleep Inhibition Helpers
# ---------------------------------------------------------------------------


def notify_desktop(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        try:
            subprocess.run(["notify-send", "-a", APP_NAME, title, body], check=False, timeout=5)
        except Exception:
            pass


def maybe_reexec_with_inhibit(no_inhibit: bool) -> None:
    if no_inhibit or os.environ.get("GMESSAGES_NYE_INHIBITED") == "1":
        return
    inhibit_bin = shutil.which("systemd-inhibit")
    if not inhibit_bin:
        return
    env = os.environ.copy()
    env["GMESSAGES_NYE_INHIBITED"] = "1"
    cmd = [
        inhibit_bin,
        "--what=idle:sleep",
        f"--who={APP_NAME}",
        "--why=Sending scheduled New Year messages via Google Messages",
        "--mode=block",
        sys.executable,
        *sys.argv,
    ]
    os.execvpe(inhibit_bin, cmd, env)


# ---------------------------------------------------------------------------
# CLI Command Handlers
# ---------------------------------------------------------------------------


def cmd_import_contacts(args: argparse.Namespace) -> int:
    config_dir = ensure_private_dir(Path(args.config_dir))
    recipients_path = config_dir / "recipients.csv"
    input_path = Path(args.input_file).expanduser().resolve()
    if not input_path.exists():
        print(f"Error: file not found: {input_path}", file=sys.stderr)
        return 1

    raw_contacts = parse_contacts_file(input_path)
    existing = load_recipients_csv(recipients_path) if (args.merge and recipients_path.exists()) else None
    recipients = convert_raw_contacts(
        raw_contacts,
        country_code=args.country_code,
        prefer_nickname=args.prefer_nickname,
        existing_recipients=existing,
    )
    save_recipients_csv(recipients_path, recipients)
    load_templates(config_dir)

    enabled_count = sum(1 for r in recipients if r.enabled)
    disabled_count = len(recipients) - enabled_count
    reasons: dict[str, int] = {}
    for r in recipients:
        if not r.enabled:
            reasons[r.reason] = reasons.get(r.reason, 0) + 1

    print(f"Imported {len(raw_contacts)} raw contact(s) from {input_path.name}")
    print(f"Saved {len(recipients)} unique phone recipient(s) -> {recipients_path}")
    print(f"  Enabled by default : {enabled_count}")
    print(f"  Auto-disabled      : {disabled_count}")
    for reason, cnt in sorted(reasons.items()):
        print(f"    - {reason}: {cnt}")
    print("\nNext steps:")
    print("  1. Review/curate contacts: gmessages-nye-drip review")
    print("  2. Preview midnight plan : gmessages-nye-drip plan")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    config_dir = ensure_private_dir(Path(args.config_dir))
    recipients_path = config_dir / "recipients.csv"
    if not recipients_path.exists():
        print(f"No recipients.csv found at {recipients_path}. Run import-contacts first.", file=sys.stderr)
        return 1

    templates = load_templates(config_dir)
    year = args.year or default_target_year()
    server = create_review_server(
        recipients_path=recipients_path,
        templates=templates,
        year=year,
        seed=args.seed,
        window_minutes=args.window_minutes,
        min_delay_sec=args.min_delay_sec,
        max_per_hour=args.max_per_hour,
        host="127.0.0.1",
        port=args.port,
    )
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"Contact Curator UI running at {url}")
    print(f"Editing: {recipients_path}")
    print("Press Ctrl+C to stop once you have clicked 'Save Changes'.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped Contact Curator UI.")
    finally:
        server.server_close()
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    config_dir = Path(args.config_dir)
    recipients_path = config_dir / "recipients.csv"
    if not recipients_path.exists():
        print(f"No recipients.csv found at {recipients_path}. Run import-contacts first.", file=sys.stderr)
        return 1

    recipients = load_recipients_csv(recipients_path)
    templates = load_templates(config_dir, create_if_missing=False)
    start_at = parse_local_datetime(args.start_at) if args.start_at else default_start_time()
    year = args.year or default_target_year(start_at)
    ledger = StateLedger(config_dir / f"state-{year}.json", year=year)
    blocked = ledger.blocked_phones()
    completed_count = sum(1 for p in ledger.entries if ledger.is_completed(p))
    ambiguous = ledger.ambiguous_entries()

    schedule, warnings = build_schedule(
        recipients=recipients,
        templates=templates,
        start_at=start_at,
        window_minutes=args.window_minutes,
        min_delay_sec=args.min_delay_sec,
        max_per_hour=args.max_per_hour,
        year=year,
        seed=args.seed,
        completed_phones=blocked,
        shuffle=not args.no_shuffle,
    )

    if ambiguous:
        warnings.append(
            f"AMBIGUOUS LEDGER GUARD: {len(ambiguous)} contact(s) marked in_flight/uncertain_sent "
            "are automatically excluded from retry to prevent double-sending."
        )

    if getattr(args, "json", False):
        payload = {
            "year": year,
            "recipients_file": str(recipients_path),
            "start_at": start_at.isoformat(timespec="seconds"),
            "pending_count": len(schedule),
            "completed_count": completed_count,
            "ambiguous_count": len(ambiguous),
            "projected_finish": schedule[-1].scheduled_at.isoformat(timespec="seconds") if schedule else None,
            "unique_messages": len({item.message for item in schedule}),
            "warnings": warnings,
            "schedule": [
                {
                    "index": item.index,
                    "scheduled_at": item.scheduled_at.isoformat(timespec="seconds"),
                    "phone_e164": item.recipient.phone_e164,
                    "first_name": item.recipient.first_name,
                    "tier": item.recipient.tier,
                    "message": item.message,
                }
                for item in schedule
            ],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"=== New Year's Drip Plan (Target Year: {year}) ===")
    print(f"Recipients file : {recipients_path}")
    print(f"Start window    : {start_at.isoformat(timespec='seconds')}")
    print(
        f"Pending sends   : {len(schedule)} "
        f"(completed: {completed_count}, protected in_flight/uncertain: {len(ambiguous)} in state-{year}.json)"
    )
    if schedule:
        end_at = schedule[-1].scheduled_at
        span_min = (end_at - schedule[0].scheduled_at).total_seconds() / 60.0
        print(f"Projected finish: {end_at.isoformat(timespec='seconds')} ({span_min:.1f} min span)")
        unique_msgs = len({item.message for item in schedule})
        print(f"Unique messages : {unique_msgs}/{len(schedule)}")
    for w in warnings:
        print(f"\n[!] {w}")

    print("")
    for item in schedule:
        ts = item.scheduled_at.strftime("%Y-%m-%d %H:%M:%S")
        name_disp = item.recipient.first_name or item.recipient.full_name or "(no name)"
        print(f"  {item.index:3d}. [{ts}] {item.recipient.phone_e164:14s} ({name_disp}, {item.recipient.tier}) -> {item.message}")

    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config_dir = Path(args.config_dir)
    recipients_path = config_dir / "recipients.csv"
    year = args.year or default_target_year()
    ledger = StateLedger(config_dir / f"state-{year}.json", year=year)
    raw_recipients = load_recipients_csv(recipients_path) if recipients_path.exists() else []
    recipients, dupes = deduplicate_recipients(raw_recipients)
    enabled = [r for r in recipients if r.enabled]
    ambiguous = ledger.ambiguous_entries()
    lock_busy, lock_holder = check_run_lock_busy(config_dir / f".run-{year}.lock")

    counts: dict[str, int] = {}
    for entry in ledger.entries.values():
        st = str(entry.get("status", "unknown"))
        counts[st] = counts.get(st, 0) + 1

    blocked = ledger.blocked_phones()
    pending_count = sum(1 for r in enabled if r.phone_e164 not in blocked)

    if getattr(args, "json", False):
        payload = {
            "version": __version__,
            "year": year,
            "config_dir": str(config_dir),
            "data_dir": str(Path(args.data_dir)),
            "recipients_total": len(recipients),
            "recipients_enabled": len(enabled),
            "recipients_pending": pending_count,
            "duplicate_phones_in_csv": [{"phone_e164": p, "count": c} for p, c in dupes],
            "ledger_path": str(ledger.path),
            "ledger_counts": counts,
            "ambiguous_protected": sorted(ambiguous.keys()),
            "run_lock_active": lock_busy,
            "run_lock_holder": lock_holder,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"=== gmessages-nye-drip Status (Year {year}) ===")
    print(f"Config dir : {config_dir}")
    print(f"Data dir   : {Path(args.data_dir)}")
    print(f"Recipients : {len(enabled)} enabled / {len(recipients)} total ({pending_count} pending)")
    if dupes:
        print(f"Duplicates : {len(dupes)} duplicate phone(s) detected in recipients.csv")
    print(f"Ledger     : {ledger.path}")
    if counts:
        for st, cnt in sorted(counts.items()):
            print(f"  - {st}: {cnt}")
    else:
        print("  (no sends recorded yet)")
    if ambiguous:
        print(f"Warning    : {len(ambiguous)} in_flight/uncertain_sent contact(s) blocked from auto-retry")
    if lock_busy:
        print(f"Active run : YES ({lock_holder or 'lock held'})")
    return 0


def _resolve_headless(args: argparse.Namespace) -> bool:
    if getattr(args, "headless", False):
        return True
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return True
    return False


def cmd_pair(args: argparse.Namespace) -> int:
    data_dir = ensure_private_dir(Path(args.data_dir))
    profile_dir = data_dir / "chrome-profile"
    with GoogleMessagesDriver(profile_dir=profile_dir, headless=args.headless) as driver:
        ok = driver.pair(timeout_sec=args.timeout)
    return 0 if ok else 1


def cmd_check_session(args: argparse.Namespace) -> int:
    data_dir = ensure_private_dir(Path(args.data_dir))
    profile_dir = data_dir / "chrome-profile"
    with GoogleMessagesDriver(profile_dir=profile_dir, headless=_resolve_headless(args)) as driver:
        ok, detail = driver.wait_for_ready(timeout_sec=args.timeout)
    if ok:
        print(f"SESSION READY: {detail}")
        return 0
    print(f"SESSION NOT READY: {detail}", file=sys.stderr)
    return 1


def cmd_test_send(args: argparse.Namespace) -> int:
    config_dir = ensure_private_dir(Path(args.config_dir))
    data_dir = ensure_private_dir(Path(args.data_dir))
    profile_dir = data_dir / "chrome-profile"

    phone_e164, valid = normalize_phone(args.to, country_code=args.country_code)
    if not valid:
        print(f"Invalid phone number: {args.to}", file=sys.stderr)
        return 1

    year = args.year or default_target_year()
    templates = load_templates(config_dir)
    if args.message:
        msg = _format_template(args.message, args.first_name or "", year)
    else:
        rec = Recipient(
            enabled=True,
            phone_e164=phone_e164,
            first_name=args.first_name or "",
            full_name=args.first_name or phone_e164,
            phone_label="Mobile",
            tier=args.tier,
        )
        msg = assign_messages([rec], templates, year=year, seed=args.seed)[phone_e164]

    print(f"Target  : {phone_e164}")
    print(f"Message : {msg}")
    print(f"Mode    : {'UI DRY-RUN (will NOT click Send)' if args.ui_dry_run else 'LIVE SEND'}")

    with GoogleMessagesDriver(profile_dir=profile_dir, headless=_resolve_headless(args)) as driver:
        ok, detail = driver.wait_for_ready(timeout_sec=30)
        if not ok:
            print(f"Session check failed: {detail}", file=sys.stderr)
            return 1
        res = driver.send_one_message(
            phone_e164=phone_e164,
            message_text=msg,
            skip_if_draft=not args.force_overwrite_draft,
            skip_if_recent_outbound=False,
            ui_dry_run=args.ui_dry_run,
        )

    print(f"Result  : {res.status} — {res.detail}")
    return 0 if res.status in ("sent", "dry_run_ok") else 1


def _execute_drip_schedule(
    driver: Any,
    schedule: Sequence[ScheduledSend],
    ledger: StateLedger,
    abort_after: datetime.datetime,
    year: int,
    min_delay_sec: float = 20.0,
    max_consecutive_failures: int = 3,
    skip_if_draft: bool = True,
    skip_if_recent_outbound: bool = True,
    ui_dry_run: bool = False,
    now_fn: Callable[[], datetime.datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> dict[str, int]:
    """Execute scheduled sends with strict write-ahead idempotency and burst-pacing floor."""
    get_now = now_fn or (lambda: datetime.datetime.now().astimezone())
    do_sleep = sleep_fn or time.sleep
    get_mono = monotonic_fn or time.monotonic

    consecutive_failures = 0
    sent_count = 0
    skipped_count = 0
    failed_count = 0
    uncertain_count = 0
    seen_this_run: set[str] = set()
    last_send_mono: float | None = None

    for item in schedule:
        canon_phone = canonicalize_phone_key(item.recipient.phone_e164)
        # Double-send belt-and-suspenders guard: check in-memory set AND on-disk ledger state
        if canon_phone in seen_this_run or (not ui_dry_run and ledger.blocks_retry(canon_phone)):
            skipped_count += 1
            print(
                f"[GUARD] #{item.index}/{len(schedule)} {canon_phone} "
                "already completed/in_flight/seen; skipping to guarantee zero double-sends."
            )
            continue

        now_loop = get_now()
        if now_loop > abort_after:
            print(f"Reached --abort-after cutoff ({abort_after.isoformat(timespec='seconds')}); stopping cleanly.")
            break

        sleep_sec = (item.scheduled_at - now_loop).total_seconds()
        # Enforce minimum real inter-send spacing even if the previous browser send took longer than expected
        if not ui_dry_run and last_send_mono is not None and min_delay_sec > 0:
            elapsed_since_last = get_mono() - last_send_mono
            min_gap_rem = min_delay_sec - elapsed_since_last
            if min_gap_rem > sleep_sec:
                sleep_sec = min_gap_rem

        if sleep_sec > 0:
            print(
                f"[{now_loop.strftime('%H:%M:%S')}] Waiting {sleep_sec:.1f}s for "
                f"#{item.index}/{len(schedule)} ({item.recipient.first_name or canon_phone})..."
            )
            do_sleep(sleep_sec)

        # Re-check cutoff after sleep
        if get_now() > abort_after:
            print(f"Reached --abort-after cutoff ({abort_after.isoformat(timespec='seconds')}); stopping cleanly.")
            break

        seen_this_run.add(canon_phone)

        if not ui_dry_run:
            ledger.record_intent(
                phone_e164=canon_phone,
                message=item.message,
                first_name=item.recipient.first_name,
            )

        try:
            res = driver.send_one_message(
                phone_e164=canon_phone,
                message_text=item.message,
                skip_if_draft=skip_if_draft,
                skip_if_recent_outbound=skip_if_recent_outbound,
                ui_dry_run=ui_dry_run,
                target_year=year,
            )
        except Exception as exc:
            res = SendResult("failed", str(exc))

        if not ui_dry_run:
            ledger.record(
                phone_e164=canon_phone,
                status=res.status,
                message=item.message,
                first_name=item.recipient.first_name,
                error="" if res.status not in ("failed", "uncertain_sent") else res.detail,
                from_intent=True,
            )
            if res.status in ("sent", "uncertain_sent"):
                last_send_mono = get_mono()

        ts_now = get_now().strftime("%H:%M:%S")
        print(
            f"[{ts_now}] #{item.index}/{len(schedule)} {canon_phone} "
            f"({item.recipient.first_name or '-'}) -> {res.status} ({res.detail})"
        )

        if res.status in ("sent", "dry_run_ok"):
            sent_count += 1
            consecutive_failures = 0
        elif res.status == "uncertain_sent":
            uncertain_count += 1
            consecutive_failures += 1
            if consecutive_failures >= max_consecutive_failures:
                return {
                    "sent": sent_count,
                    "skipped": skipped_count,
                    "failed": failed_count,
                    "uncertain": uncertain_count,
                    "circuit_breaker": 1,
                }
        elif res.status.startswith("skipped"):
            skipped_count += 1
            consecutive_failures = 0
        else:
            failed_count += 1
            consecutive_failures += 1
            if consecutive_failures >= max_consecutive_failures:
                return {
                    "sent": sent_count,
                    "skipped": skipped_count,
                    "failed": failed_count,
                    "uncertain": uncertain_count,
                    "circuit_breaker": 1,
                }

    return {
        "sent": sent_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "uncertain": uncertain_count,
        "circuit_breaker": 0,
    }


def cmd_run(args: argparse.Namespace) -> int:
    if not args.dry_run:
        maybe_reexec_with_inhibit(args.no_inhibit)

    config_dir = ensure_private_dir(Path(args.config_dir))
    data_dir = ensure_private_dir(Path(args.data_dir))
    recipients_path = config_dir / "recipients.csv"
    if not recipients_path.exists():
        print(f"No recipients.csv found at {recipients_path}. Run import-contacts first.", file=sys.stderr)
        return 1

    now = datetime.datetime.now().astimezone()
    start_at = parse_local_datetime(args.start_at) if args.start_at else (
        parse_local_datetime(args.wait_until) if args.wait_until else now
    )
    abort_after = (
        parse_local_datetime(args.abort_after)
        if args.abort_after
        else start_at + datetime.timedelta(hours=4)
    )

    if now > abort_after and not args.dry_run:
        print(
            f"SAFETY CUTOFF: Current time ({now.isoformat(timespec='seconds')}) is past "
            f"--abort-after ({abort_after.isoformat(timespec='seconds')}). "
            "Refusing to send belated New Year messages. Pass --abort-after explicitly to override.",
            file=sys.stderr,
        )
        return 2

    year = args.year or default_target_year(start_at)
    templates = load_templates(config_dir)
    recipients = load_recipients_csv(recipients_path)
    if args.only:
        only_norm = canonicalize_phone_key(args.only)
        recipients = [r for r in recipients if canonicalize_phone_key(r.phone_e164) == only_norm]

    lock_path = config_dir / f".run-{year}.lock"
    run_lock: RunLock | None = None
    if not args.dry_run and not args.ui_dry_run:
        run_lock = RunLock(lock_path)
        try:
            run_lock.acquire()
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 3

    try:
        ledger = StateLedger(config_dir / f"state-{year}.json", year=year)
        blocked = ledger.blocked_phones()

        effective_start = max(now, start_at)
        schedule, warnings = build_schedule(
            recipients=recipients,
            templates=templates,
            start_at=effective_start,
            window_minutes=args.window_minutes,
            min_delay_sec=args.min_delay_sec,
            max_per_hour=args.max_per_hour,
            year=year,
            seed=args.seed,
            completed_phones=blocked,
            shuffle=not args.no_shuffle,
        )

        if args.limit and args.limit > 0:
            schedule = schedule[: args.limit]

        for w in warnings:
            print(f"[!] {w}")

        if not schedule:
            print("Nothing to send (all enabled recipients are already completed/protected or none enabled).")
            return 0

        if args.dry_run:
            print(f"[DRY-RUN] Would send {len(schedule)} message(s) starting {effective_start.isoformat(timespec='seconds')}:")
            for item in schedule:
                print(f"  {item.index:3d}. [{item.scheduled_at.strftime('%H:%M:%S')}] {item.recipient.phone_e164} -> {item.message}")
            return 0

        profile_dir = data_dir / "chrome-profile"
        with GoogleMessagesDriver(profile_dir=profile_dir, headless=_resolve_headless(args)) as driver:
            ok, detail = driver.wait_for_ready(timeout_sec=45)
            if not ok:
                msg = f"Cannot start drip run: {detail}"
                print(msg, file=sys.stderr)
                notify_desktop("gmessages-nye-drip failed", msg)
                return 1

            wait_target = parse_local_datetime(args.wait_until) if args.wait_until else start_at
            now_check = datetime.datetime.now().astimezone()
            if wait_target > now_check:
                wait_sec = (wait_target - now_check).total_seconds()
                print(f"Session verified OK! Waiting {wait_sec:.0f}s until {wait_target.isoformat(timespec='seconds')}...")
                while True:
                    rem = (wait_target - datetime.datetime.now().astimezone()).total_seconds()
                    if rem <= 0:
                        break
                    time.sleep(min(30.0, rem))

            notify_desktop(
                "gmessages-nye-drip started",
                f"Sending {len(schedule)} personalized New Year's texts over ~{args.window_minutes:g} min.",
            )

            stats = _execute_drip_schedule(
                driver=driver,
                schedule=schedule,
                ledger=ledger,
                abort_after=abort_after,
                year=year,
                min_delay_sec=args.min_delay_sec,
                max_consecutive_failures=args.max_consecutive_failures,
                skip_if_draft=not args.no_skip_if_draft,
                skip_if_recent_outbound=not args.no_skip_if_recent_outbound,
                ui_dry_run=args.ui_dry_run,
            )

            if stats["circuit_breaker"]:
                err_msg = (
                    f"Circuit breaker tripped after {args.max_consecutive_failures} consecutive failures/uncertain sends. "
                    "Check phone connectivity and resume with `gmessages-nye-drip run`."
                )
                print(err_msg, file=sys.stderr)
                notify_desktop("gmessages-nye-drip paused", err_msg)
                return 1

        summary = (
            f"Completed: {stats['sent']} sent, {stats['skipped']} skipped, "
            f"{stats['uncertain']} uncertain_sent, {stats['failed']} failed."
        )
        print(f"\n=== {summary} ===")
        notify_desktop("gmessages-nye-drip finished", summary)
        return 0
    finally:
        if run_lock is not None:
            run_lock.release()


# ---------------------------------------------------------------------------
# Pre-Flight / Validation Readiness Report (Pure Read-Only Audit)
# ---------------------------------------------------------------------------


def _find_template_placeholder_errors(text: str) -> list[str]:
    errors: list[str] = []
    if text.count("{") != text.count("}"):
        errors.append("unbalanced braces")
    for m in re.finditer(r"\{([^{}]*)\}", text):
        token = m.group(1)
        if token not in ALLOWED_TEMPLATE_PLACEHOLDERS:
            errors.append(f"unknown placeholder '{{{token}}}'")
    return errors


def _probe_chrome_binary() -> str | None:
    if Path("/opt/google/chrome/google-chrome").is_file():
        return "/opt/google/chrome/google-chrome"
    for cand in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def _probe_profile_lock_status(profile_dir: Path) -> tuple[str, str]:
    lock_file = profile_dir / "SingletonLock"
    if not lock_file.is_symlink():
        return "clear", ""
    try:
        target = os.readlink(lock_file)
    except OSError:
        return "unknown", "unreadable SingletonLock"
    if "-" not in target:
        return "unknown", target
    host_part, pid_part = target.rsplit("-", 1)
    if host_part != socket.gethostname():
        return "foreign", f"held on host {host_part} (PID {pid_part})"
    try:
        pid = int(pid_part)
        os.kill(pid, 0)
    except (ValueError, ProcessLookupError):
        return "stale", f"stale lock from dead PID {pid_part}"
    except PermissionError:
        return "busy", f"live process PID {pid_part}"
    return "busy", f"live process PID {pid_part}"


def run_preflight(
    config_dir: Path,
    data_dir: Path,
    start_at: datetime.datetime | None = None,
    window_minutes: float = 60.0,
    min_delay_sec: float = 20.0,
    max_per_hour: int = 110,
    year: int | None = None,
    seed: int = 2027,
    abort_after: datetime.datetime | None = None,
    check_systemd: bool = False,
    systemd_dir: Path | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Run a non-destructive pre-flight readiness audit across schedule, contacts, ledger & runtime."""
    now_dt = now or datetime.datetime.now().astimezone()
    target_start = start_at or (default_start_time() if now is None else default_start_time(now))
    target_year = year if year is not None else default_target_year(target_start)
    cutoff = abort_after or (target_start + datetime.timedelta(hours=4))

    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []

    def add_check(name: str, status: str, detail: str, data: dict[str, Any] | None = None) -> None:
        checks.append({"name": name, "status": status, "detail": detail, "data": data or {}})
        if status == "error":
            errors.append(f"{name}: {detail}")
        elif status == "warn":
            warnings.append(f"{name}: {detail}")

    # 1. Timezone / DST & Launch Window
    now_off = now_dt.utcoffset()
    start_off = target_start.utcoffset()
    local_at_start = target_start.astimezone()
    dst_transition = now_off != start_off
    secs_until = (target_start - now_dt).total_seconds()
    tz_data = {
        "now": now_dt.isoformat(timespec="seconds"),
        "start_at": target_start.isoformat(timespec="seconds"),
        "abort_after": cutoff.isoformat(timespec="seconds"),
        "target_year": target_year,
        "now_utc_offset": str(now_off),
        "start_utc_offset": str(start_off),
        "local_at_start_offset": str(local_at_start.utcoffset()),
        "dst_offset_differs_from_now": dst_transition,
        "seconds_until_start": round(secs_until, 1),
    }
    if now_dt > cutoff:
        add_check(
            "schedule_window",
            "error",
            f"Current time ({now_dt.isoformat(timespec='seconds')}) is past abort cutoff ({cutoff.isoformat(timespec='seconds')})",
            tz_data,
        )
    elif start_off != local_at_start.utcoffset():
        add_check(
            "schedule_window",
            "warn",
            f"start_at offset ({start_off}) differs from host local offset at launch ({local_at_start.utcoffset()}); verify timezone intent",
            tz_data,
        )
    else:
        add_check(
            "schedule_window",
            "ok",
            f"Launch {target_start.isoformat(timespec='seconds')} (T-{max(0.0, secs_until):.0f}s, year={target_year})",
            tz_data,
        )

    # 2. Directories & privacy permissions
    dir_issues: list[str] = []
    for lbl, dpath in (("config_dir", config_dir), ("data_dir", data_dir)):
        if dpath.exists():
            try:
                mode = dpath.stat().st_mode & 0o777
                if mode & 0o077:
                    dir_issues.append(f"{lbl} ({dpath}) has permissive mode {oct(mode)} (expected 0700)")
            except OSError:
                pass
    if dir_issues:
        add_check("directory_permissions", "warn", "; ".join(dir_issues))
    else:
        add_check("directory_permissions", "ok", f"config={config_dir} data={data_dir}")

    # 3. Templates validation
    user_templates_path = config_dir / "templates.json"
    default_templates_path = script_dir() / "templates.default.json"
    templates: dict[str, Any] | None = None
    tpl_source = str(user_templates_path) if user_templates_path.exists() else str(default_templates_path)
    try:
        if user_templates_path.exists():
            templates = json.loads(user_templates_path.read_text(encoding="utf-8"))
        elif default_templates_path.exists():
            templates = json.loads(default_templates_path.read_text(encoding="utf-8"))
        else:
            templates = load_templates(config_dir)
        if not isinstance(templates, dict):
            raise ValueError("templates.json root must be a JSON object")
    except Exception as exc:
        add_check("templates", "error", f"Failed to load templates ({tpl_source}): {exc}")
        templates = None

    deck_sizes: dict[str, int] = {}
    if templates is not None:
        tpl_errors: list[str] = []
        for tier in ("close", "general", "no_name"):
            deck = build_template_deck(templates, tier)
            deck_sizes[tier] = len(deck)
            if not deck:
                tpl_errors.append(f"empty deck '{tier}'")
            for entry in deck:
                errs = _find_template_placeholder_errors(entry)
                if errs:
                    tpl_errors.append(f"{tier}: {', '.join(errs)}")
                    break
        if tpl_errors:
            add_check("templates", "error", "; ".join(tpl_errors), {"source": tpl_source, "deck_sizes": deck_sizes})
        else:
            add_check(
                "templates",
                "ok",
                f"Valid decks (close={deck_sizes['close']}, general={deck_sizes['general']}, no_name={deck_sizes['no_name']})",
                {"source": tpl_source, "deck_sizes": deck_sizes},
            )

    # 4. Recipients CSV audit (duplicates, invalid phones, business flags, custom templates)
    recipients_path = config_dir / "recipients.csv"
    raw_recipients: list[Recipient] = []
    unique_recipients: list[Recipient] = []
    dupes: list[tuple[str, int]] = []
    if not recipients_path.exists():
        add_check("recipients_csv", "error", f"Missing {recipients_path}; run import-contacts first")
    else:
        try:
            raw_recipients = load_recipients_csv(recipients_path)
            unique_recipients, dupes = deduplicate_recipients(raw_recipients)
        except Exception as exc:
            add_check("recipients_csv", "error", f"Failed to parse {recipients_path}: {exc}")
        else:
            enabled_recs = [r for r in unique_recipients if r.enabled]
            invalid_enabled = []
            risky_enabled = []
            no_name_enabled = []
            bad_custom = []
            for r in enabled_recs:
                norm, valid = normalize_phone(r.phone_e164)
                if not valid or not norm.startswith("+"):
                    invalid_enabled.append(r.phone_e164)
                else:
                    safe_ok, safe_reason = evaluate_contact_safety(
                        phone_e164=norm,
                        is_valid_phone=valid,
                        full_name=r.full_name,
                        first_name=r.first_name,
                    )
                    if not safe_ok and safe_reason in ("shortcode_or_invalid", "toll_free_or_service"):
                        risky_enabled.append(f"{r.phone_e164}({safe_reason})")
                if not r.first_name.strip() and not r.custom_message.strip():
                    no_name_enabled.append(r.phone_e164)
                if r.custom_message.strip():
                    cerrs = _find_template_placeholder_errors(r.custom_message)
                    if cerrs:
                        bad_custom.append(f"{r.phone_e164}: {', '.join(cerrs)}")

            rec_data = {
                "path": str(recipients_path),
                "raw_rows": len(raw_recipients),
                "unique_total": len(unique_recipients),
                "enabled": len(enabled_recs),
                "disabled": len(unique_recipients) - len(enabled_recs),
                "duplicate_phones": [{"phone_e164": p, "count": c} for p, c in dupes],
                "invalid_enabled": invalid_enabled,
                "risky_enabled": risky_enabled,
                "no_name_enabled_count": len(no_name_enabled),
                "bad_custom_messages": bad_custom,
            }
            if not enabled_recs:
                add_check("recipients_csv", "error", "0 enabled recipients in recipients.csv", rec_data)
            elif invalid_enabled or bad_custom:
                parts = []
                if invalid_enabled:
                    parts.append(f"{len(invalid_enabled)} enabled contact(s) have invalid/non-E.164 phone numbers")
                if bad_custom:
                    parts.append(f"{len(bad_custom)} enabled contact(s) have malformed custom_message placeholders")
                add_check("recipients_csv", "error", "; ".join(parts), rec_data)
            elif dupes or risky_enabled:
                parts = []
                if dupes:
                    parts.append(f"{len(dupes)} duplicate phone(s) in recipients.csv (auto-collapsed at runtime)")
                if risky_enabled:
                    parts.append(f"{len(risky_enabled)} enabled contact(s) flagged toll-free/shortcode")
                add_check("recipients_csv", "warn", "; ".join(parts), rec_data)
            else:
                add_check(
                    "recipients_csv",
                    "ok",
                    f"{len(enabled_recs)} enabled / {len(unique_recipients)} unique contact(s) validated"
                    + (f" ({len(no_name_enabled)} using no_name fallback)" if no_name_enabled else ""),
                    rec_data,
                )

    # 5. State Ledger & RunLock idempotency audit
    ledger_path = config_dir / f"state-{target_year}.json"
    ledger: StateLedger | None = None
    blocked_phones: set[str] = set()
    try:
        ledger = StateLedger(ledger_path, year=target_year)
        blocked_phones = ledger.blocked_phones()
        ambiguous = ledger.ambiguous_entries()
        status_counts: dict[str, int] = {}
        for e in ledger.entries.values():
            st = str(e.get("status", "unknown"))
            status_counts[st] = status_counts.get(st, 0) + 1
        ledger_data = {
            "path": str(ledger_path),
            "exists": ledger_path.exists(),
            "counts": status_counts,
            "blocked_count": len(blocked_phones),
            "ambiguous_phones": sorted(ambiguous.keys()),
        }
        if ambiguous:
            add_check(
                "delivery_ledger",
                "warn",
                f"{len(ambiguous)} contact(s) in in_flight/uncertain_sent state (protected from duplicate auto-resend)",
                ledger_data,
            )
        else:
            add_check(
                "delivery_ledger",
                "ok",
                f"Ledger clean ({len(blocked_phones)} already completed/protected in state-{target_year}.json)",
                ledger_data,
            )
    except Exception as exc:
        add_check("delivery_ledger", "error", str(exc), {"path": str(ledger_path)})

    lock_busy, lock_holder = check_run_lock_busy(config_dir / f".run-{target_year}.lock")
    if lock_busy:
        add_check("run_lock", "error", f"Active live run holds lock ({lock_holder})")
    else:
        add_check("run_lock", "ok", "No overlapping live run lock detected")

    # 6. Schedule & Carrier/RCS Pacing Simulation
    if templates is not None and unique_recipients and ledger is not None:
        try:
            sched, sched_warns = build_schedule(
                recipients=unique_recipients,
                templates=templates,
                start_at=max(now_dt, target_start),
                window_minutes=window_minutes,
                min_delay_sec=min_delay_sec,
                max_per_hour=max_per_hour,
                year=target_year,
                seed=seed,
                completed_phones=blocked_phones,
            )
            unique_msgs = len({item.message for item in sched})
            span_min = (
                (sched[-1].scheduled_at - sched[0].scheduled_at).total_seconds() / 60.0
                if len(sched) >= 2
                else 0.0
            )
            pacing_data = {
                "pending": len(sched),
                "unique_messages": unique_msgs,
                "span_minutes": round(span_min, 2),
                "projected_finish": sched[-1].scheduled_at.isoformat(timespec="seconds") if sched else None,
                "warnings": sched_warns,
            }
            if sched_warns:
                add_check("pacing_simulation", "warn", "; ".join(sched_warns), pacing_data)
            else:
                add_check(
                    "pacing_simulation",
                    "ok",
                    f"{len(sched)} pending message(s), {unique_msgs}/{len(sched)} unique, {span_min:.1f} min span",
                    pacing_data,
                )
        except Exception as exc:
            add_check("pacing_simulation", "error", f"Schedule validation failed: {exc}")

    # 7. Browser / Chrome Profile Readiness (non-intrusive check)
    profile_dir = data_dir / "chrome-profile"
    chrome_bin = _probe_chrome_binary()
    try:
        import importlib.util

        pw_available = importlib.util.find_spec("playwright") is not None
    except Exception:
        pw_available = False
    profile_populated = profile_dir.is_dir() and any(
        (profile_dir / marker).exists() for marker in ("Default", "Local State", "First Run")
    )
    lock_state, lock_detail = _probe_profile_lock_status(profile_dir)
    rt_data = {
        "playwright_importable": pw_available,
        "chrome_binary": chrome_bin,
        "profile_dir": str(profile_dir),
        "profile_populated": profile_populated,
        "profile_lock": lock_state,
        "profile_lock_detail": lock_detail,
    }
    if lock_state == "busy":
        add_check("browser_profile", "error", f"Chrome profile locked by {lock_detail}", rt_data)
    elif not profile_populated:
        add_check(
            "browser_profile",
            "warn",
            f"Chrome profile at {profile_dir} is not paired yet (run `gmessages-nye-drip pair`)",
            rt_data,
        )
    elif not pw_available:
        add_check("browser_profile", "warn", "Playwright not found in active Python interpreter", rt_data)
    else:
        add_check(
            "browser_profile",
            "ok",
            f"Profile ready ({profile_dir}), lock={lock_state}, chrome={chrome_bin or 'playwright-chromium'}",
            rt_data,
        )

    # 8. Optional systemd timer/service consistency audit (never touches real user units in isolated /tmp runs)
    if check_systemd or systemd_dir is not None:
        u_dir = systemd_dir or _systemd_user_dir()
        svc_p = u_dir / f"{APP_NAME}.service"
        tmr_p = u_dir / f"{APP_NAME}.timer"
        if not svc_p.exists() or not tmr_p.exists():
            add_check(
                "systemd_units",
                "warn",
                f"Unit files not installed in {u_dir} (service={svc_p.exists()}, timer={tmr_p.exists()})",
            )
        else:
            svc_txt = svc_p.read_text(encoding="utf-8", errors="replace")
            tmr_txt = tmr_p.read_text(encoding="utf-8", errors="replace")
            m_cal = re.search(r"^OnCalendar=(.+)$", tmr_txt, re.MULTILINE)
            m_start = re.search(r"--start-at\s+(\S+)", svc_txt)
            cal_val = m_cal.group(1).strip() if m_cal else ""
            start_arg = m_start.group(1).strip().strip('"') if m_start else ""
            unit_data = {"service": str(svc_p), "timer": str(tmr_p), "on_calendar": cal_val, "exec_start_at": start_arg}
            if not cal_val or not start_arg:
                add_check("systemd_units", "warn", "Could not parse OnCalendar or --start-at from unit files", unit_data)
            else:
                try:
                    exec_dt = parse_local_datetime(start_arg)
                    tokens = cal_val.split()
                    if len(tokens) < 2:
                        raise ValueError(f"Malformed OnCalendar '{cal_val}'")
                    naive_cal = datetime.datetime.fromisoformat(f"{tokens[0]}T{tokens[1]}")
                    if len(tokens) >= 3:
                        tz_tok = tokens[2]
                        if tz_tok.upper() == "UTC":
                            cal_dt = naive_cal.replace(tzinfo=datetime.timezone.utc)
                        else:
                            cal_dt = naive_cal.replace(tzinfo=ZoneInfo(tz_tok))
                    else:
                        cal_dt = _attach_target_local_tz(naive_cal)
                    delta_sec = abs(
                        (
                            cal_dt.astimezone(datetime.timezone.utc)
                            - exec_dt.astimezone(datetime.timezone.utc)
                        ).total_seconds()
                    )
                    if delta_sec >= 1.0:
                        add_check(
                            "systemd_units",
                            "error",
                            f"Mismatch between timer OnCalendar='{cal_val}' ({cal_dt.isoformat(timespec='seconds')}) "
                            f"and service --start-at '{start_arg}' ({exec_dt.isoformat(timespec='seconds')})",
                            unit_data,
                        )
                    else:
                        add_check(
                            "systemd_units",
                            "ok",
                            f"Timer OnCalendar='{cal_val}' matches service --start-at '{start_arg}'",
                            unit_data,
                        )
                except Exception as exc:
                    add_check("systemd_units", "error", f"Invalid systemd schedule unit: {exc}", unit_data)

    overall = "not_ready" if errors else ("ready_with_warnings" if warnings else "ready")
    return {
        "version": __version__,
        "status": overall,
        "ready": not errors,
        "target_year": target_year,
        "start_at": target_start.isoformat(timespec="seconds"),
        "abort_after": cutoff.isoformat(timespec="seconds"),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
    }


def format_preflight_report(report: dict[str, Any]) -> str:
    lines = [
        f"=== gmessages-nye-drip Pre-Flight Readiness Report (v{report['version']}) ===",
        f"Overall Status : {report['status'].upper()} ({report['error_count']} error(s), {report['warning_count']} warning(s))",
        f"Target Launch  : {report['start_at']} (Year {report['target_year']}, Abort cutoff: {report['abort_after']})",
        "",
    ]
    badge_map = {"ok": "[ OK ]", "warn": "[WARN]", "error": "[FAIL]"}
    for chk in report["checks"]:
        badge = badge_map.get(chk["status"], "[INFO]")
        lines.append(f"  {badge} {chk['name']:22s} {chk['detail']}")
    return "\n".join(lines)


def cmd_preflight(args: argparse.Namespace) -> int:
    start_at = parse_local_datetime(args.start_at) if getattr(args, "start_at", None) else None
    abort_after = parse_local_datetime(args.abort_after) if getattr(args, "abort_after", None) else None
    systemd_dir = Path(args.systemd_dir) if getattr(args, "systemd_dir", None) else None
    report = run_preflight(
        config_dir=Path(args.config_dir),
        data_dir=Path(args.data_dir),
        start_at=start_at,
        window_minutes=getattr(args, "window_minutes", 60.0),
        min_delay_sec=getattr(args, "min_delay_sec", 20.0),
        max_per_hour=getattr(args, "max_per_hour", 110),
        year=getattr(args, "year", None),
        seed=getattr(args, "seed", 2027),
        abort_after=abort_after,
        check_systemd=bool(getattr(args, "check_systemd", False)),
        systemd_dir=systemd_dir,
    )
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_preflight_report(report))

    if report["error_count"] > 0:
        return 1
    if getattr(args, "strict", False) and report["warning_count"] > 0:
        return 1
    return 0


def _systemd_user_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "systemd" / "user"


def cmd_schedule_install(args: argparse.Namespace) -> int:
    start_at = parse_local_datetime(args.start_at) if args.start_at else default_start_time()
    wrapper_bin = shutil.which(APP_NAME)
    exec_cmd = [wrapper_bin] if wrapper_bin else [sys.executable, str(Path(__file__).resolve())]

    service_text, timer_text = render_systemd_units(
        exec_cmd=exec_cmd,
        start_at=start_at,
        window_minutes=args.window_minutes,
        min_delay_sec=args.min_delay_sec,
        max_per_hour=args.max_per_hour,
        seed=args.seed,
        env_vars=dict(os.environ),
    )

    if args.dry_run_unit:
        print("# --- gmessages-nye-drip.service ---")
        print(service_text)
        print("# --- gmessages-nye-drip.timer ---")
        print(timer_text)
        return 0

    unit_dir = _systemd_user_dir()
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_path = unit_dir / f"{APP_NAME}.service"
    timer_path = unit_dir / f"{APP_NAME}.timer"
    atomic_write_text(service_path, service_text, mode=0o644)
    atomic_write_text(timer_path, timer_text, mode=0o644)

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{APP_NAME}.timer"], check=True)
    print(f"Installed and enabled {timer_path}")
    print(f"Scheduled OnCalendar: {start_at.strftime('%Y-%m-%d %H:%M:%S')}")
    return 0


def cmd_schedule_status(_args: argparse.Namespace) -> int:
    res = subprocess.run(
        ["systemctl", "--user", "list-timers", "--all", f"{APP_NAME}.timer"],
        check=False,
    )
    return res.returncode


def cmd_schedule_remove(_args: argparse.Namespace) -> int:
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{APP_NAME}.timer"], check=False)
    unit_dir = _systemd_user_dir()
    for suffix in (".service", ".timer"):
        p = unit_dir / f"{APP_NAME}{suffix}"
        if p.exists():
            p.unlink()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"Removed {APP_NAME}.timer and {APP_NAME}.service")
    return 0


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Personalized Google Messages for Web holiday/New Year drip sender.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config-dir",
        default=str(default_config_dir()),
        help="Private directory for recipients.csv, templates.json, and state ledger",
    )
    parser.add_argument(
        "--data-dir",
        default=str(default_data_dir()),
        help="Private directory for persistent Chrome profile",
    )
    parser.add_argument(
        "--preflight",
        "--validate",
        dest="preflight_flag",
        action="store_true",
        help="Run non-destructive pre-flight / readiness validation report and exit",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output (for --preflight/--validate)")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as failures during --preflight/--validate")
    parser.add_argument("--check-systemd", action="store_true", help="Also inspect systemd --user timer/service units during --preflight")
    parser.add_argument("--systemd-dir", default=None, help="Override systemd unit directory for --preflight")

    sub = parser.add_subparsers(dest="command", required=False)

    # import-contacts
    p_imp = sub.add_parser("import-contacts", help="Import Google Contacts CSV or vCard (.vcf) into recipients.csv")
    p_imp.add_argument("input_file", help="Path to exported contacts.csv or contacts.vcf")
    p_imp.add_argument("--country-code", default="+1", help="Default country code for 10-digit local numbers (default: +1)")
    p_imp.add_argument("--prefer-nickname", action="store_true", help="Prefer Nickname over First Name when available")
    p_imp.add_argument("--merge", action="store_true", help="Merge into existing recipients.csv preserving prior edits")
    p_imp.set_defaults(func=cmd_import_contacts)

    # review
    p_rev = sub.add_parser("review", help="Launch localhost web checklist UI to curate recipients.csv")
    p_rev.add_argument("--port", type=int, default=8765, help="Localhost port (default: 8765)")
    p_rev.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")
    p_rev.add_argument("--year", type=int, default=None, help="Target New Year (default: upcoming Jan 1)")
    p_rev.add_argument("--seed", type=int, default=2027, help="Deterministic message variation seed")
    p_rev.add_argument("--window-minutes", type=float, default=60.0, help="Target send window in minutes")
    p_rev.add_argument("--min-delay-sec", type=float, default=20.0, help="Minimum inter-message safety floor")
    p_rev.add_argument("--max-per-hour", type=int, default=110, help="Carrier/RCS hourly safety cap")
    p_rev.set_defaults(func=cmd_review)

    # plan
    p_plan = sub.add_parser("plan", help="Preview shuffled randomized midnight schedule & personalized messages")
    p_plan.add_argument("--start-at", default=None, help="Start timestamp (ISO, default: upcoming Jan 1 00:05:00)")
    p_plan.add_argument("--window-minutes", type=float, default=60.0, help="Drip span in minutes (default: 60)")
    p_plan.add_argument("--min-delay-sec", type=float, default=20.0, help="Minimum delay between messages (default: 20)")
    p_plan.add_argument("--max-per-hour", type=int, default=110, help="Carrier/RCS safety threshold per hour (default: 110)")
    p_plan.add_argument("--year", type=int, default=None, help="Override {year} placeholder")
    p_plan.add_argument("--seed", type=int, default=2027, help="Deterministic shuffle & template seed")
    p_plan.add_argument("--no-shuffle", action="store_true", help="Keep recipients.csv order instead of shuffling")
    p_plan.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output schedule plan as JSON")
    p_plan.set_defaults(func=cmd_plan)

    # preflight / validate
    for sub_name, sub_help in (
        ("preflight", "Run comprehensive read-only pre-flight readiness & idempotency audit"),
        ("validate", "Alias for preflight readiness validation report"),
    ):
        p_pre = sub.add_parser(sub_name, help=sub_help)
        p_pre.add_argument("--start-at", default=None, help="Launch timestamp (ISO; default: upcoming Jan 1 00:05:00)")
        p_pre.add_argument("--abort-after", default=None, help="Safety cutoff ISO timestamp (default: start_at + 4 hours)")
        p_pre.add_argument("--window-minutes", type=float, default=60.0, help="Drip window in minutes (default: 60)")
        p_pre.add_argument("--min-delay-sec", type=float, default=20.0, help="Minimum delay between messages (default: 20)")
        p_pre.add_argument("--max-per-hour", type=int, default=110, help="Carrier/RCS hourly safety cap (default: 110)")
        p_pre.add_argument("--year", type=int, default=None, help="Override target campaign year")
        p_pre.add_argument("--seed", type=int, default=2027, help="Deterministic shuffle & template seed")
        p_pre.add_argument("--check-systemd", action="store_true", default=argparse.SUPPRESS, help="Also verify systemd --user timer/service units")
        p_pre.add_argument("--systemd-dir", default=argparse.SUPPRESS, help="Override systemd unit directory to inspect")
        p_pre.add_argument("--strict", action="store_true", default=argparse.SUPPRESS, help="Exit non-zero on warnings as well as errors")
        p_pre.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output machine-readable JSON readiness report")
        p_pre.set_defaults(func=cmd_preflight)

    # status
    p_stat = sub.add_parser("status", help="Show curated recipient counts and delivery ledger summary")
    p_stat.add_argument("--year", type=int, default=None, help="Target campaign year")
    p_stat.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output status summary as JSON")
    p_stat.set_defaults(func=cmd_status)

    # pair
    p_pair = sub.add_parser("pair", help="Open Chrome to pair Google Messages for Web into persistent profile")
    p_pair.add_argument("--timeout", type=int, default=300, help="Pairing wait timeout in seconds (default: 300)")
    p_pair.add_argument("--headless", action="store_true", help="Run headless (not recommended for pairing)")
    p_pair.set_defaults(func=cmd_pair)

    # check-session
    p_chk = sub.add_parser("check-session", help="Verify persistent Google Messages for Web session is connected")
    p_chk.add_argument("--timeout", type=int, default=30, help="Timeout in seconds (default: 30)")
    p_chk.add_argument("--headless", action="store_true", help="Run browser in headless mode")
    p_chk.set_defaults(func=cmd_check_session)

    # test-send
    p_test = sub.add_parser("test-send", help="Send (or UI-dry-run) a single test message to verify end-to-end flow")
    p_test.add_argument("--to", required=True, help="Recipient phone number (test with your own number first!)")
    p_test.add_argument("--country-code", default="+1", help="Default country code (default: +1)")
    p_test.add_argument("--first-name", default="", help="Optional first name for template rendering")
    p_test.add_argument("--tier", choices=("general", "close"), default="general", help="Template tier")
    p_test.add_argument("--message", default=None, help="Optional explicit message text")
    p_test.add_argument("--year", type=int, default=None, help="Target year for {year}")
    p_test.add_argument("--seed", type=int, default=2027, help="Template selection seed")
    p_test.add_argument("--ui-dry-run", action="store_true", help="Open thread & type message, then clear without sending")
    p_test.add_argument("--force-overwrite-draft", action="store_true", help="Send even if an existing draft is in composer")
    p_test.add_argument("--headless", action="store_true", help="Run browser in headless mode")
    p_test.set_defaults(func=cmd_test_send)

    # run
    p_run = sub.add_parser("run", help="Execute the jittered New Year's drip campaign")
    p_run.add_argument("--start-at", default=None, help="Schedule anchor timestamp (ISO; defaults to now or --wait-until)")
    p_run.add_argument("--wait-until", default=None, help="Pre-check session now, then sleep until this ISO timestamp")
    p_run.add_argument("--abort-after", default=None, help="Safety cutoff ISO timestamp (default: start_at + 4 hours)")
    p_run.add_argument("--window-minutes", type=float, default=60.0, help="Drip window in minutes (default: 60)")
    p_run.add_argument("--min-delay-sec", type=float, default=20.0, help="Minimum inter-message safety floor (default: 20)")
    p_run.add_argument("--max-per-hour", type=int, default=110, help="Carrier/RCS safety cap per hour (default: 110)")
    p_run.add_argument("--year", type=int, default=None, help="Target year for templates & state ledger")
    p_run.add_argument("--seed", type=int, default=2027, help="Deterministic shuffle & template seed")
    p_run.add_argument("--no-shuffle", action="store_true", help="Disable contact order shuffling")
    p_run.add_argument("--dry-run", action="store_true", help="Print schedule without opening browser")
    p_run.add_argument("--ui-dry-run", action="store_true", help="Open threads in browser & rehearse typing without clicking Send")
    p_run.add_argument("--limit", type=int, default=0, help="Optional cap on number of messages to send in this run")
    p_run.add_argument("--only", default=None, help="Filter run to a single phone number")
    p_run.add_argument("--max-consecutive-failures", type=int, default=3, help="Circuit breaker threshold (default: 3)")
    p_run.add_argument("--no-skip-if-draft", action="store_true", help="Disable existing-draft protection")
    p_run.add_argument("--no-skip-if-recent-outbound", action="store_true", help="Disable recent outbound Happy New Year dedupe")
    p_run.add_argument("--no-inhibit", action="store_true", help="Do not wrap execution with systemd-inhibit")
    p_run.add_argument("--headless", action="store_true", help="Run browser in headless mode")
    p_run.set_defaults(func=cmd_run)

    # schedule-install
    p_si = sub.add_parser("schedule-install", help="Install & enable systemd --user timer for midnight NYE")
    p_si.add_argument("--start-at", default=None, help='Trigger timestamp (default: upcoming "YYYY-01-01 00:05:00")')
    p_si.add_argument("--window-minutes", type=float, default=60.0, help="Drip window in minutes (default: 60)")
    p_si.add_argument("--min-delay-sec", type=float, default=20.0, help="Minimum delay between messages (default: 20)")
    p_si.add_argument("--max-per-hour", type=int, default=110, help="Carrier/RCS hourly safety cap (default: 110)")
    p_si.add_argument("--seed", type=int, default=2027, help="Deterministic template & order seed")
    p_si.add_argument("--dry-run-unit", action="store_true", help="Print generated unit files without installing")
    p_si.set_defaults(func=cmd_schedule_install)

    # schedule-status
    p_ss = sub.add_parser("schedule-status", help="Show active systemd --user timer status")
    p_ss.set_defaults(func=cmd_schedule_status)

    # schedule-remove
    p_sr = sub.add_parser("schedule-remove", help="Disable and remove systemd --user timer & service")
    p_sr.set_defaults(func=cmd_schedule_remove)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "preflight_flag", False) and not getattr(args, "command", None):
            return int(cmd_preflight(args))
        if not getattr(args, "command", None):
            parser.print_help()
            return 2
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

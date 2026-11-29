"""The memory vault (Release 3.2a, spec 19.1 and 19.2): one Obsidian-compatible Markdown folder per person, written
only by the app from Postgres, plus its index (vault_notes, tsvector) and link graph (vault_links) in Postgres.

Postgres stays the source of truth; the folder and the index are a projection that `rebuild` recreates byte for byte.
- Who: only an owner with users.vault_enabled (and not disabled; Release 3.4: never a member). For anyone else
  nothing is written, and the hourly reconcile removes what is there.
- What (code, not policy): the kinds in KINDS only. Active memory notes, live Documents, active playbooks, approved
  morning plans and posted evening reports (while their Daily conversation is not archived), tracker reply excerpts
  (agent reports), and link targets: the registry's main agents, the ventures (channels) and people named in the
  owner's own memory notes. Never mail, Cash, attachments, chat transcripts, cards, credentials, push or audit rows: there is
  no loader for them.
- Filters (filter_body) on every title and body: a card or bank number (6.1 rule 3, Luhn/IBAN) or a secret pattern
  refuses the note (no file; a vault_refusals row with the reason); money amounts become [amount], email addresses
  [email] and the owner's personal terms [personal]. Unreadable personal terms write nothing (fail closed).
- Front-matter (FRONT_KEYS) is fixed by the app with the 3.1 trust label; `## Links` is resolved by code
  (resolve_links: registry names, the channel's venture, D:/T:/M: citations, the owner's own names; no model). The
  body cannot forge either: "[[" and a "## Links" heading inside a body are defanged.
- Paths: <vault dir>/<user id>/<folder>/<kind>-<12 hex>.md, never a title; folders 0750, files 0640 (group uacc-graph:
  the graph job's own user reads the vault, nobody else), written atomically
  (temp file + rename), at most MAX_NOTE_BYTES (a longer body is cut with CUT_MARK).
- When: the write-through hooks (hook, hook_thread, hook_playbooks, purge_user) run after the row's own commit, each
  in its own transaction, and never raise: a vault failure is logged and the request goes on. The scheduler runs
  reconcile_all every RECONCILE_EVERY_S. Every note written or removed adds to the `dirty` count (vault_state, and
  the marker <vault dir>/<user id>/.dirty that the graph job reads, read-only); the app never runs Graphify.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import UUID

from . import channels, instance, policy
from .timeutil import TZ_LABEL, at_local, to_local

log = logging.getLogger("uacc.memvault")

VAULT_DIR: Path | None = None  # configure() sets these from settings (tests: a tmp_path)
GRAPH_DIR: Path | None = None
GRAPHIFY: Path | None = None  # UACC_GRAPHIFY: unset = the baseline graph only (nothing imported, nothing folded)
GRAPH_SCHEMA: str | None = None  # UACC_GRAPH_SCHEMA: the graph.json graph.schema_version the import accepts
# Shown in Settings; the unit enforces them. nightly_hour: local hour of the nightly run (at :30).
GRAPH_LIMITS = {"notes_per_run": 200, "runs_per_day": 3, "model": "qwen3:4b", "nightly_hour": 3}
RECONCILE_EVERY_S = 3600
MAX_NOTE_BYTES = 256 * 1024
CUT_MARK = "[cut: the rest is in the app]"
TITLE_CHARS = 200
AMOUNT = "[amount]"  # what the writer puts in place of a money figure
_NS = uuid.UUID("2b5f6f0e-7c43-4b8e-9b1e-3a2d1c0e9f71")  # namespace of the deterministic note ids

KINDS = ("memory", "document", "playbook", "plan", "report", "agent_report", "agent", "venture", "person")
ROW_KINDS = ("memory", "document", "playbook", "plan", "report", "agent_report")
STUB_KINDS = ("agent", "venture", "person")
PREFIX = {"memory": "memory", "document": "document", "playbook": "playbook", "plan": "plan", "report": "report",
          "agent_report": "agent-report", "agent": "agent", "venture": "venture", "person": "people"}
FOLDER = {"memory": "memory", "document": "documents", "playbook": "playbooks", "plan": "daily", "report": "daily",
          "agent_report": "reports", "agent": "agents", "venture": "ventures", "person": "people"}
DB_TABLE = {"memory": "orchestrator_memory", "document": "documents", "playbook": "playbooks", "plan": "proposals",
            "report": "orchestrator_turns", "agent_report": "tasks", "agent": "registry", "venture": "ventures",
            "person": "owner_names"}
FRONT_KEYS = ("id", "kind", "title", "trust", "untrusted", "source", "agent", "ventures", "channel", "created",
              "updated", "version", "db")
TRUSTS = ("VERIFIED", "OWNER-CONFIRMED", "AGENT-REPORTED", "UNKNOWN")
VENTURES = {slug: title for slug, title in channels.DEFAULTS.items() if slug != "general"}  # the ventures (channels)
_VENTURE_OF = {iid: slug for slug, iid in channels.MAIN_AGENT_INTEGRATIONS.items()}  # integration -> venture
EVENING_HEAD = "This is the unattended 18:00 evening report run"  # daily_runs.EVENING_HEAD (a test keeps them equal)
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)  # index timestamps of stubs (their files carry none)
_LINK_ORDER = {"agent": 0, "venture": 1, "person": 2, "cites": 3}
_CITE_KIND = {"D": "document", "M": "memory", "T": "agent_report"}

# --- filters (6.1 hard rules, spec 19.1) ----------------------------------------------------------------------------

_SECRET_CS = re.compile(
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}|\b[sr]k_(?:live|test)_[A-Za-z0-9]{8,}|\bgh[pousr]_[A-Za-z0-9]{8,}"
    r"|\bgithub_pat_|\bglpat-[A-Za-z0-9_-]{16,}|\b(?:AKIA|ASIA)[0-9A-Z]{12,}|-----BEGIN"
    r"|\bxox[abposr]-[A-Za-z0-9-]{8,}|\bAIza[0-9A-Za-z_-]{30,}|\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}"
    r"|\b\d{8,10}:AA[A-Za-z0-9_-]{20,}"  # Telegram bot token
    # HuggingFace, npm, SendGrid, Perplexity (Task 1 review Q3)
    r"|\b(?:hf|npm)_[A-Za-z0-9]{30,}|\bSG\.[\w-]{16,}\.[\w-]{16,}|\bpplx-[A-Za-z0-9]{32,}"
    # a password inside a URL: scheme://user:pass@host (Q4; explicit, not left to the email redaction)
    r"|\b[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]*:[^\s/@]+@")
# A key word as (part of) an identifier, then ":" or "=": DB_PASSWORD=, access_token:, "password": , OPENAI_KEY=.
# `_` counts as a separator (no \b, which treats _ as a letter); bare "pass"/"key"/"pw" only after `_`.
_SECRET_KV = re.compile(
    r"(?:(?<![A-Za-z])(?:password|passwd|passcode|passphrase|pwd|secret|api[_-]?key|private[_-]?key"
    r"|access[_-]?key|credentials?)|(?<=_)(?:pass|key|pw))[\"']?\s*[:=]"
    # "token" as an identifier part (ACCESS_TOKEN, X-Auth-Token), directly before "=", or with a token-looking value;
    # "Design token: brand blue" is not a secret (fix round 2, R5)
    r"|(?<=[_-])token[\"']?\s*[:=]|(?<![A-Za-z])token[\"']?="
    r"|(?<![A-Za-z])token[\"']?\s*[:=]\s*[\"']?(?:(?=[^\s\"',;]*\d)[^\s\"',;]{6,}|[^\s\"',;]{20,})",
    re.IGNORECASE)
_SECRET_CI = re.compile(
    r"(?<![A-Za-z])api[_-]?key|\bapp[ -]?passwords?\b|\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"
    r"|\bbasic\s+[A-Za-z0-9+/]{12,}={0,2}|\b(?:set-)?cookie\s*:\s*[^\s=;]+=[^\s;]{6,}"
    # a password word then a password-looking value (letters and a digit, 6+ chars) (Task 1 review Q3): after
    # password/passwd/pwd/pw bare or with ":"/"=" ("pw hunter2"); after "pass" only with ":"/"=" ("Pass: Tr0ub4dor&3")
    # or a login cue before it ("login sam pass hunter2"), so the verb stays ("pass ISO27001 audit", Task 2 I4)
    r"|(?:\b(?:password|passwd|pwd|pw)\b\s*[:=]?|\bpass\b\s*[:=]|\b(?:login|user|username)\s+\S+\s+pass\b\s*[:=]?)"
    r"\s*[\"']?(?=[^\s\"']*\d)(?=[^\s\"']*[A-Za-z])[^\s\"']{6,}",
    re.IGNORECASE)
# A Google app password: a real label (whole words) closely followed by four groups of four letters, with spaces,
# dashes or nothing between them (fix round 2, R1: "Sam approved the plan, will send them" is not one).
# Fix round 3 (R1b): the label in any case, the four groups lowercase (as Google shows them) and ending the token
# (no fifth word, no longer word); all caps only right after an explicit "app password".
_PW_GROUPS = r"(?<![A-Za-z])[a-z]{4}(?:[ -]?[a-z]{4}){3}(?![ -]?[A-Za-z])"
_PW_GROUPS_TIGHT = r"(?<![A-Za-z])[a-z]{4}(?:-?[a-z]{4}){3}(?![ -]?[A-Za-z])"  # dashed or unspaced only
_PW_CAPS = r"(?<![A-Za-z])[A-Z]{4}(?:[ -]?[A-Z]{4}){3}(?![ -]?[A-Za-z])"
_APP_LABEL = r"(?i:\bapp[ -]?(?:passwords?|pass|pw)\b)"
_MAIL_LABEL = r"(?i:\b(?:gmail|google|smtp|imap)\b)"
_APP_PW = re.compile(
    # "app password" / "app pw" / "app pass", up to three words, an optional ":" or "=", the password
    rf"{_APP_LABEL}(?:\s+\S+){{0,3}}?\s*[:=]?\s*[\"']?(?:{_PW_GROUPS}|{_PW_CAPS})"
    # "password:" / "pass =" / "pw:" / "login:", then the password
    rf"|(?i:\b(?:password|passwd|pass|pw|login)\b)\s*[:=]\s*[\"']?{_PW_GROUPS}"
    # a bare mail label: up to three words then ":" or "=", or a line break, before the password ...
    rf"|{_MAIL_LABEL}(?:\s+\S+){{0,3}}?\s*(?:[:=]|[ \t]*\n)\s*[\"']?{_PW_GROUPS}"
    # ... or directly followed by a dashed or unspaced one ("gmail abcd-efgh-ijkl-mnop")
    rf"|{_MAIL_LABEL}\s+[\"']?{_PW_GROUPS_TIGHT}"
    # the label after the password: "abcd efgh ijkl mnop <- gmail", "... (gmail)"
    rf"|{_PW_GROUPS}\s*(?:<-+|-+>|[(:=\u2014-])\s*(?:{_MAIL_LABEL}|{_APP_LABEL})")
_MOBILE = re.compile(r"(?<![\d+.])(?:\+?63[\s.-]?|0)9\d{2}[\s.-]?\d{3}[\s.-]?\d{4}(?![\d.]\d)")  # PH mobile numbers
# ...which next to an e-wallet word are a payment account (fix round 2b): refused like bank details
# "Maya" is also a name ("Maya 0900 000 0001 is the new intern"): it counts only after send/pay/transfer/my/via/to
_EWALLET = (r"(?i:\b(?:g-?cash|paymaya|coins\.ph|grab ?pay|shopee ?pay|e-?wallet)\b"
            r"|\b(?:send|pay|paid|transfer(?:red)?|my|via|thru|through|to|sa)\s+(?:\S+\s+){0,2}?maya\b"
            r"|\bmaya\s+(?:no\.?|number|account|acct|wallet)\b)")
_EWALLET_NUMBER = re.compile(rf"{_EWALLET}.{{0,30}}?{_MOBILE.pattern}|{_MOBILE.pattern}.{{0,30}}?{_EWALLET}",
                             re.DOTALL)
# Vault-only, stricter than policy (whose patterns gate sends and keep their own false-positive budget).
_CARD_VAULT = re.compile(r"(?<!\d)\d(?:[ ./-]{0,2}\d){12,18}(?!\d)")
_BANK_VAULT = re.compile(
    r"(?i:\b(?:bpi|bdo|metrobank|unionbank|landbank|gcash|g-cash|paymaya|security ?bank|rcbc|pnb|chinabank"
    r"|eastwest|psbank|savings|checking|acct|a/c|account\s*(?:no\.?|num(?:ber)?|#))).{0,30}?(?<!\d)\d(?:[ -]?\d){9,15}(?!\d)"
    r"|(?<!\d)\d(?:[ -]?\d){9,15}(?!\d).{0,30}?(?i:\b(?:bpi|bdo|metrobank|unionbank|landbank|gcash|paymaya|savings"
    r"|checking|acct)\b)", re.DOTALL)
_NUM = r"\d(?:[\d,]|\.(?=\d)|\s(?=\d{3}(?!\d)))*"
_MULT = r"(?:\s?(?:k|m|b|bn|mn|million|billion|thousand)\b)?"
_NUMWORD = (r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen"
            r"|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand"
            r"|million|billion)")
_WORDS = rf"{_NUMWORD}(?:[\s-]+(?:and[\s-]+)?{_NUMWORD})*\b"
_CODES = (r"PHP|Php|USD|US\$|EUR|GBP|SGD|JPY|AUD|CAD|NZD|INR|HKD|CHF|CNY|RMB|MYR|KRW|THB|IDR|VND|AED|SAR|QAR|TWD"
          r"|Rs\.?")
_MONEY_VAULT = re.compile(
    rf"[₱$€£¥₹]\s?-?\s?(?:{_NUM}|\.\d+){_MULT}"
    rf"|\b(?:{_CODES})\s*[:.]?\s*-?\s?{_NUM}{_MULT}"
    rf"|\bP\s?\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?{_MULT}|\bP\d+(?:\.\d+)?\s?(?:k|m|b|M|K|B)\b"
    rf"|{_NUM}{_MULT}\s?(?:[€£¥₹]|(?:pesos?|php|usd|dollars?|euros?|eur|rupees?)\b)"
    rf"|{_NUM}\s?(?:million|billion|trillion)\b"
    rf"|\bP\d{{4,}}(?:\.\d+)?\b"  # P50000 (fix round 2, R2)
    rf"|(?:\b(?:{_CODES}|P)|[₱$€£¥₹])\s*[:.]?\s*{_WORDS}"  # Php fifty thousand
    rf"|\b{_WORDS}\s+(?:pesos?|dollars?|euros?|rupees?|php|usd)\b", re.IGNORECASE)
# The other end of a range next to a redacted amount: "Php 1,000-2,000", "1,000-2,000 pesos", "PHP 5k to 10k" (Q5)
_RANGE_SEP = r"\s*(?:-|\u2013|\u2014|to)\s*"
_RANGE_AFTER = re.compile(rf"\[amount\]{_RANGE_SEP}(?:[₱$€£¥₹]\s?)?{_NUM}{_MULT}", re.IGNORECASE)
_RANGE_BEFORE = re.compile(rf"(?<![\w.]){_NUM}{_MULT}{_RANGE_SEP}\[amount\]", re.IGNORECASE)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_CITE = re.compile(r"\b([DMT]):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.IGNORECASE)
_NAME_LEAD = frozenset("""call email ask tell meet send the our my we remind follow check met with and but if when
please also then for from to on at in by this that""".split())


def _norm(text: str) -> str:
    """NFKC (full-width letters become plain ones) with format characters (zero-width spaces...) removed, so a
    variant cannot slip past the patterns. The vault stores the normalised text."""
    text = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _redact_terms(text: str, terms: list[str]) -> str:
    for term in sorted(policy.usable_terms([_norm(t) for t in terms]), key=len, reverse=True):
        if policy._mostly_digits(term):
            needle = re.sub(r"\D", "", term)
            if needle:
                text = policy._DIGIT_RUN.sub(
                    lambda m: "[personal]" if needle in re.sub(r"\D", "", m.group()) else m.group(), text)
        else:  # whole words; between words any whitespace, dash, dot or underscore ("Maria-Santos")
            words = r"[\s._-]+".join(re.escape(w) for w in term.split())
            text = re.sub(rf"(?<!\w){words}(?!\w)", "[personal]", text, flags=re.IGNORECASE)
    return text


def _has_app_password(text: str) -> bool:
    return bool(_APP_PW.search(text))


def _luhn_card(text: str) -> bool:
    for m in _CARD_VAULT.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and policy._luhn_ok(digits):
            return True
    return False


def looks_secret(text: str) -> bool:
    """Whether the text holds a key, token, password, app password or PEM block: filter_body's 'secret' refusal (Release
    3.9: also for a Pond agent's fields, skills and the sandbox text Pond writes)."""
    check = _UUID.sub(" ", _norm(text))
    return bool(_SECRET_CS.search(check) or _SECRET_KV.search(check) or _SECRET_CI.search(check)
                or _has_app_password(check))


def filter_body(text: str, personal_terms: list[str]) -> tuple[str | None, str | None]:
    """(filtered text, None), or (None, reason) when the note must be refused: 'secret' (a key, token, password,
    app password or PEM block), 'card_number', 'bank_details', or 'personal_info' (a personal term that could not be
    redacted). Amounts become [amount], email addresses [email], personal terms [personal]."""
    text = _norm(text)
    check = _UUID.sub(" ", text)  # citation ids are not card numbers
    if looks_secret(text):
        return None, "secret"
    # Cards, e-wallet numbers and the vault's bank rule see phone numbers as they are (fix round 3, M-a: "BDO
    # 0900-000-0001 savings" is an account); only policy's looser bank rule runs with them masked (R5: "account
    # manager 0900 000 0001" is a phone).
    if "card_number" in policy.hard_rule_violations(check, []) or _luhn_card(check):
        return None, "card_number"
    if _EWALLET_NUMBER.search(check) or _BANK_VAULT.search(check):
        return None, "bank_details"
    if "bank_details" in policy.hard_rule_violations(_MOBILE.sub(" ", check), []):
        return None, "bank_details"
    out = _redact_terms(text, personal_terms)
    out = _MONEY_VAULT.sub("[amount]", out)
    out = policy._MONEY.sub("[amount]", out)
    out = _RANGE_BEFORE.sub("[amount]", _RANGE_AFTER.sub("[amount]", out))
    out = policy._EMAIL.sub("[email]", out)
    terms = [_norm(t) for t in personal_terms]
    if policy.usable_terms(terms) and policy._has_personal_term(_UUID.sub(" ", out), terms):
        return None, "personal_info"
    return out, None


# --- notes ---------------------------------------------------------------------------------------------------------

@dataclass
class Note:
    """front: the FRONT_KEYS values; body: the text (filtered before rendering); links: [{to_id, label, stem,
    alias}] rendered under `## Links` (resolved by code)."""
    front: dict
    body: str
    links: list[dict] = field(default_factory=list)


def note_id(user_id, kind: str, db_id) -> UUID:
    return uuid.uuid5(_NS, f"{UUID(str(user_id))}/{kind}/{db_id}")


def stem(kind: str, nid: UUID) -> str:
    return f"{PREFIX[kind]}-{nid.hex[:12]}"


def _clean(text, limit: int | None = None) -> str:
    text = "".join(" " if ch in "\r\n\t" else ch for ch in str(text or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp"))
    text = " ".join(text.split())
    return text[:limit] if limit else text


def _when(dt) -> str | None:
    return to_local(dt).isoformat(timespec="seconds") if isinstance(dt, datetime) else None


def _trust_of_document(row: dict) -> tuple[str, bool]:
    if row["untrusted"]:
        return "UNKNOWN", True  # connector, Chat or attachment text until "written by me"
    if row["source"] == "loki":
        return "UNKNOWN", False
    return "OWNER-CONFIRMED", False  # written by the owner, or marked "written by me"


def note_for(row_kind: str, row: dict) -> Note:
    """The note for one source row (as the loaders return it: the table's columns plus `agent`, `channel`,
    `ventures`, `user_id` and, for plan/report, `day`). Pure; the body is not filtered yet and links are empty."""
    if row_kind not in KINDS:
        raise ValueError(f"unknown vault kind {row_kind!r}")
    agent, untrusted, version = row.get("agent"), False, 1
    created, updated = row.get("created_at"), row.get("updated_at") or row.get("created_at")
    if row_kind == "memory":
        title, body, trust = row["content"].split("\n")[0][:80], row["content"], "OWNER-CONFIRMED"
        source = "owner" if row.get("origin") == "owner" else "loki, confirmed by owner"
    elif row_kind == "document":
        title, body, version, source = row["title"], row["body"], row["version"], row["source"]
        trust, untrusted = _trust_of_document(row)
    elif row_kind == "playbook":
        title, body, version = f"Playbook: {agent} v{row['version']}", row["text"], row["version"]
        trust, source = "OWNER-CONFIRMED", "playbook card"
    elif row_kind == "plan":
        title, trust, source = f"Morning plan {row['day']}", "OWNER-CONFIRMED", "morning plan card"
        body = "\n\n".join(f"## {name}\n" + "\n".join(f"{n}. {t}" for n, t in items) if items else f"## {name}\n(no items)"
                           for name, items in row["plan"]) or "(no items)"
    elif row_kind == "report":
        # Fix round 1 (I3): app data only (plan items with their status, the day's instructions with their tracker
        # state, counts, agent names, the date), never the orchestrator's own words: those may quote mail.
        title, body, trust, source = f"Evening report {row['day']}", row["summary"], "AGENT-REPORTED", "evening report"
        agent = ", ".join(row.get("agents") or []) or "agents"
    elif row_kind == "agent_report":
        # Ruling M6 (owner decision, fix round 1b): the reply is the agent's text: AGENT-REPORTED, untrusted, the
        # agent as its source, whatever the tracker says. The owner's verification is the app's own record: one line, not a label.
        title = f"{agent}: {row['title']}"
        record = f"Verified by {instance.owner()}" if row.get("verification_status") == "verified" else \
            f"Tracker: {row.get('verification_status') or 'not reviewed'}".replace("_", " ")
        body = f"Instruction: {row['title']}\n{record} (app record)\n\nReply (agent-reported):\n{row['result_excerpt']}"
        trust, untrusted, source = "AGENT-REPORTED", True, agent or "agent"
    elif row_kind == "agent":
        title, trust, source = row["name"], "VERIFIED", "registry"
        body = f"{row['name']}: the main agent of {row['integration_name']}."
        agent, created, updated = row["name"], None, None
    elif row_kind == "venture":
        title, trust, source = row["title"], "VERIFIED", "channels"
        body, created, updated = f"Venture {row['title']} (#{row['slug']}).", None, None
    else:  # person
        title, trust, source = row["name"], "OWNER-CONFIRMED", "owner notes"
        body, created, updated = f"{row['name']}, named in the owner's own memory notes.", None, None
    db_id = str(row["id"])
    nid = note_id(row["user_id"], row_kind, db_id)
    front = {"id": str(nid), "kind": row_kind, "title": _clean(title, TITLE_CHARS) or "(untitled)", "trust": trust,
             "untrusted": bool(untrusted), "source": source, "agent": agent,
             "ventures": sorted(set(row.get("ventures") or [])), "channel": row.get("channel"),
             "created": _when(created), "updated": _when(updated), "version": int(version or 1),
             "db": f"{DB_TABLE[row_kind]}/{db_id}"}
    return Note(front=front, body=body or "")


_LINKS_HEAD = re.compile(r"^(\s{0,3}#{1,6}\s*links\b)(?! \(text\))", re.IGNORECASE | re.MULTILINE)
_LINKS_SETEXT = re.compile(r"^(\s{0,3}links\b[^\n]*?)(?<! \(text\))(\s*\n\s{0,3}(?:-+|=+)\s*$)",
                           re.IGNORECASE | re.MULTILINE)
# Every Markdown or HTML link whose target is not a web or mail address is broken (fix round 2, R3: Obsidian also
# resolves extensionless and URL-encoded targets such as agent-0123456789ab or agent-1%2Emd).
_WEB = r"(?:https?://|mailto:)"
_MD_LINK = re.compile(rf"\]\((?!\s*<?{_WEB})", re.IGNORECASE)
_MD_REF = re.compile(rf"^(\s{{0,3}})(\[[^\]\n]+\]:\s*(?!<?{_WEB})\S)", re.IGNORECASE | re.MULTILINE)
_HREF = re.compile(rf"\b(href|src)(\s*=\s*[\"']?(?!{_WEB}))", re.IGNORECASE)
_AUTOLINK = re.compile(rf"<(?!{_WEB}|/?[A-Za-z][A-Za-z0-9-]*[\s>/])(?=[^<>\s]+>)", re.IGNORECASE)


def _defang(text: str) -> str:
    """Text (a body or a title) cannot add links or end the Links section: "[[" / "]]" are broken, Markdown and
    HTML links to .md files are broken, and a "Links" heading (ATX or setext) is renamed. Idempotent."""
    text = re.sub(r"\[(?=\[)", "[ ", text)
    text = re.sub(r"\](?=\])", "] ", text)
    text = _MD_LINK.sub("] (", text)
    text = _MD_REF.sub(r"\1\\\2", text)
    text = _HREF.sub(r"\1_\2", text)
    text = _AUTOLINK.sub("< ", text)
    text = _LINKS_HEAD.sub(r"\1 (text)", text)
    return _LINKS_SETEXT.sub(r"\1 (text)\2", text)


def _links_text(links: list[dict]) -> str:
    return "".join(f"- {x['label']}: [[{x['stem']}|{_clean(x['alias'], 80).replace('|', '/').replace(']', ')')}]]\n"
                   if x.get("alias") else f"- {x['label']}: [[{x['stem']}]]\n" for x in links)


def render(note: Note, *, defanged: bool = False) -> str:
    """The file text: front-matter (one JSON value per key, valid YAML), `# title`, the body, `## Links`. The title
    is defanged in both places; the body unless `defanged` says it already is."""
    front = {**note.front, "title": _defang(_clean(note.front.get("title")))}
    head = "---\n" + "".join(f"{k}: {json.dumps(front.get(k), ensure_ascii=False)}\n" for k in FRONT_KEYS) \
        + "---\n"
    body = (note.body if defanged else _defang(note.body)).strip("\n")
    return f"{head}# {front['title']}\n\n{body}\n\n## Links\n{_links_text(note.links)}"


def _render_capped(note: Note) -> tuple[str, str]:
    """(file text, body as written: defanged once) with the final file at most MAX_NOTE_BYTES: a longer body is cut
    and ends with CUT_MARK."""
    body = _defang(note.body)
    text = render(Note(note.front, body, note.links), defanged=True)
    size = len(text.encode())
    if size <= MAX_NOTE_BYTES:
        return text, body
    raw = body.encode()
    budget = len(raw) - (size - MAX_NOTE_BYTES) - len(CUT_MARK.encode()) - 8
    while True:
        cut = raw[:max(0, budget)].decode("utf-8", "ignore").rstrip() + "\n\n" + CUT_MARK
        text = render(Note(note.front, cut, note.links), defanged=True)
        if len(text.encode()) <= MAX_NOTE_BYTES or budget <= 0:
            return text, cut
        budget -= len(text.encode()) - MAX_NOTE_BYTES + 16


def parse_front(text: str) -> tuple[dict, str]:
    """The front-matter dict and the rest of a note written by render(). ValueError for anything else."""
    if not text.startswith("---\n"):
        raise ValueError("no front-matter")
    end = text.index("\n---\n", 3)
    front = {}
    for line in text[4:end].split("\n"):
        key, sep, value = line.partition(": ")
        if not sep or key not in FRONT_KEYS:
            raise ValueError(f"bad front-matter line: {line[:40]!r}")
        front[key] = json.loads(value)
    return front, text[end + 5:]


# --- paths and files -----------------------------------------------------------------------------------------------

def root() -> Path:
    if VAULT_DIR is not None:
        return Path(VAULT_DIR)
    from .config import get_settings
    return Path(get_settings().vault_dir)


def graph_root() -> Path:
    if GRAPH_DIR is not None:
        return Path(GRAPH_DIR)
    from .config import get_settings
    return Path(get_settings().graph_dir)


def configure(settings) -> None:
    global VAULT_DIR, GRAPH_DIR, GRAPHIFY, GRAPH_SCHEMA
    VAULT_DIR, GRAPH_DIR = Path(settings.vault_dir), Path(settings.graph_dir)
    GRAPHIFY = Path(settings.graphify) if settings.graphify else None
    GRAPH_SCHEMA = str(settings.graph_schema) if settings.graph_schema not in (None, "") else None
    GRAPH_LIMITS.update(notes_per_run=settings.graph_notes_per_run, runs_per_day=settings.graph_runs_per_day,
                        model=settings.graph_model, nightly_hour=settings.graph_nightly_hour)


def _uid(user_id) -> UUID:
    if isinstance(user_id, UUID):
        return user_id
    raw = str(user_id or "")
    uid = UUID(raw)  # ValueError for anything that is not a uuid
    if str(uid) != raw.lower():
        raise ValueError("not a plain user id")
    return uid


def user_dir(user_id) -> Path:
    """<vault dir>/<user id>; ValueError unless user_id is a plain uuid."""
    return root() / str(_uid(user_id))


# Modes (Task 3 fix round, ruling C1): the graph job runs as its own user `uacc-graph` and reads the vault through
# the group uacc-graph (the vault root is created uacc:uacc-graph 0750 at install). Folders DIR_MODE (group
# read/search), notes and the marker FILE_MODE (group read). Nobody else (other: nothing).
# No setgid bit (release 3.2a Task 5): uacc.service runs with RestrictSUIDSGID=yes, whose seccomp filter refuses any
# chmod/mkdir/open with a set-group-ID bit (EPERM, checked on systemd 255). Every folder and note is given the vault
# root's group explicitly instead (chown to a group the app's uid is a member of needs no capability).
DIR_MODE = 0o750
FILE_MODE = 0o640


def _vault_gid() -> int | None:
    """The vault root's group (uacc-graph on production), or None before the root exists."""
    try:
        return root().stat().st_gid
    except OSError:
        return None


def _give_group(target, gid: int | None) -> None:
    """chown target (a path, or an open fd) to the vault's group when it differs. Fails closed: a group the app
    cannot hand out leaves the app's own group, which the graph job cannot read."""
    if gid is None:
        return
    try:
        if isinstance(target, int):
            if os.fstat(target).st_gid != gid:
                os.fchown(target, -1, gid)
        elif os.lstat(target).st_gid != gid:
            os.chown(target, -1, gid, follow_symlinks=False)
    except OSError as exc:
        log.warning("vault: could not give %s the vault's group: %s", target, type(exc).__name__)


def _mkdir(d: Path) -> None:
    with contextlib.suppress(FileExistsError):
        d.mkdir(mode=0o700)
        d.chmod(DIR_MODE)  # explicit: the app's UMask=0077 would strip the group bits
        _give_group(d, _vault_gid())


def _ensure_dir(base: Path, rel: Path) -> Path:
    """Create base (missing parents 0700) and each part of rel below it (DIR_MODE)."""
    for d in reversed(base.parents):
        if not d.exists():
            with contextlib.suppress(FileExistsError):
                d.mkdir(mode=0o700)
    if not base.exists():
        _mkdir(base)
    if stat.S_IMODE(base.stat().st_mode) != DIR_MODE:
        base.chmod(DIR_MODE)
    _give_group(base, _vault_gid())
    cur, gid = base, _vault_gid()
    for part in rel.parts:
        cur = cur / part
        if not cur.exists():
            _mkdir(cur)
        elif not cur.is_symlink():  # an existing folder (say, after a restore) is put right too
            if stat.S_IMODE(cur.stat().st_mode) != DIR_MODE:
                cur.chmod(DIR_MODE)
            _give_group(cur, gid)
    return cur


def _safe_path(udir: Path, rel: str) -> Path:
    path = (udir / rel)
    # the parent, not the target: a stray symlink inside the folder is removed itself, never followed (M1)
    if ".." in Path(rel).parts or Path(rel).is_absolute() \
            or not path.parent.resolve().is_relative_to(udir.resolve()):
        raise ValueError("vault path escapes the person's folder")
    return path


def _write_file(udir: Path, rel: str, data: bytes) -> None:
    """Atomic: a FILE_MODE temp file in the same folder, fsync, rename over the note."""
    path = _safe_path(udir, rel)
    root_dir = root()
    if not root_dir.exists():
        _ensure_dir(root_dir, Path())
    _ensure_dir(udir, Path(rel).parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    try:
        os.fchmod(fd, FILE_MODE)
        _give_group(fd, _vault_gid())
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _unlink(udir: Path, rel: str) -> None:
    path = _safe_path(udir, rel)
    path.unlink(missing_ok=True)
    parent = path.parent
    while parent != udir and parent.is_relative_to(udir):  # drop empty folders (daily/<date>/)
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _disk(udir: Path) -> dict[str, Path]:
    if not udir.exists():
        return {}
    return {str(p.relative_to(udir)): p for p in udir.rglob("*") if p.is_file() or p.is_symlink()}


def _rel_path(kind: str, nid: UUID, day: str | None) -> str:
    folder = FOLDER[kind] if kind not in ("plan", "report") else f"daily/{day}"
    return f"{folder}/{stem(kind, nid)}.md"


# --- per-person context -------------------------------------------------------------------------------------------

@dataclass
class _Ctx:
    user_id: UUID
    terms: list[str]
    agents: dict  # agent_key -> {name, integration_id, profile_key, integration_name}
    channels: dict  # channel id -> slug
    venture_channels: dict  # venture slug -> channel id
    names: list[str]  # people named in the owner's own memory notes


async def _terms(conn, user_id) -> list[str]:
    # Every person's terms, as the worker's last check before a send (M3): one person's family names are redacted
    # in another person's vault too. TermsUnreadable (anyone's list): nothing is written (fail closed).
    from .agent_tools import load_all_personal_terms  # agent_tools imports worker, which imports this module
    return await load_all_personal_terms(conn)


async def _agents(conn) -> dict:
    rows = await (await conn.execute(
        """select i.id as integration_id, i.display_name as integration_name, p.profile_key, p.display_name as name
           from integrations i join profiles p on p.integration_id = i.id and p.profile_key = i.main_profile
           order by i.id""")).fetchall()
    return {f"{r['integration_id']}:{r['profile_key']}": dict(r) for r in rows}


def _people(texts: list[str], exclude: set[str]) -> list[str]:
    """Names (two to three capitalised words) in the owner's own notes, minus the company's own names."""
    found = set()
    excl = {e.lower() for e in exclude}
    for text in texts:
        for m in policy._CAP_RUN.finditer(text):
            words = m.group().split()
            while words and words[0].lower() in _NAME_LEAD:
                words = words[1:]
            if not 2 <= len(words) <= 3 or any(w.lower() in excl for w in words) \
                    or (len(words[0]) > 1 and words[0].isupper()):  # "ACME Tender" is not a person (M10)
                continue
            found.add(" ".join(words))
    return sorted(found)


async def _context(conn, user_id, terms: list[str]) -> _Ctx:
    agents = await _agents(conn)
    rows = await (await conn.execute("select id, slug from channels where user_id = %s", (user_id,))).fetchall()
    chans = {r["id"]: r["slug"] for r in rows}
    mem = await (await conn.execute(
        "select content from orchestrator_memory where user_id = %s and status = 'active' order by created_at",
        (user_id,))).fetchall()
    texts = [t for t, why in (filter_body(m["content"], terms) for m in mem) if why is None]
    exclude = set(policy.COMPANY_NAMES) | {a["name"] for a in agents.values()} \
        | {a["integration_name"] for a in agents.values()} | set(VENTURES.values()) | {"Morning", "Evening"}
    names = [n for n in _people(texts, {w for e in exclude for w in e.split()}) if "[personal]" not in n]
    return _Ctx(_uid(user_id), terms, agents, chans, {s: i for i, s in chans.items() if s in VENTURES}, names)


def _agent_name(ctx: _Ctx, integration_id: str, profile_key: str) -> str:
    a = ctx.agents.get(f"{integration_id}:{profile_key}")
    return a["name"] if a else profile_key


# --- loaders: the source rows of each kind, eligible ones only ---------------------------------------------------

def _id_filter(col: str, db_id, *, as_uuid: bool = True) -> tuple[str, dict]:
    if db_id is None:
        return "", {}
    if as_uuid:
        try:
            db_id = UUID(str(db_id))
        except ValueError:
            return " and false", {}
    return f" and {col} = %(id)s", {"id": db_id}


_ITEM_BY = {"owner": f"confirmed by {instance.owner()}", "agent": "reported by the agent"}
# Release 3.4 Task 6 fix round 3 (N2-b): a marked instruction or plan item in the evening report note, as in the
# starting context (orchestrator.MARKED_PLACEHOLDER)
MARKED = ("an item from a turn that read email, Apollo, the calendar or a sandbox "
          "\u2014 open it to see")


async def _day_summary(conn, ctx: _Ctx, day: date, posted: datetime) -> dict:
    """The evening report note's body from the app's own rows for that local day (fix round 1, I3): plan items with
    their status, the day's instructions with their tracker state, counts and agent names. No model text. It
    starts with "Status as of <local time> <timezone label>" (R4 ruling): the latest change among those rows (or the report's own
    time), so the note says how fresh it is and a rebuild stays byte-identical."""
    since = at_local(day, time.min)
    until = at_local(day + timedelta(days=1), time.min)
    plans = await (await conn.execute(
        """select integration_id, profile_key, items, updated_at, outside_sources from tasks
           where owner_user_id = %s and items is not null
           and plan_date = %s and nudge_of is null order by created_at, id""", (ctx.user_id, day))).fetchall()
    tasks = await (await conn.execute(
        """select integration_id, profile_key, title, coalesce(tracker_state, 'queued') as state, done_by, updated_at,
                  outside_sources
           from tasks
           where owner_user_id = %s and origin = 'orchestrator' and items is null and nudge_of is null
             and created_at >= %s and created_at < %s order by created_at, id""",
        (ctx.user_id, since, until))).fetchall()
    as_of = max([posted, *(t["updated_at"] for t in [*plans, *tasks] if t["updated_at"])])
    lines, agents, counts = [f"Status as of {to_local(as_of).strftime('%Y-%m-%d %H:%M')} {TZ_LABEL}"], set(), \
        {"done": 0, "confirmed": 0, "stuck": 0, "open": 0}
    if plans:
        lines.append("Plan items:")
    for t in plans:
        name = _agent_name(ctx, t["integration_id"], t["profile_key"])
        agents.add(name)
        lines.append(f"## {name}")
        for i in t["items"] if isinstance(t["items"], list) else []:
            status = str(i.get("status") or "open")
            by = _ITEM_BY.get(i.get("by"))
            text = MARKED if t["outside_sources"] else (i.get("text") or "")  # Task 6 fix round 3, N2-b
            lines.append(f"{i.get('n')}. {text} ({status.replace('_', ' ')}{', ' + by if by else ''})")
            key = {"done": "done", "blocked": "stuck"}.get(status, "open")
            counts[key] += 1
            counts["confirmed"] += status == "done" and i.get("by") == "owner"
    if tasks:
        lines.append("Instructions:")
    for t in tasks:
        name = _agent_name(ctx, t["integration_id"], t["profile_key"])
        agents.add(name)
        who = f" (confirmed by {instance.owner()})" if t["done_by"] == "owner" else ""
        lines.append(f"- {name}: {MARKED if t['outside_sources'] else t['title']} ({t['state']}{who})")
        key = {"done": "done", "stuck": "stuck", "failed": "stuck"}.get(t["state"], "open")
        counts[key] += 1
        counts["confirmed"] += t["state"] == "done" and t["done_by"] == "owner"
    lines.append(f"Counts: {counts['done']} done ({counts['confirmed']} confirmed by {instance.owner()}), {counts['stuck']} stuck, "
                 f"{counts['open']} open.")
    return {"summary": "\n".join(lines), "agents": sorted(agents)}


async def _load(conn, ctx: _Ctx, kind: str, db_id=None) -> list[dict]:
    u = {"u": ctx.user_id}
    if kind == "memory":
        f, p = _id_filter("m.id", db_id)
        rows = await (await conn.execute(
            f"""select m.id, m.content, m.origin, m.created_at, coalesce(m.decided_at, m.created_at) as updated_at,
                       th.channel_id
                from orchestrator_memory m left join orchestrator_turns t on t.id = m.turn_id
                left join orchestrator_threads th on th.id = t.thread_id
                where m.user_id = %(u)s and m.status = 'active'{f} order by m.created_at, m.id""",
            {**u, **p})).fetchall()
    elif kind == "document":
        # Ruling M7 (owner decision, fix round 1b): a document saved from a Chat attachment (source 'chat') is an attachment and
        # stays out of the vault (spec 19.1); one already there is removed by the next write or reconcile.
        f, p = _id_filter("id", db_id)
        rows = await (await conn.execute(
            f"""select id, title, body, source, untrusted, channel_id, version, created_at, updated_at from documents
                where user_id = %(u)s and deleted_at is null and source <> 'chat'{f} order by created_at, id""", {**u, **p})).fetchall()
    elif kind == "playbook":
        f, p = _id_filter("id", db_id)
        rows = await (await conn.execute(
            f"""select id, agent_key, version, text, created_at, approved_at as updated_at from playbooks
                where user_id = %(u)s and status = 'active'{f} order by agent_key""", {**u, **p})).fetchall()
    elif kind == "plan":
        f, p = _id_filter("p.id", db_id)
        rows = await (await conn.execute(
            f"""select p.id, p.payload, p.created_at, coalesce(p.decided_at, p.created_at) as updated_at,
                       th.channel_id
                from proposals p left join orchestrator_threads th on th.id = p.thread_id
                where p.user_id = %(u)s and p.kind = 'morning_plan' and p.status = 'approved'
                  and th.archived_at is null{f} order by p.created_at, p.id""", {**u, **p})).fetchall()
        tasks = await (await conn.execute(
            """select t.proposal_id, t.integration_id, t.profile_key, t.items, v.title as venture from tasks t
               left join ventures v on v.id = t.venture_id
               where t.proposal_id = any(%s) and t.items is not null order by t.created_at, t.id""",
            ([r["id"] for r in rows],))).fetchall() if rows else []
        out = []
        for r in rows:
            try:
                day = date.fromisoformat(str((r["payload"] or {}).get("date"))).isoformat()
            except ValueError:
                continue
            mine = [t for t in tasks if t["proposal_id"] == r["id"]]
            # Release 3.7 Task 5: a shared agent's per-venture plans are told apart by their venture
            plans_of = Counter((t["integration_id"], t["profile_key"]) for t in mine)
            plan = [(_agent_name(ctx, t["integration_id"], t["profile_key"])
                     + (f" ({t['venture'] or 'Shared'})" if plans_of[(t["integration_id"], t["profile_key"])] > 1
                        else ""),
                     [(int(i.get("n") or 0), str(i.get("text") or "")) for i in t["items"] if isinstance(i, dict)])
                    for t in mine]
            out.append({**r, "day": day, "plan": plan,
                        "agent_keys": list(dict.fromkeys(f"{t['integration_id']}:{t['profile_key']}" for t in mine))})
        rows = out
    elif kind == "report":
        f, p = _id_filter("t.id", db_id)
        rows = await (await conn.execute(
            f"""select t.id, t.created_at, t.created_at as updated_at, d.run_date, th.channel_id
                from orchestrator_turns t join daily_threads d on d.thread_id = t.thread_id and d.user_id = t.user_id
                join orchestrator_threads th on th.id = t.thread_id
                where t.user_id = %(u)s and th.archived_at is null and t.question like %(q)s
                  and t.answer is not null and t.error is null{f} order by t.created_at, t.id""",
            {**u, **p, "q": EVENING_HEAD + "%"})).fetchall()
        rows = [{**r, "day": r["run_date"].isoformat(), **await _day_summary(conn, ctx, r["run_date"], r["created_at"])}
                for r in rows]
    elif kind == "agent_report":
        f, p = _id_filter("t.id", db_id)
        rows = await (await conn.execute(
            f"""select t.id, t.title, t.result_excerpt, t.verification_status, t.integration_id, t.profile_key,
                       t.created_at, t.updated_at, th.channel_id
                from tasks t left join orchestrator_threads th on th.id = t.thread_id
                where t.owner_user_id = %(u)s and t.origin = 'orchestrator'
                  and coalesce(t.result_excerpt, '') <> ''{f} order by t.created_at, t.id""", {**u, **p})).fetchall()
    elif kind == "agent":
        rows = [{"id": k, **a} for k, a in sorted(ctx.agents.items()) if db_id is None or k == str(db_id)]
    elif kind == "venture":
        rows = [{"id": s, "slug": s, "title": t} for s, t in VENTURES.items() if db_id is None or s == str(db_id)]
    elif kind == "person":
        rows = [{"id": n.lower(), "name": n} for n in ctx.names if db_id is None or n.lower() == str(db_id)]
    else:
        raise ValueError(f"unknown vault kind {kind!r}")
    return [_enrich(ctx, kind, dict(r)) for r in rows]


def _enrich(ctx: _Ctx, kind: str, row: dict) -> dict:
    """agent, channel, ventures and the note's own links (to_kind, db_id, label) for one source row."""
    row["user_id"] = ctx.user_id
    own = []
    agent_key = None
    if kind == "playbook":
        agent_key = row["agent_key"]
    elif kind == "agent_report":
        agent_key = f"{row['integration_id']}:{row['profile_key']}"
    if agent_key:
        iid, _, pkey = agent_key.partition(":")
        row["agent"] = _agent_name(ctx, iid, pkey)
        if agent_key in ctx.agents:
            own.append(("agent", agent_key, "agent"))
        if (v := _VENTURE_OF.get(iid)) is not None:
            own.append(("venture", v, "venture"))
    if kind == "plan":
        own += [("agent", k, "agent") for k in row["agent_keys"] if k in ctx.agents]
    if kind == "agent":
        if (v := _VENTURE_OF.get(row["integration_id"])) is not None:
            own.append(("venture", v, "venture"))
    if kind == "venture":
        iid = channels.MAIN_AGENT_INTEGRATIONS.get(row["slug"])
        own += [("agent", k, "agent") for k, a in ctx.agents.items() if a["integration_id"] == iid]
        row["channel_id"] = ctx.venture_channels.get(row["slug"])
    slug = ctx.channels.get(row.get("channel_id")) if row.get("channel_id") else None
    row["channel"] = slug
    if slug in VENTURES and kind != "venture":
        own.append(("venture", slug, "venture"))
    row["_own"] = own
    return row


# --- links ------------------------------------------------------------------------------------------------------

def _word(name: str, *, ci: bool = False) -> re.Pattern:
    words = r"\s+".join(re.escape(w) for w in name.split())
    return re.compile(rf"(?<![\w-]){words}(?![\w-])", re.IGNORECASE if ci else 0)


def _resolve(ctx: _Ctx, text: str, channel_id, cited_ids, known: set, *, own=(), self_id=None) -> list[dict]:
    """Links as [{to_id, label, stem, alias}], deterministic order, only to notes in `known`."""
    want: dict[tuple, str] = {}  # (kind, db_id) -> label

    def add(kind, db_id, label):
        want.setdefault((kind, str(db_id)), label)
    for kind, db_id, label in own:
        add(kind, db_id, label)
    slug = ctx.channels.get(channel_id) if channel_id else None
    if slug in VENTURES:
        add("venture", slug, "venture")
    for key, a in sorted(ctx.agents.items()):
        if _word(a["name"]).search(text):
            add("agent", key, "agent")
    for s, title in VENTURES.items():
        if _word(title, ci=True).search(text):
            add("venture", s, "venture")
    for name in ctx.names:
        if _word(name).search(text):
            add("person", name.lower(), "person")
    for m in _CITE.finditer(text):
        add(_CITE_KIND[m.group(1).upper()], m.group(2).lower(), "cites")
    for raw in cited_ids or ():
        m = re.fullmatch(r"([DMT]):(\S+)", str(raw).strip(), re.IGNORECASE)
        if m and _UUID.fullmatch(m.group(2)):
            add(_CITE_KIND[m.group(1).upper()], m.group(2).lower(), "cites")
    out = []
    for (kind, db_id), label in want.items():
        nid = note_id(ctx.user_id, kind, db_id)
        if nid not in known or nid == self_id:
            continue
        alias = None
        if kind == "agent":
            alias = ctx.agents[db_id]["name"]
        elif kind == "venture":
            alias = VENTURES[db_id]
        elif kind == "person":
            alias = next((n for n in ctx.names if n.lower() == db_id), None)
        out.append({"to_id": nid, "label": label, "stem": stem(kind, nid), "alias": alias})
    return sorted(out, key=lambda x: (_LINK_ORDER.get(x["label"], 9), x["alias"] or "", x["stem"]))


async def _known(conn, user_id) -> set:
    rows = await (await conn.execute("select id from vault_notes where user_id = %s", (user_id,))).fetchall()
    return {r["id"] for r in rows}


async def resolve_links(conn, user_id, text: str, channel_id, cited_ids) -> list[tuple[UUID, str]]:
    """(to note id, label) for the notes `text` links to: registry agent names, the channel's venture and venture
    names, D:/T:/M: citations (in the text and `cited_ids`), and people from the owner's own notes. Only notes that
    are in the person's vault now. No model."""
    ctx = await _context(conn, user_id, await _terms(conn, user_id))
    links = _resolve(ctx, text or "", channel_id, cited_ids, await _known(conn, ctx.user_id))
    return [(x["to_id"], x["label"]) for x in links]


# --- drafts: a note ready to store, or its refusal ---------------------------------------------------------------

@dataclass
class _Draft:
    kind: str
    db_id: str
    id: UUID
    row: dict
    note: Note | None = None
    refusal: str | None = None
    text: str = ""
    body: str = ""
    path: str = ""
    hash: str = ""
    redacted: bool = False  # the writer put [amount] in place of a figure (the panel's "Amount hidden")


def _draft(ctx: _Ctx, kind: str, row: dict) -> _Draft:
    note = note_for(kind, row)
    d = _Draft(kind, str(row["id"]), UUID(note.front["id"]), row)
    title, why_t = filter_body(note.front["title"], ctx.terms)
    body, why_b = filter_body(note.body, ctx.terms)
    # the filters read context (a bank word next to a number, a label next to an app password): a title and body
    # that pass apart can still be refused together (Task 4 fix round 1, C1)
    why_c = None if why_t or why_b else filter_body(f"{note.front['title']}\n{note.body}", ctx.terms)[1]
    if why_t or why_b or why_c:
        d.refusal = why_t or why_b or why_c
        return d
    d.redacted = (title.count(AMOUNT) + body.count(AMOUNT)
                  > note.front["title"].count(AMOUNT) + note.body.count(AMOUNT))
    note.front["title"], note.body = _defang(_clean(title, TITLE_CHARS)) or "(untitled)", body
    d.note = note
    return d


def _finish(ctx: _Ctx, d: _Draft, known: set) -> None:
    note = d.note
    note.links = _resolve(ctx, f"{note.front['title']}\n{note.body}", d.row.get("channel_id"), (), known,
                          own=d.row.get("_own", ()), self_id=d.id)
    vent = set(note.front["ventures"])
    for x in note.links:
        if x["label"] == "venture":
            vent.add(next(s for s, t in VENTURES.items() if t == x["alias"]))
    if d.kind == "venture":
        vent.add(d.db_id)
    note.front["ventures"] = sorted(vent)
    d.text, d.body = _render_capped(note)
    d.path = _rel_path(d.kind, d.id, d.row.get("day"))
    d.hash = hashlib.sha256(d.text.encode()).hexdigest()


# --- storing ----------------------------------------------------------------------------------------------------

async def _store(conn, ctx: _Ctx, d: _Draft, udir: Path) -> None:
    """The file first, then its index row and app links (one transaction, the caller's)."""
    _write_file(udir, d.path, d.text.encode())
    f = d.note.front
    created = d.row.get("created_at") or _EPOCH
    await conn.execute(
        """insert into vault_notes (id, user_id, kind, title, trust, untrusted, source, agent, ventures, channel_id,
                                    db_table, db_id, version, body_hash, path, body, redacted, created_at, updated_at)
           values (%(id)s, %(u)s, %(kind)s, %(title)s, %(trust)s, %(untrusted)s, %(source)s, %(agent)s, %(ventures)s,
                   %(channel_id)s, %(db_table)s, %(db_id)s, %(version)s, %(hash)s, %(path)s, %(body)s, %(red)s, %(c)s,
                   %(m)s)
           on conflict (id) do update set title = excluded.title, trust = excluded.trust,
               untrusted = excluded.untrusted, source = excluded.source, agent = excluded.agent,
               ventures = excluded.ventures, channel_id = excluded.channel_id, version = excluded.version,
               body_hash = excluded.body_hash, path = excluded.path, body = excluded.body,
               redacted = excluded.redacted, created_at = excluded.created_at, updated_at = excluded.updated_at""",
        {"id": d.id, "u": ctx.user_id, "kind": d.kind, "title": f["title"], "trust": f["trust"],
         "untrusted": f["untrusted"], "source": f["source"], "agent": f["agent"], "ventures": f["ventures"],
         "channel_id": d.row.get("channel_id"), "db_table": DB_TABLE[d.kind], "db_id": d.db_id,
         "version": f["version"], "hash": d.hash, "path": d.path, "body": d.body, "red": d.redacted, "c": created,
         "m": d.row.get("updated_at") or created})
    await conn.execute("delete from vault_refusals where user_id = %s and db_table = %s and db_id = %s",
                       (ctx.user_id, DB_TABLE[d.kind], d.db_id))


async def _store_links(conn, ctx: _Ctx, d: _Draft) -> None:
    await conn.execute("delete from vault_links where from_id = %s and origin = 'app'", (d.id,))
    for x in d.note.links:
        await conn.execute(
            """insert into vault_links (user_id, from_id, to_id, label, origin) values (%s, %s, %s, %s, 'app')
               on conflict do nothing""", (ctx.user_id, d.id, x["to_id"], x["label"]))


async def _refuse(conn, ctx: _Ctx, d: _Draft) -> None:
    await conn.execute(
        """insert into vault_refusals (user_id, db_table, db_id, reason) values (%s, %s, %s, %s)
           on conflict (user_id, db_table, db_id) do update set reason = excluded.reason,
               at = case when vault_refusals.reason = excluded.reason then vault_refusals.at else now() end""",
        (ctx.user_id, DB_TABLE[d.kind], d.db_id, d.refusal))


async def _drop(conn, user_id, udir: Path, row: dict) -> None:
    _unlink(udir, row["path"])
    await conn.execute("delete from vault_notes where id = %s", (row["id"],))


MARKER = ".dirty"  # <vault dir>/<user>/.dirty: what the graph job (no database access) reads, read-only


async def _mark_dirty(conn, user_id, n: int) -> None:
    if n <= 0:
        return
    await conn.execute(
        """insert into vault_state (user_id, dirty_count) values (%s, %s)
           on conflict (user_id) do update set dirty_count = vault_state.dirty_count + excluded.dirty_count""",
        (user_id, n))
    await _write_marker(conn, user_id)


async def _write_marker(conn, user_id) -> None:
    """<vault dir>/<user>/.dirty (FILE_MODE, temp file + rename): {count, enabled, folded_run, day, runs}. The graph
    job reads it and cannot change it: `enabled` says the vault is on (it goes with the folder), `count` the notes
    written or removed since the last run the app read, `folded_run` that run's id (the job waits for it), `day` and
    `runs` the app's own count of today's runs (the job never runs past the larger of its count and this one)."""
    uid = _uid(user_id)
    st = await (await conn.execute(
        "select dirty_count, day_date, day_runs, last_graph_result from vault_state where user_id = %s",
        (uid,))).fetchone()
    last = (st["last_graph_result"] or {}) if st else {}
    data = json.dumps({"count": st["dirty_count"] if st else 0, "enabled": True,
                       "folded_run": last.get("run_id"),
                       "day": st["day_date"].isoformat() if st and st["day_date"] else None,
                       "runs": st["day_runs"] if st else 0}).encode()
    udir = user_dir(uid)
    _ensure_dir(udir, Path())
    fd, tmp = tempfile.mkstemp(dir=udir, prefix=".tmp-")
    try:
        os.fchmod(fd, FILE_MODE)
        _give_group(fd, _vault_gid())
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, udir / MARKER)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


async def reset_dirty(conn, user_id) -> None:
    """The changed-notes counter starts again from 0."""
    await conn.execute("update vault_state set dirty_count = 0 where user_id = %s", (user_id,))
    await _write_marker(conn, user_id)


async def enabled(conn, user_id) -> bool:
    # Release 3.4: the vault is the orchestrator's memory, so owners only; a demoted owner's vault is purged by the reconcile
    row = await (await conn.execute(
        "select vault_enabled and disabled_at is null and role = 'owner' as on from users where id = %s",
        (user_id,))).fetchone()
    return bool(row and row["on"])


_locks: dict[UUID, asyncio.Lock] = defaultdict(asyncio.Lock)  # one app process: vault work per person is serialised


async def _existing(conn, user_id, kinds=None) -> dict[UUID, dict]:
    rows = await (await conn.execute(
        "select id, kind, db_id, path, body_hash from vault_notes where user_id = %s and (%s::text[] is null or "
        "kind = any(%s))", (user_id, kinds, kinds))).fetchall()
    return {r["id"]: r for r in rows}


async def _sync_kinds(conn, ctx: _Ctx, kinds, udir: Path, *, known_extra=frozenset(), verify_disk=False,
                      progress: "Progress | None" = None) -> dict:
    """Write every eligible note of `kinds`, remove their notes that are no longer eligible. Returns counts."""
    drafts = [_draft(ctx, k, r) for k in kinds for r in await _load(conn, ctx, k)]
    ok = [d for d in drafts if not d.refusal]
    if progress is not None:
        progress.total, progress.done = len(ok), 0
    existing = await _existing(conn, ctx.user_id, list(kinds))
    known = {d.id for d in ok} | set(known_extra)
    written = removed = 0
    changed = []
    for d in ok:
        _finish(ctx, d, known)
        old = existing.get(d.id)
        fresh = old is not None and old["body_hash"] == d.hash and old["path"] == d.path
        if fresh and verify_disk:
            p = udir / d.path
            fresh = p.is_file() and not p.is_symlink() and hashlib.sha256(p.read_bytes()).hexdigest() == d.hash
        if not fresh:
            await _store(conn, ctx, d, udir)
            changed.append(d)
            written += 1
        if progress is not None:
            progress.done += 1
    keep = {d.id for d in ok}
    for nid, row in existing.items():
        if nid not in keep:
            await _drop(conn, ctx.user_id, udir, row)
            removed += 1
    for d in changed:
        await _store_links(conn, ctx, d)
    for d in drafts:
        if d.refusal:
            await _refuse(conn, ctx, d)
    return {"written": written, "removed": removed, "drafts": drafts, "ok": ok}


async def write(conn, user_id, kind: str, row) -> str:
    """Write (or, when the row is no longer eligible, remove) the note of one source row, re-read from the database:
    `row` is the row or just its id. Returns 'written', 'unchanged', 'removed', 'refused' or 'off'."""
    if kind not in ROW_KINDS:
        raise ValueError(f"not a mirrored kind: {kind!r}")
    db_id = str(row["id"] if isinstance(row, dict) else row)
    uid = _uid(user_id)
    async with _locks[uid]:
        async with conn.transaction():
            if not await enabled(conn, uid):
                return "off"
            ctx = await _context(conn, uid, await _terms(conn, uid))
            udir = user_dir(uid)
            stubs = await _sync_kinds(conn, ctx, STUB_KINDS, udir)
            dirty = stubs["written"] + stubs["removed"]
            rows = await _load(conn, ctx, kind, db_id)
            nid = note_id(uid, kind, db_id)
            old = (await _existing(conn, uid, [kind])).get(nid)
            if not rows:
                result = "unchanged"
                if old:
                    await _drop(conn, uid, udir, old)
                    dirty, result = dirty + 1, "removed"
                await conn.execute("delete from vault_refusals where user_id = %s and db_table = %s and db_id = %s",
                                   (uid, DB_TABLE[kind], db_id))
            else:
                d = _draft(ctx, kind, rows[0])
                if d.refusal:
                    if old:
                        await _drop(conn, uid, udir, old)
                        dirty += 1
                    await _refuse(conn, ctx, d)
                    result = "refused"
                else:
                    _finish(ctx, d, await _known(conn, uid) | {d.id})
                    if old and old["body_hash"] == d.hash and old["path"] == d.path:
                        result = "unchanged"
                    else:
                        if old and old["path"] != d.path:
                            _unlink(udir, old["path"])
                        await _store(conn, ctx, d, udir)
                        await _store_links(conn, ctx, d)
                        dirty, result = dirty + 1, "written"
            await _mark_dirty(conn, uid, dirty)
            return result


async def remove(conn, user_id, kind: str, row_id) -> bool:
    """Remove one row's note and index row (whatever the row's state). True when there was one."""
    uid = _uid(user_id)
    async with _locks[uid]:
        async with conn.transaction():
            old = (await _existing(conn, uid, [kind])).get(note_id(uid, kind, str(row_id)))
            if not old:
                return False
            await _drop(conn, uid, user_dir(uid), old)
            await _mark_dirty(conn, uid, 1)
            return True


async def _purge(conn, uid: UUID) -> int:
    n = (await (await conn.execute("delete from vault_notes where user_id = %s returning 1", (uid,))).fetchall())
    await conn.execute("delete from vault_links where user_id = %s", (uid,))
    await conn.execute("delete from vault_refusals where user_id = %s", (uid,))
    if user_dir(uid).exists():  # the marker goes with it: the graph job then deletes its own copy and graph
        shutil.rmtree(user_dir(uid))
    return len(n)


async def purge(conn, user_id) -> int:
    """Remove the person's whole vault: folder and index rows (account removal, vault switched off). The graph
    job's own folder is not the app's to remove: the job empties it at its next start, when the vault is gone."""
    uid = _uid(user_id)
    async with _locks[uid]:
        async with conn.transaction():
            return await _purge(conn, uid)


async def reconcile(conn, user_id, *, now: datetime | None = None) -> dict:
    """Bring the person's folder and index in line with the database: write new and changed notes (also any file
    changed or missing on disk), remove notes of rows that are gone or no longer eligible, delete stray files, record
    refusals. A person without the vault gets it purged instead. Returns counts."""
    uid = _uid(user_id)
    async with _locks[uid]:
        async with conn.transaction():
            return await _reconcile_locked(conn, uid, now)


async def _reconcile_locked(conn, uid: UUID, now: datetime | None, progress: "Progress | None" = None) -> dict:
    """reconcile's body: the caller holds the person's lock and an open transaction."""
    if not await enabled(conn, uid):
        removed = await _purge(conn, uid)
        return {"written": 0, "removed": removed, "refused": 0, "notes": 0, "off": True}
    ctx = await _context(conn, uid, await _terms(conn, uid))
    udir = user_dir(uid)
    _ensure_dir(udir, Path())
    res = await _sync_kinds(conn, ctx, KINDS, udir, verify_disk=True, progress=progress)
    want = {d.path for d in res["ok"]}
    strays = 0
    for rel in sorted(_disk(udir)):
        if rel not in want and rel != MARKER:
            _unlink(udir, rel)
            strays += 1
    refused = [d for d in res["drafts"] if d.refusal]
    await conn.execute(
        """delete from vault_refusals where user_id = %s
           and not ((db_table, db_id) in (select * from unnest(%s::text[], %s::text[])))""",
        (uid, [DB_TABLE[d.kind] for d in refused], [d.db_id for d in refused]))
    await _mark_dirty(conn, uid, res["written"] + res["removed"] + strays)
    await conn.execute(
        """insert into vault_state (user_id, last_reconcile) values (%s, %s)
           on conflict (user_id) do update set last_reconcile = excluded.last_reconcile""",
        (uid, now or datetime.now(UTC)))
    await _graph_step_guarded(conn, uid)
    await _write_marker(conn, uid)
    REBUILD_FAILED.pop(uid, None)  # the folder and index are whole again (M7)
    return {"written": res["written"], "removed": res["removed"] + strays, "refused": len(refused),
            "notes": len(res["ok"]), "off": False}


@dataclass
class Progress:
    """A rebuild's progress for Settings: notes to write and written so far."""
    total: int = 0
    done: int = 0


async def rebuild(conn, user_id, *, progress: Progress | None = None) -> dict:
    """Settings → Memory "Rebuild vault": the index rows are dropped and every note is written again from the
    database (the result is byte-identical to a reconciled folder). One transaction: until it commits, search
    keeps finding the old notes (owner decision, Task 4); a failure leaves the old index and the next reconcile repairs the
    folder."""
    uid = _uid(user_id)
    async with _locks[uid]:
        async with conn.transaction():
            await conn.execute("delete from vault_notes where user_id = %s", (uid,))
            await conn.execute("delete from vault_links where user_id = %s", (uid,))
            await conn.execute("update vault_state set last_graph_run = null where user_id = %s", (uid,))  # re-import
            return await _reconcile_locked(conn, uid, None, progress)


async def reconcile_all(pool, now: datetime | None = None) -> None:
    """The hourly job: reconcile every person with the vault on; purge anyone else who still has a vault."""
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            """select u.id, (u.vault_enabled and u.disabled_at is null and u.role = 'owner') as on,
                      exists (select 1 from vault_notes n where n.user_id = u.id) as has
               from users u order by u.created_at""")).fetchall()
    for r in rows:
        if not r["on"] and not r["has"] and not user_dir(r["id"]).exists():
            continue
        try:
            async with pool.connection() as conn:
                await reconcile(conn, r["id"], now=now)
        except Exception:
            log.exception("vault reconcile failed for user %s", r["id"])


# --- the Graphify layer: import graph.json, fold result.json (spec 19.2; Task 3) ----------------------------------
# Graphify never runs in the app. uacc-graph@<user id>.service writes <graph dir>/<user>/graphify-out/graph.json and
# <graph dir>/<user>/result.json; the hourly reconcile reads both. graph.json (graphifyy 0.9.106, networkx
# node_link_data): {"graph": {"schema_version": 1, "graphify_version"}, "nodes": [{"id", "label", "source_file",
# "community", ...}], "links": [{"source", "target", "relation", "source_file", "confidence", ...}], "hyperedges"}.
# Only nodes and links are read. A node counts when its id is a plain name (no path separator) and its source_file
# is an existing note's path; a link becomes vault_links(from = its source node's note, to = its target node's note,
# label = relation cut to GRAPH_LABEL_CHARS, origin 'graphify', community = the source node's) when both ends count,
# the notes differ and its own source_file is one of the two notes. Everything else is dropped and counted.

MAX_GRAPH_BYTES = 50 * 1024 * 1024
MAX_GRAPH_NODES = 200_000  # a graph.json with more nodes or links than this is refused before anything is built
MAX_GRAPH_EDGES = 500_000
GRAPH_LABEL_CHARS = 120
MAX_GRAPH_LINKS = 20_000  # at most this many Graphify links per person (the rest are dropped)
INT4 = (-2**31, 2**31 - 1)
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")
_NODE_ID_BAD = re.compile(r"[/\\\x00-\x1f]")
# everything the panel may show from result.json, which the sandboxed job writes: scalars only, checked
RESULT_KEYS = ("at", "ok", "duration_s", "graphify_version", "notes", "requests", "requests_estimate",
               "refused_reason", "deleted", "deferred", "exit_code", "model", "input_tokens", "output_tokens",
               "run_id")
# the reasons the panel can name (anything else from the job reads "other")
REFUSALS = frozenset({"graphify_missing", "daily_run_limit", "no_changes", "missing", "not_a_file", "too_large",
                      "not_json", "bad_shape", "schema_mismatch", "import_error", "result_invalid", "other"})


def graph_file(user_id) -> Path:
    return graph_root() / str(_uid(user_id)) / "graphify-out" / "graph.json"


def graph_on() -> bool:
    """Graphify installed and its schema pinned (UACC_GRAPHIFY, UACC_GRAPH_SCHEMA); otherwise baseline only."""
    return GRAPHIFY is not None and GRAPH_SCHEMA is not None


def _text_ok(raw, limit: int) -> str | None:
    """A string Postgres can store (no lone surrogate, no NUL) of at most `limit` characters, or None."""
    if not isinstance(raw, str) or len(raw) > limit or "\x00" in raw:
        return None
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return raw


def _graph_label(raw) -> str | None:
    if not isinstance(raw, str) or len(raw) > 10_000:
        return None
    try:
        text = " ".join(_CTRL.sub(" ", unicodedata.normalize("NFKC", raw)).split())
    except (ValueError, TypeError):
        return None
    return _text_ok(text[:GRAPH_LABEL_CHARS].rstrip(), GRAPH_LABEL_CHARS) or None


def _rel_ok(raw) -> str | None:
    """A note path as Graphify recorded it (relative to the vault copy), or None."""
    raw = _text_ok(raw, 300)
    if not raw or "\\" in raw:
        return None
    p = Path(raw)
    if p.is_absolute() or ".." in p.parts or str(p) != raw:
        return None
    return raw


def _community(raw) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and INT4[0] <= raw <= INT4[1]:
        return raw
    return None


def _refused(reason: str) -> dict:
    return {"ok": False, "nodes": 0, "edges": 0, "dropped": 0, "refused_reason": reason}


def _parse_graph(path: Path) -> dict | str:
    """The parsed graph.json, or the reason it is refused. Never raises."""
    try:
        st = path.lstat()
    except OSError:
        return "missing"
    if not stat.S_ISREG(st.st_mode):
        return "not_a_file"
    if st.st_size > MAX_GRAPH_BYTES:
        return "too_large"
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_GRAPH_BYTES + 1)
    except OSError:
        return "missing"
    if len(raw) > MAX_GRAPH_BYTES:
        return "too_large"
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError, MemoryError):
        return "not_json"
    if not isinstance(data, dict) or not isinstance(data.get("graph"), dict):
        return "bad_shape"
    version = data["graph"].get("schema_version")
    if GRAPH_SCHEMA is None or not isinstance(version, (int, str)) or isinstance(version, bool) \
            or str(version) != GRAPH_SCHEMA:
        return "schema_mismatch"
    nodes, links = data.get("nodes"), data.get("links", data.get("edges"))
    if not isinstance(nodes, list) or not isinstance(links, list) or len(nodes) > MAX_GRAPH_NODES \
            or len(links) > MAX_GRAPH_EDGES:
        return "bad_shape"
    return {"nodes": nodes, "links": links}


async def import_graph(conn, user_id, path) -> dict:
    """Replace the person's Graphify links with what `path` (a graph.json) says, in one transaction. A refused file
    (missing, not a regular file, over MAX_GRAPH_BYTES, not JSON or nested too deep, the wrong shape or
    schema_version, too many nodes or links) changes nothing. Every value is checked before use (types, int4
    range, text Postgres can store); what fails is dropped and counted. Returns {ok, nodes, edges, dropped,
    refused_reason}."""
    uid = _uid(user_id)
    data = _parse_graph(Path(path))
    if isinstance(data, str):
        return _refused(data)
    paths = {r["path"]: r["id"] for r in await (await conn.execute(
        "select id, path from vault_notes where user_id = %s", (uid,))).fetchall()}
    dropped = 0
    node_note: dict[str, tuple[UUID, int | None]] = {}
    for n in data["nodes"]:
        nid = _text_ok(n.get("id"), 256) if isinstance(n, dict) else None
        rel = _rel_ok(n.get("source_file")) if isinstance(n, dict) else None
        if not nid or _NODE_ID_BAD.search(nid) or rel is None or rel not in paths:
            dropped += 1
            continue
        node_note[nid] = (paths[rel], _community(n.get("community")))
    want: dict[tuple[UUID, UUID, str], int | None] = {}
    for e in data["links"]:
        if not isinstance(e, dict) or not isinstance(e.get("source"), str) or not isinstance(e.get("target"), str):
            dropped += 1
            continue
        a, b = node_note.get(e["source"]), node_note.get(e["target"])
        label, prov = _graph_label(e.get("relation")), _rel_ok(e.get("source_file"))
        if a is None or b is None or label is None or prov is None or a[0] == b[0] \
                or paths.get(prov) not in (a[0], b[0]) or len(want) >= MAX_GRAPH_LINKS:
            dropped += 1
            continue
        key = (a[0], b[0], label)
        if key in want:
            dropped += 1
            continue
        want[key] = a[1]
    async with conn.transaction():
        await conn.execute("delete from vault_links where user_id = %s and origin = 'graphify'", (uid,))
        async with conn.cursor() as cur:
            await cur.executemany(
                """insert into vault_links (user_id, from_id, to_id, label, origin, community)
                   values (%s, %s, %s, %s, 'graphify', %s) on conflict do nothing""",
                [(uid, f, t, label, com) for (f, t, label), com in want.items()])
    return {"ok": True, "nodes": len(node_note), "edges": len(want), "dropped": dropped, "refused_reason": None}


def _clamp(v) -> int:
    return min(v, INT4[1]) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _scalar(v):
    """A result.json value as the panel may show it: bool, int (int4), finite float, short text, or None."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, int):
        return max(INT4[0], min(v, INT4[1]))
    if isinstance(v, float):
        return round(v, 1) if v == v and abs(v) < 1e9 else None
    if isinstance(v, str):
        return _text_ok(_CTRL.sub(" ", v)[:120], 120)
    return None


def _read_result(gdir: Path) -> tuple[dict, tuple] | None:
    """(result, file key) of <graph dir>/<user>/result.json, or None. A file that is not a small JSON object is
    returned as {"refused_reason": "result_invalid"} so it is recorded once and never retried."""
    path = gdir / "result.json"
    try:
        st = path.lstat()
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    if not stat.S_ISREG(st.st_mode) or st.st_size > 64 * 1024:
        return {"refused_reason": "result_invalid", "ok": False}, key
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {"refused_reason": "result_invalid", "ok": False}, key
    if not isinstance(data, dict):
        return {"refused_reason": "result_invalid", "ok": False}, key
    return data, key


def _local_day(raw) -> date | None:
    try:
        at = datetime.fromisoformat(raw) if isinstance(raw, str) and len(raw) <= 40 else None
    except ValueError:
        return None
    return to_local(at).date() if at and at.tzinfo else None


async def _fold_result(conn, uid: UUID, st, last: dict, res: dict, key: tuple) -> None:
    """One new result.json into vault_state: the checked scalars into last_graph_result; today's runs and notes
    counted by the app itself from runs that started (exit_code set), never fewer than the job reports; dirty_count
    less what the run saw."""
    clean = {k: _scalar(res.get(k)) for k in RESULT_KEYS}
    clean["ok"] = res.get("ok") is True
    reason = clean["refused_reason"]
    clean["refused_reason"] = None if reason is None else (reason if reason in REFUSALS else "other")
    last.update(clean)
    last["result_key"] = list(key)
    if clean["ok"] and clean["refused_reason"] is None and clean["exit_code"] in (0, None) and clean["at"]:
        last["last_good"] = {"at": clean["at"], "notes": clean["notes"], "duration_s": clean["duration_s"]}
    day = _local_day(res.get("at"))
    runs = notes = None
    if day is not None:
        same = bool(st and st["day_date"] == day)
        runs, notes = (st["day_runs"] if same else 0), (st["day_notes"] if same else 0)
        if isinstance(res.get("exit_code"), int) and not isinstance(res.get("exit_code"), bool):
            runs, notes = runs + 1, notes + _clamp(res.get("notes"))
        if res.get("day") == day.isoformat():
            runs, notes = max(runs, _clamp(res.get("day_runs"))), max(notes, _clamp(res.get("day_notes")))
        runs, notes = min(runs, INT4[1]), min(notes, INT4[1])
    await conn.execute(
        """insert into vault_state (user_id) values (%s) on conflict (user_id) do nothing""", (uid,))
    await conn.execute(
        """update vault_state set last_graph_result = %s, day_date = coalesce(%s, day_date),
               day_runs = coalesce(%s, day_runs), day_notes = coalesce(%s, day_notes),
               dirty_count = greatest(0, dirty_count - %s)
           where user_id = %s""",
        (json.dumps(last), day, runs, notes, _clamp(res.get("dirty_seen")), uid))


async def _graph_step(conn, uid: UUID) -> None:
    """Inside reconcile: without Graphify, drop its links (baseline only). With it, fold a new result.json into
    vault_state and import graph.json when it is newer than the last import."""
    if not graph_on():
        await conn.execute("delete from vault_links where user_id = %s and origin = 'graphify'", (uid,))
        return
    st = await (await conn.execute(
        "select last_graph_run, last_graph_result, day_date, day_runs, day_notes from vault_state "
        "where user_id = %s", (uid,))).fetchone()
    last = dict(st["last_graph_result"] or {}) if st else {}
    gdir = graph_root() / str(uid)
    got = _read_result(gdir)
    if got and list(got[1]) != last.get("result_key"):
        await _fold_result(conn, uid, st, last, *got)
    mtime = _graph_mtime(uid)
    if mtime is not None and (not st or st["last_graph_run"] is None or mtime > st["last_graph_run"]):
        res = await import_graph(conn, uid, gdir / "graphify-out" / "graph.json")
        last.update(nodes=res["nodes"], edges=res["edges"], dropped=res["dropped"])
        if not res["ok"]:
            last.update(ok=False, refused_reason=res["refused_reason"])
            log.warning("graph.json for %s not imported: %s", uid, res["refused_reason"])
        await conn.execute("update vault_state set last_graph_run = %s, last_graph_result = %s where user_id = %s",
                           (mtime, json.dumps(last), uid))


def _graph_mtime(uid: UUID) -> datetime | None:
    try:
        return datetime.fromtimestamp((graph_root() / str(uid) / "graphify-out" / "graph.json").lstat().st_mtime,
                                      UTC)
    except (OSError, ValueError, OverflowError):
        return None


async def _graph_step_guarded(conn, uid: UUID) -> None:
    """_graph_step in its own savepoint: whatever the job's files hold, a failure here is recorded as
    `import_error` (and the file is not retried) and never rolls back the rest of the reconcile."""
    try:
        async with conn.transaction():
            await _graph_step(conn, uid)
    except Exception:
        log.exception("graph import failed for %s", uid)
        async with conn.transaction():
            await conn.execute(
                """insert into vault_state (user_id) values (%s) on conflict (user_id) do nothing""", (uid,))
            await conn.execute(
                """update vault_state set last_graph_run = coalesce(%s, last_graph_run),
                       last_graph_result = coalesce(last_graph_result, '{}'::jsonb) || %s::jsonb
                   where user_id = %s""",
                (_graph_mtime(uid), json.dumps({"ok": False, "refused_reason": "import_error"}), uid))


async def graph_status(conn, user_id, now: datetime | None = None) -> dict:
    """For Settings → Memory: Graphify present or not, the last run and its result, today's runs and notes (local
    day: counters from another day read as 0), the limits."""
    uid = _uid(user_id)
    st = await (await conn.execute(
        "select last_graph_run, last_graph_result, day_date, day_runs, day_notes, dirty_count from vault_state "
        "where user_id = %s", (uid,))).fetchone()
    today = to_local(now).date()
    same = bool(st and st["day_date"] == today)
    last = (st["last_graph_result"] if st else None) or {}
    version = last.get("graphify_version") or (GRAPHIFY.name if GRAPHIFY else None)
    return {"graphify": graph_on(), "graphify_version": version if isinstance(version, str) else None,
            "last_import": st["last_graph_run"] if st else None,
            "last_result": (st["last_graph_result"] if st else None) or None,
            "today": {"day": today.isoformat(), "runs": st["day_runs"] if same else 0,
                      "notes": st["day_notes"] if same else 0},
            "dirty": st["dirty_count"] if st else 0, "limits": dict(GRAPH_LIMITS)}


# --- Settings → Memory: the Vault panel (Task 4) ------------------------------------------------------------------

REBUILDS: dict[UUID, dict] = {}  # rebuilds running in this process (the service runs one): started_at, by, progress
REBUILD_FAILED: dict[UUID, datetime] = {}  # the last rebuild of a person stopped with an error (cleared by success)
_rebuild_tasks: set = set()
HIDDEN_LIMIT = 20  # at most this many "Amount hidden" rows in the panel
REASONS = ("password", "access_key", "card_number", "bank_details", "personal_info", "other")
_PASSWORD_WORD = re.compile(r"\bpass(?:word|wd|code|phrase)?\b|\bpw\b|\bpwd\b|app[ -]?pass", re.IGNORECASE)
_FALLBACK_TITLE = {"memory": "A memory", "document": "A document", "playbook": "A playbook",
                   "plan": "A morning plan", "report": "An evening report", "agent_report": "A tracker report"}
_KIND_OF_TABLE = {t: k for k, t in DB_TABLE.items() if k in ROW_KINDS}


def _reason(raw: str, text: str) -> str:
    """vault_refusals.reason as the panel names it: a secret is a password or an access key."""
    if raw == "secret":
        return "password" if _PASSWORD_WORD.search(text) else "access_key"
    return raw if raw in REASONS else "other"


def _label(kind: str, when) -> str:
    """A refused note's name in the panel: its kind and the record's local date, never text from the record."""
    return f"{_FALLBACK_TITLE[kind]} from {to_local(when).day} {to_local(when).strftime('%b')}" if when \
        else _FALLBACK_TITLE[kind]


async def _refusals(conn, uid: UUID) -> list[dict]:
    """The person's refused notes for the panel: kind, id (for the Open link), a generic label with the record's
    date, the reason and when. Never the title or any other text of the record (fix round 2, R1: the filters read
    context, so no part of a refused record is safe to show)."""
    rows = await (await conn.execute(
        "select db_table, db_id, reason, at from vault_refusals where user_id = %s order by at desc, db_id",
        (uid,))).fetchall()
    if not rows:
        return []
    try:
        ctx = await _context(conn, uid, await _terms(conn, uid))
    except Exception:  # unreadable terms: the reason is named from the stored refusal only
        ctx = None
    out = []
    for r in rows:
        kind = _KIND_OF_TABLE.get(r["db_table"])
        if kind is None:
            continue
        text, when = "", r["at"]
        if ctx is not None:
            loaded = await _load(conn, ctx, kind, r["db_id"])
            if loaded:
                note = note_for(kind, loaded[0])
                text = f"{note.front['title']}\n{note.body}"  # read to name the reason only, never returned
                when = loaded[0].get("created_at") or when
        out.append({"kind": kind, "db_id": r["db_id"], "title": _label(kind, when),
                    "reason": _reason(r["reason"], text), "at": r["at"]})
    return out


def claim_rebuild(user_id, by: str) -> bool:
    """Mark a rebuild as running before anything else happens (M6: two quick clicks start one). False when one is."""
    uid = _uid(user_id)
    if uid in REBUILDS:
        return False
    REBUILDS[uid] = {"started_at": datetime.now(UTC), "by": by, "progress": Progress()}
    return True


def release_rebuild(user_id) -> None:
    REBUILDS.pop(_uid(user_id), None)


def rebuild_state(user_id) -> dict | None:
    st = REBUILDS.get(_uid(user_id))
    if not st:
        return None
    p = st["progress"]
    return {"started_at": st["started_at"], "by": st["by"], "done": min(p.done, p.total), "total": p.total}


def start_rebuild(pool, user_id, by: str, *, claimed: bool = False) -> bool:
    """Settings → Memory "Rebuild vault" as a background task in this process; False when one is running.
    `claimed`: the caller already holds the claim_rebuild entry."""
    uid = _uid(user_id)
    if not claimed and not claim_rebuild(uid, by):
        return False
    prog = REBUILDS[uid]["progress"]

    async def run():
        try:
            async with pool.connection() as conn:
                n = await (await conn.execute("select count(*) as n from vault_notes where user_id = %s",
                                              (uid,))).fetchone()
                prog.total = n["n"]
                await rebuild(conn, uid, progress=prog)
            REBUILD_FAILED.pop(uid, None)
        except Exception:
            log.exception("vault rebuild failed for user %s; the old notes stay in use", uid)
            REBUILD_FAILED[uid] = datetime.now(UTC)
        finally:
            REBUILDS.pop(uid, None)

    task = asyncio.get_running_loop().create_task(run())
    _rebuild_tasks.add(task)
    task.add_done_callback(_rebuild_tasks.discard)
    return True


def _week(now: datetime | None) -> date:
    d = to_local(now).date()
    return d - timedelta(days=d.weekday())  # the local week, from Monday


async def not_found_week(conn, user_id, now: datetime | None = None) -> int:
    st = await (await conn.execute("select not_found_count_week, not_found_week from vault_state where user_id = %s",
                                   (_uid(user_id),))).fetchone()
    return st["not_found_count_week"] if st and st["not_found_week"] == _week(now) else 0


async def status(conn, user_id, now: datetime | None = None) -> dict:
    """Everything the Vault panel shows for one person (spec 19.3): on or off, notes per kind, links, the last
    reconcile, refused notes with their reasons, notes holding [amount], the graph (graph_status), a rebuild in
    progress, the week's "not found" count (19.4) and ICM (not installed)."""
    uid = _uid(user_id)
    on = await enabled(conn, uid)
    st = await (await conn.execute(
        "select last_reconcile, not_found_count_week, not_found_week from vault_state where user_id = %s",
        (uid,))).fetchone()
    week = _week(now)
    out = {"enabled": on, "icm": {"installed": False},
           "not_found_week": st["not_found_count_week"] if st and st["not_found_week"] == week else 0,
           "rebuilding": rebuild_state(uid),
           "rebuild_failed_at": REBUILD_FAILED.get(uid)}
    if not on:
        return out
    counts = {k: 0 for k in KINDS}
    for r in await (await conn.execute(
            "select kind, count(*) as n from vault_notes where user_id = %s group by kind", (uid,))).fetchall():
        counts[r["kind"]] = r["n"]
    links = (await (await conn.execute("select count(*) as n, count(*) filter (where origin = 'app') as app "
                                       "from vault_links where user_id = %s", (uid,))).fetchone())
    hidden = await (await conn.execute(
        """select kind, db_id, title, updated_at from vault_notes
           where user_id = %s and kind = any(%s) and redacted
           order by updated_at desc, id limit %s""", (uid, list(ROW_KINDS), HIDDEN_LIMIT + 1))).fetchall()
    return {**out, "counts": counts, "notes": sum(counts.values()),
            "row_notes": sum(counts[k] for k in ROW_KINDS),  # records only: "Empty" ignores link-target stubs (I1)
            "links": links["n"], "app_links": links["app"],
            "last_reconcile": st["last_reconcile"] if st else None,
            "refused": await _refusals(conn, uid),
            "hidden": [{"kind": h["kind"], "db_id": h["db_id"], "title": h["title"]} for h in hidden[:HIDDEN_LIMIT]],
            "hidden_more": len(hidden) > HIDDEN_LIMIT,
            "graph": await graph_status(conn, uid, now)}


NOT_FOUND_MIN_SHARED = 2  # a note counts as "was there" only when it shares at least this many words (M1)
NOT_FOUND_LOCK_TIMEOUT = "2s"  # the count never waits on a rebuild's row lock for longer (I2)


async def was_there(conn, user_id, query: str) -> list[UUID]:
    """For the 19.4 counter: the notes (not link targets), still valid at call time, that a looser match finds for
    `query`: at least NOT_FOUND_MIN_SHARED and at least half of the query's words (stemmed), any order. A query of
    one meaningful word finds none. Raises VaultOff."""
    uid = _uid(user_id)
    chk = await _checker(conn, uid)
    q = _norm(query or "").strip()[:200]
    if not q:
        return []
    rows = await (await conn.execute(
        f"""with l as (select distinct lexeme from unnest(to_tsvector('english', %(q)s)))
            select {_NOTE_COLS}, count(*) as m from vault_notes n join l on n.search @@ quote_literal(l.lexeme)::tsquery
            where n.user_id = %(u)s and n.kind <> all(%(stubs)s)
            group by n.id having count(*) >= %(min)s and count(*) * 2 >= (select count(*) from l)
            order by m desc, n.updated_at desc, n.id limit 20""",
        {"q": q, "u": uid, "stubs": list(STUB_KINDS), "min": NOT_FOUND_MIN_SHARED})).fetchall()
    return [r["id"] for r in rows if await chk.ok(dict(r))][:5]


async def count_not_found(conn, user_id, turn_id, queries, now: datetime | None = None) -> bool:
    """Spec 19.4: an answer said the records could not show something while search_memory found nothing for
    `queries`, yet a note for one of them is in the vault. Counted once per turn and local week (the trigger to
    consider ICM is more than five a week), with the matched note ids kept for audit (not_found_matches). Returns
    whether this turn was counted now. Never raises VaultOff; a lock held longer than NOT_FOUND_LOCK_TIMEOUT (a
    rebuild running) raises psycopg's LockNotAvailable, which the caller logs."""
    uid = _uid(user_id)
    try:
        notes: list[UUID] = []
        for q in queries:
            notes = await was_there(conn, uid, q)
            if notes:
                break
    except VaultOff:
        return False
    if not notes:
        return False
    week = _week(now)
    async with conn.transaction():
        await conn.execute(f"set local lock_timeout = '{NOT_FOUND_LOCK_TIMEOUT}'")
        await conn.execute("insert into vault_state (user_id) values (%s) on conflict (user_id) do nothing", (uid,))
        st = await (await conn.execute(
            "select not_found_week, not_found_turns, not_found_matches from vault_state where user_id = %s for update",
            (uid,))).fetchone()
        same = st["not_found_week"] == week
        turns = list(st["not_found_turns"] or []) if same else []
        matches = list(st["not_found_matches"] or []) if same else []
        tid = UUID(str(turn_id))
        if tid in turns:
            return False
        matches.append({"turn": str(tid), "notes": [str(n) for n in notes]})
        await conn.execute(
            """update vault_state set not_found_week = %s, not_found_turns = %s, not_found_matches = %s,
                   not_found_count_week = %s where user_id = %s""",
            (week, turns + [tid], json.dumps(matches), len(turns) + 1, uid))
    return True


# --- reading: search_memory and memory_links (spec 19.2, 19.3) ---------------------------------------------------

SEARCH_HITS = 12  # search_memory returns at most this many hits
NEIGHBOURS = 40  # memory_links returns at most this many neighbours
HIT_LINKS = 8  # each search hit lists at most this many of its links
CANDIDATES = 50  # full-text matches ranked before the one-hop bonus (and at most this many bonus-only notes)
HOP_BONUS = 0.5  # a note one hop from a match gains this share of the best linked match's rank
EDGE_FACTOR = 3  # edges read per note: this many times what is kept (room for stale ones), never a whole hub
SNIPPET_CHARS = 240
_REF_PREFIX = {"document": "D", "memory": "M", "agent_report": "T"}  # the row's own citable id, where one exists


class VaultOff(Exception):
    """The person has no memory vault (users.vault_enabled off, or the account disabled)."""


def note_ref(row: dict) -> str | None:
    """The source row's own evidence id (D:/M:/T:) a V: hit resolves to for citations, or None (playbooks, plans,
    reports and link targets have none)."""
    prefix = _REF_PREFIX.get(row["kind"])
    return f"{prefix}:{row['db_id']}" if prefix else None


def parse_ref(raw) -> UUID | None:
    """A V: id (or a bare note id) -> the note id, else None."""
    text = str(raw or "").strip()
    if text[:2].upper() == "V:":
        text = text[2:].strip()
    try:
        return UUID(text)
    except ValueError:
        return None


class _Checker:
    """The call-time check (spec 19.3, Review Focus 4): an index row counts only when its source row, re-read in this
    connection, is still eligible (exists, not deleted, discarded, superseded or archived) and would be written with
    the same title, trust label, source, version and body. Otherwise it is dropped, also between reconciles. The
    Links section alone (which changes when another note appears) does not drop a note: links are served from
    vault_links, each end checked on its own. Bodies are read only for the notes checked."""

    def __init__(self, conn, ctx: _Ctx, known: set):
        self.conn, self.ctx, self.known, self.seen, self.labels = conn, ctx, known, {}, {}

    def label(self, raw: str) -> str | None:
        """A link label as it may be served now: through the note filters with today's private terms (final review
        A1: a label stored before a term became private, or one Graphify wrote, is never served verbatim). None when
        the filters would refuse it; the link is then not served."""
        if raw not in self.labels:
            out, why = filter_body(raw or "", self.ctx.terms)
            self.labels[raw] = out.strip() if why is None and out and out.strip() else None
        return self.labels[raw]

    async def ok(self, row: dict) -> bool:
        nid = row["id"]
        if nid not in self.seen:
            self.seen[nid] = await self._check(row)
        return self.seen[nid]

    async def _body(self, nid: UUID) -> str | None:
        got = await (await self.conn.execute("select body from vault_notes where id = %s and user_id = %s",
                                             (nid, self.ctx.user_id))).fetchone()
        return got["body"] if got else None

    async def _check(self, row: dict) -> bool:
        if row["user_id"] != self.ctx.user_id or row["kind"] not in KINDS:
            return False
        loaded = await _load(self.conn, self.ctx, row["kind"], row["db_id"])
        if not loaded:
            return False
        d = _draft(self.ctx, row["kind"], loaded[0])
        if d.refusal or d.id != row["id"]:
            return False
        _finish(self.ctx, d, self.known | {d.id})
        f = d.note.front
        if (f["title"], f["trust"], bool(f["untrusted"]), f["source"], f["agent"], int(f["version"]), d.path) != \
                (row["title"], row["trust"], bool(row["untrusted"]), row["source"], row["agent"], int(row["version"]),
                 row["path"]):
            return False
        body = row["body"] if "body" in row else await self._body(row["id"])
        return d.body == body


async def _checker(conn, uid: UUID) -> _Checker:
    if not await enabled(conn, uid):
        raise VaultOff("memory vault is off for this account")
    ctx = await _context(conn, uid, await _terms(conn, uid))
    return _Checker(conn, ctx, await _known(conn, uid))


# no body: the checker reads it for the notes it checks only (I5)
_NOTE_COLS = ("n.id, n.user_id, n.kind, n.title, n.trust, n.untrusted, n.source, n.agent, n.db_table, n.db_id, "
              "n.version, n.path, n.updated_at")


async def _notes(conn, uid: UUID, ids) -> dict[UUID, dict]:
    if not ids:
        return {}
    rows = await (await conn.execute(
        f"select {_NOTE_COLS}, left(n.body, {SNIPPET_CHARS}) as snippet from vault_notes n "
        "where n.user_id = %s and n.id = any(%s)", (uid, list(ids)))).fetchall()
    return {r["id"]: dict(r) for r in rows}


async def _edges(conn, uid: UUID, ids, per_note: int) -> list[dict]:
    """The links touching `ids`, in either direction, as {note, other, label, origin}: at most `per_note` per note
    (app links first, then by label and the other note's newest update), so a hub never loads whole."""
    if not ids:
        return []
    rows = await (await conn.execute(
        """select note, other, label, origin from (
               select e.note, e.other, e.label, e.origin,
                      row_number() over (partition by e.note
                                         order by e.origin, e.label, o.updated_at desc, e.other) as rn
               from (select from_id as note, to_id as other, label, origin from vault_links
                     where user_id = %(u)s and from_id = any(%(ids)s)
                     union all
                     select to_id, from_id, label, origin from vault_links
                     where user_id = %(u)s and to_id = any(%(ids)s) and to_id <> from_id) e
               join vault_notes o on o.id = e.other and o.user_id = %(u)s) x
           where rn <= %(n)s order by note, rn""", {"u": uid, "ids": list(ids), "n": per_note})).fetchall()
    return [dict(r) for r in rows if r["other"] != r["note"]]


def _public(row: dict) -> dict:
    return {k: row[k] for k in ("id", "kind", "title", "trust", "untrusted", "source", "agent", "db_id", "updated_at")} \
        | {"ref": note_ref(row)}


async def search(conn, user_id, query: str, kinds=None, since: datetime | None = None,
                 limit: int = SEARCH_HITS) -> list[dict]:
    """The person's vault notes matching `query`, best first: full-text rank (title weighted) plus a bonus for a note
    one hop from another match (HOP_BONUS of the best linked match's rank; a linked note that does not match itself
    can come in on the bonus alone, except a link target stub unless `kinds` asks for stubs). `kinds` and `since`
    (updated at or after) narrow the candidates in SQL, before any cut. Every hit passes the call-time check; at most
    `limit` (<= SEARCH_HITS). Each hit: id, kind, title, snippet, trust, untrusted, source, agent, db_id, updated_at,
    ref (D:/M:/T: or None) and links [{id, label, origin}] (checked too). Raises VaultOff."""
    uid = _uid(user_id)
    limit = max(1, min(int(limit), SEARCH_HITS))
    chk = await _checker(conn, uid)
    q = _norm(query or "").strip()[:200]
    if not q:
        return []
    kinds = list(kinds) if kinds else None
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    async def ranked(k, t) -> dict[UUID, dict]:
        rows = await (await conn.execute(
            f"""with q as (select websearch_to_tsquery('english', %(q)s) as tsq)
                select {_NOTE_COLS},
                       left(ts_headline('english', n.body, q.tsq,
                                        'StartSel="",StopSel="",MaxWords=35,MinWords=10,MaxFragments=1'),
                            {SNIPPET_CHARS}) as snippet,
                       ts_rank_cd(n.search, q.tsq)::float8
                           + case when n.title ilike %(like)s then 0.1 else 0 end as rank
                from vault_notes n, q
                where n.user_id = %(u)s and (n.search @@ q.tsq or n.title ilike %(like)s)
                  and (%(kinds)s::text[] is null or n.kind = any(%(kinds)s))
                  and (%(since)s::timestamptz is null or n.updated_at >= %(since)s)
                order by rank desc, n.updated_at desc, n.id limit {CANDIDATES}""",
            {"q": q, "like": like, "u": uid, "kinds": k, "since": t})).fetchall()
        return {r["id"]: dict(r) for r in rows}
    # the filters apply in SQL, before the cut (fix round 1, I1); the bonus still comes from every kind of match
    matches = await ranked(kinds, since)
    sources = await ranked(None, None) if kinds or since is not None else matches
    bonus: dict[UUID, float] = defaultdict(float)
    for e in await _edges(conn, uid, set(sources), HIT_LINKS * EDGE_FACTOR):  # the note at the other end gains
        bonus[e["other"]] = max(bonus[e["other"]], HOP_BONUS * sources[e["note"]]["rank"])
    best = sorted((n for n in bonus if n not in matches), key=lambda n: (-bonus[n], str(n)))[:CANDIDATES]
    extra = {}
    for n, row in (await _notes(conn, uid, set(best))).items():
        if (kinds and row["kind"] not in kinds) or (not kinds and row["kind"] in STUB_KINDS):
            continue
        if since is not None and row["updated_at"] < since:
            continue
        extra[n] = row
    cands = {**extra, **matches}
    score = {n: (matches[n]["rank"] if n in matches else 0.0) + bonus.get(n, 0.0) for n in cands}
    order = sorted(cands, key=lambda n: (-score[n], -cands[n]["updated_at"].timestamp(), str(n)))
    hits = []
    for n in order:
        if not await chk.ok(cands[n]):
            continue
        hits.append({**_public(cands[n]), "snippet": cands[n]["snippet"] or ""})
        if len(hits) >= limit:
            break
    hit_edges = await _edges(conn, uid, {h["id"] for h in hits}, HIT_LINKS * EDGE_FACTOR)
    others = await _notes(conn, uid, {e["other"] for e in hit_edges})
    for h in hits:
        h["links"] = []
        for e in hit_edges:
            if e["note"] != h["id"] or len(h["links"]) >= HIT_LINKS:
                continue
            o, label = others.get(e["other"]), chk.label(e["label"])
            if o is not None and label is not None and await chk.ok(o) and \
                    not any(x["id"] == o["id"] and x["label"] == label for x in h["links"]):
                h["links"].append({"id": o["id"], "label": label, "origin": e["origin"]})
    return hits


async def get(conn, user_id, note_id) -> dict | None:
    """One of the person's notes by id, call-time checked (body included), or None. Raises VaultOff."""
    uid = _uid(user_id)
    chk = await _checker(conn, uid)
    nid = parse_ref(note_id)
    row = (await _notes(conn, uid, {nid})).get(nid) if nid else None
    if row is None:
        return None
    row["body"] = await chk._body(nid)
    if row["body"] is None or not await chk.ok(row):
        return None
    return {**_public(row), "body": row["body"]}


async def links(conn, user_id, note_id) -> dict | None:
    """A note's neighbours (links in either direction, each call-time checked), at most NEIGHBOURS: {note, neighbours:
    [{id, kind, title, trust, untrusted, source, agent, label, origin}]}; None when the id is not one of the person's
    current notes. Raises VaultOff."""
    uid = _uid(user_id)
    chk = await _checker(conn, uid)
    nid = parse_ref(note_id)
    row = (await _notes(conn, uid, {nid})).get(nid) if nid else None
    if row is None or not await chk.ok(row):
        return None
    edges = await _edges(conn, uid, {nid}, NEIGHBOURS * EDGE_FACTOR)
    others = await _notes(conn, uid, {e["other"] for e in edges})
    out, seen = [], set()
    for e in sorted(edges, key=lambda e: (e["origin"] != "app", _LINK_ORDER.get(e["label"], 9), e["label"],
                                          -others[e["other"]]["updated_at"].timestamp() if e["other"] in others else 0,
                                          str(e["other"]))):
        o, label = others.get(e["other"]), chk.label(e["label"])
        key = (e["other"], label, e["origin"])
        if o is None or label is None or key in seen or not await chk.ok(o):
            continue
        seen.add(key)
        out.append({**_public(o), "label": label, "origin": e["origin"]})
        if len(out) >= NEIGHBOURS:
            break
    return {"note": _public(row), "neighbours": out}


# --- write-through hooks: after the row's commit, never raising -------------------------------------------------

@contextlib.asynccontextmanager
async def _conn(db):
    if hasattr(db, "getconn"):  # a pool: a connection of its own
        async with db.connection() as conn:
            yield conn
    else:
        yield db


async def hook(db, user_id, kind: str, db_id) -> None:
    """Write-through for one row (create, update, delete, discard, "written by me", approval...): call it after the
    row's transaction committed. Never raises."""
    try:
        async with _conn(db) as conn:
            await write(conn, user_id, kind, {"id": db_id})
    except Exception:
        log.exception("vault write failed (%s %s); the hourly reconcile retries", kind, db_id)


async def hook_thread(db, user_id, thread_id) -> None:
    """A conversation was archived: its morning plan and evening report notes go."""
    try:
        async with _conn(db) as conn:
            async with conn.transaction():
                plans = await (await conn.execute(
                    "select id from proposals where user_id = %s and thread_id = %s and kind = 'morning_plan'",
                    (user_id, thread_id))).fetchall()
                reports = await (await conn.execute(
                    "select id from orchestrator_turns where user_id = %s and thread_id = %s and question like %s",
                    (user_id, thread_id, EVENING_HEAD + "%"))).fetchall()
            for kind, rows in (("plan", plans), ("report", reports)):
                for r in rows:
                    await write(conn, user_id, kind, r)
    except Exception:
        log.exception("vault update for archived thread %s failed; the hourly reconcile retries", thread_id)


async def hook_playbooks(db, user_id, agent_key: str) -> None:
    """A playbook card was approved: the new active version is written, the superseded one removed."""
    try:
        async with _conn(db) as conn:
            async with conn.transaction():
                rows = await (await conn.execute(
                    "select id from playbooks where user_id = %s and agent_key = %s "
                    "and status in ('active', 'superseded')", (user_id, agent_key))).fetchall()
            for r in rows:
                await write(conn, user_id, "playbook", r)
    except Exception:
        log.exception("vault update for playbooks of %s failed; the hourly reconcile retries", agent_key)


async def hook_reconcile(db, user_id) -> None:
    """Reconcile now (the owner changed the personal-terms list, or switched the vault on). Never raises."""
    try:
        async with _conn(db) as conn:
            await reconcile(conn, user_id)
    except Exception:
        log.exception("vault reconcile failed for user %s; the hourly reconcile retries", user_id)


async def hook_rebuild(db, user_id) -> None:
    try:
        async with _conn(db) as conn:
            await rebuild(conn, user_id)
    except Exception:
        log.exception("vault rebuild failed for user %s; the hourly reconcile retries", user_id)


async def hook_purge(db, user_id) -> None:
    """Account removed or vault switched off: the folder goes in the same request. Never raises."""
    try:
        async with _conn(db) as conn:
            await purge(conn, user_id)
    except Exception:
        log.exception("vault removal failed for user %s; the hourly reconcile retries", user_id)


async def hook_stubs(pool) -> None:
    """The registry was synced: agent stubs of every person with the vault on are brought up to date."""
    try:
        async with pool.connection() as conn:
            rows = await (await conn.execute(
                "select id from users where vault_enabled and disabled_at is null and role = 'owner'")).fetchall()
        for r in rows:
            async with pool.connection() as conn:
                uid = r["id"]
                async with _locks[uid]:
                    async with conn.transaction():
                        ctx = await _context(conn, uid, await _terms(conn, uid))
                        res = await _sync_kinds(conn, ctx, STUB_KINDS, user_dir(uid))
                        await _mark_dirty(conn, uid, res["written"] + res["removed"])
    except Exception:
        log.exception("vault agent stubs failed; the hourly reconcile retries")

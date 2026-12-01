"""Release 3.10 Task 8: Pond's narrow Google Drive client.

Pond holds `drive.file` only, so Google shows it nothing but the files and folders Pond made. On top of that this
client refuses, before anything is sent:

- any path but `/drive/v3/files[/<id>]` and `/upload/drive/v3/files[/<id>]` on www.googleapis.com (never
  `permissions`, `drives` or `about`; never a full URL);
- a request that does not name its `fields`;
- any `q` but the two fixed shapes: the folder lookup by Pond's appProperties (the kind is one of FOLDERS' keys) and
  the list of Pond's files in a folder whose id is Pond's own (from drive_folders or Google's answer). Agent text
  (titles, venture names) never reaches a `q` or a header: the file name goes only in the JSON metadata.

Every request goes through `calendar_google._send`, so a timeout or a dropped connection is
GoogleError("unavailable") with no request text, on the outbound client that reaches Google's two hosts only, with no
redirects. The access token comes from `calendar_google.access_token` (one retry after a 401 with a fresh one); the
chunk PUTs go to the resumable session URL, which is checked to be www.googleapis.com's upload path with an
`upload_id` and carry no token (the session URL is the upload's credential). No token, session URL, file byte or
answer body is ever logged; httpx's own request lines (which name the URL) are kept below the log level.
"""
import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import AsyncIterator
from datetime import date
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

from . import calendar_google
from .calendar_google import DRIVE_NOT_CONNECTED, DRIVE_SCOPE, GoogleError

log = logging.getLogger("uacc.drive")
# httpx logs every request's URL at INFO; a resumable session URL is a credential, so those lines stay unwritten
for _name in ("httpx", "httpcore"):
    if logging.getLogger(_name).level < logging.WARNING:
        logging.getLogger(_name).setLevel(logging.WARNING)

API = "https://www.googleapis.com"
FILES = "/drive/v3/files"
UPLOAD = "/upload/drive/v3/files"
CHUNK = 8 * 2**20  # a multiple of 256 KiB, as Google requires of every chunk but the last
CHUNK_TIMEOUT_S = 60
TRIES = 5
SAVE_LIMIT_S = 15 * 60
RETRY_WAIT_S = 1.0  # times the try number, between tries of one chunk (tests set 0)
FOLDER_MIME = "application/vnd.google-apps.folder"
FOLDERS = {"root": "Pond", "decks": "Decks", "documents": "Documents", "videos": "Videos"}
MIME = {".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pdf": "application/pdf", ".mp4": "video/mp4"}
FIELDS = "id,name,webViewLink,size"
NAME_STEM_MAX = 80
CLASH_MAX = 99
LIST_PAGE = 1000
LIST_PAGES = 5
PROPERTY_MAX = 124  # Drive's limit on an appProperties key plus its value, in bytes

GONE = "The upload expired."
TOO_LONG = "The save took too long."
SIZE_CHANGED = "The file changed while it was saved."
NAME_CLASH = "That folder already has too many files of this name."
# Fix round 1: Drive's own plain words for Google's answers (never 3.8's calendar words)
FULL = "Your Google Drive is full. Free some space first."
BUSY = "Google Drive is busy; wait a few minutes."
REFUSED = "Google Drive refused this save. If it happens again, reconnect Google in Settings → Google."
NO_FOLDER = "Google Drive has no such folder."
NO_FILE = "Google Drive has no such file."
ENDED = "Google access ended. Connect again in Settings → Google."
DOWN = "Google Drive did not answer; wait a minute."
BAD = "Google Drive could not do this save."
BAD_ANSWER = "Google Drive gave an answer Pond cannot use."
SIGN_IN = "Pond could not sign in to Google Drive. An owner may check Pond's Google app in Settings → Google."
# Task 9: Drive's request quotas (per project, per day, sharing) are "busy", retried like the rate limits; only a full
# Drive (storageQuotaExceeded) is FULL
RATE_REASONS = frozenset({"userRateLimitExceeded", "rateLimitExceeded", "quotaExceeded", "dailyLimitExceeded",
                          "sharingRateLimitExceeded"})
QUOTA_REASONS = frozenset({"storageQuotaExceeded"})

_PATH = re.compile(r"/(upload/)?drive/v3/files(/[A-Za-z0-9_-]{1,200})?")
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_UPLOAD_ID = re.compile(r"[A-Za-z0-9_.~-]{1,1000}")
_REFUSED_WORDS = ("permissions", "drives", "about")
_PROPERTY = re.compile(r"[A-Za-z0-9_.-]{1,40}")


def folder_q(kind: str) -> str:
    """The one folder lookup: Pond's folder of this kind, not trashed (kind is a FOLDERS key, never agent text)."""
    if kind not in FOLDERS:
        raise ValueError(f"unknown Drive folder kind {kind!r}")
    return ("appProperties has { key='pond' and value='folder' } and appProperties has { key='kind' and "
            f"value='{kind}' }} and trashed = false")


def files_q(folder_id: str) -> str:
    """The one file list: Pond's files in Pond's folder, not trashed."""
    _check_id(folder_id)
    return f"'{folder_id}' in parents and appProperties has {{ key='pond' and value='file' }} and trashed = false"


_FIXED_Q = (re.compile(r"appProperties has \{ key='pond' and value='folder' \} and appProperties has \{ key='kind' "
                       r"and value='(root|decks|documents|videos)' \} and trashed = false"),
            re.compile(r"'[A-Za-z0-9_-]{1,200}' in parents and appProperties has \{ key='pond' and value='file' \} "
                       r"and trashed = false"))


def _check_id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise GoogleError("bad_request", BAD)
    return value


def _reason(resp: httpx.Response) -> str | None:
    """The first `error.errors[].reason` of a Google error answer, or None. The body itself is never logged."""
    try:
        body = resp.json()
    except ValueError:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    items = err.get("errors") if isinstance(err, dict) else None
    if isinstance(items, list) and items and isinstance(items[0], dict) and isinstance(items[0].get("reason"), str):
        return items[0]["reason"][:100]
    return None


def _rate_limited(resp: httpx.Response) -> bool:
    return resp.status_code == 429 or (resp.status_code == 403 and _reason(resp) in RATE_REASONS)


def drive_error(resp: httpx.Response, *, missing: str = NO_FILE) -> GoogleError:
    """A Google answer that is not a success, as a GoogleError with Drive's plain words (`missing` for a 404)."""
    status = resp.status_code
    if status == 401:
        return GoogleError("forbidden", ENDED, status=status)
    if _rate_limited(resp):
        return GoogleError("unavailable", BUSY, status=status)
    if status == 403:
        return GoogleError("forbidden", FULL if _reason(resp) in QUOTA_REASONS else REFUSED, status=status)
    if status == 404:
        return GoogleError("not_found", missing, status=status)
    if status == 410:
        return GoogleError("gone", GONE, status=status)
    if status >= 500:
        return GoogleError("unavailable", DOWN, status=status)
    return GoogleError("bad_request", BAD, status=status)


async def _drive_ready(conn, user_id: UUID) -> None:
    """A working connection without Drive is refused here, before Google is asked; a missing or 'reconnect' one is
    left to access_token, which answers 3.8's words."""
    row = await (await conn.execute("select status, scopes from calendar_connections where user_id = %s",
                                    (user_id,))).fetchone()
    if row is None:
        raise GoogleError("invalid_grant", DRIVE_NOT_CONNECTED)
    if row["status"] != "ok":
        raise GoogleError("invalid_grant", ENDED)
    if DRIVE_SCOPE not in (row["scopes"] or []):
        raise GoogleError("forbidden", DRIVE_NOT_CONNECTED)


async def _call(conn, user_id: UUID, method: str, path: str, *, params=None, json=None, headers=None, content=None,
                timeout=calendar_google.TIMEOUT_S, deadline: float | None = None) -> httpx.Response:
    """One Drive request as this user, answered whatever its status: one retry on a 401 with a fresh token, and a
    rate-limited answer (429, or a 403 whose reason is in RATE_REASONS) tried again up to TRIES times in all, never
    past `deadline` (time.monotonic): each try's timeout is cut to what is left of it (Task 9), and none is sent once
    it has passed (GoogleError("unavailable", TOO_LONG)). Refused with GoogleError("bad_request") before anything is sent: a path
    outside FILES / UPLOAD (or naming permissions, drives or about), no `fields`, or a `q` that is not one of the two
    fixed shapes."""
    if not isinstance(path, str) or not _PATH.fullmatch(path) or any(w in path for w in _REFUSED_WORDS):
        raise GoogleError("bad_request", BAD)
    params = dict(params or {})
    if not isinstance(params.get("fields"), str) or not params["fields"]:
        raise GoogleError("bad_request", BAD)
    if "q" in params and not any(p.fullmatch(str(params["q"])) for p in _FIXED_Q):
        raise GoogleError("bad_request", BAD)
    await _drive_ready(conn, user_id)
    refreshed, tries = False, 0
    while True:
        try:
            token = await calendar_google.access_token(conn, user_id)
        except GoogleError as exc:  # 3.8's errors carry calendar words: Drive says its own
            words = {"invalid_grant": ENDED, "unavailable": DOWN}.get(exc.code, SIGN_IN)
            raise GoogleError(exc.code, words, status=exc.status) from None
        wait_s = timeout
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise GoogleError("unavailable", TOO_LONG)
            wait_s = min(timeout, left)
        try:
            resp = await calendar_google._send(
                method, API + path, params=params, json=json, content=content, timeout=wait_s,
                headers={**(headers or {}), "Authorization": f"Bearer {token}"})
        except GoogleError:
            raise GoogleError("unavailable", DOWN) from None
        if resp.status_code == 401:
            calendar_google.clear_cache(user_id)
            if not refreshed:
                refreshed = True
                continue
            return resp
        if _rate_limited(resp):
            tries += 1
            wait = RETRY_WAIT_S * tries
            if tries < TRIES and (deadline is None or time.monotonic() + wait < deadline):
                await asyncio.sleep(wait)
                continue
        return resp


def _json(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        raise GoogleError("unavailable", BAD_ANSWER) from None
    if not isinstance(body, dict):
        raise GoogleError("unavailable", BAD_ANSWER)
    return body


def _ok(resp: httpx.Response, *, missing: str = NO_FILE) -> dict:
    if 200 <= resp.status_code < 300:
        return _json(resp)
    raise drive_error(resp, missing=missing)


# --- folders -------------------------------------------------------------------------------------------------------

async def _stored(conn, user_id: UUID, kind: str) -> str | None:
    row = await (await conn.execute("select folder_id from drive_folders where user_id = %s and kind = %s",
                                    (user_id, kind))).fetchone()
    return row["folder_id"] if row else None


async def _store(conn, user_id: UUID, kind: str, folder_id: str) -> None:
    async with conn.transaction():
        await conn.execute(
            """insert into drive_folders (user_id, kind, folder_id) values (%s, %s, %s)
               on conflict (user_id, kind) do update set folder_id = excluded.folder_id""",
            (user_id, kind, folder_id))


async def ensure_folder(conn, user_id: UUID, kind: str, *, deadline: float | None = None) -> str:
    """The id of the person's Pond folder of this kind ("root" is "Pond" in My Drive; the others are in it). The
    stored id while Google says it is not trashed (moved or renamed, it is still followed); else Pond's folder found
    by its appProperties; else a new one. The id is stored either way. No request runs past `deadline`
    (time.monotonic), when one is given (a save's)."""
    if kind not in FOLDERS:
        raise ValueError(f"unknown Drive folder kind {kind!r}")
    stored = await _stored(conn, user_id, kind)
    if stored is not None and _ID.fullmatch(stored):
        resp = await _call(conn, user_id, "GET", f"{FILES}/{stored}", params={"fields": "id,trashed"},
                           deadline=deadline)
        if resp.status_code != 404:
            body = _ok(resp)
            if body.get("trashed") is False:
                return stored
    found = _ok(await _call(conn, user_id, "GET", FILES,
                            params={"q": folder_q(kind), "fields": "files(id)", "pageSize": 1, "spaces": "drive"},
                            deadline=deadline))
    files = found.get("files")
    if isinstance(files, list) and files and isinstance(files[0], dict) and isinstance(files[0].get("id"), str) \
            and _ID.fullmatch(files[0]["id"]):
        folder_id = files[0]["id"]
    else:
        meta = {"name": FOLDERS[kind], "mimeType": FOLDER_MIME, "appProperties": {"pond": "folder", "kind": kind}}
        if kind != "root":
            meta["parents"] = [await ensure_folder(conn, user_id, "root", deadline=deadline)]
        folder_id = _check_id(_ok(await _call(conn, user_id, "POST", FILES, params={"fields": "id"},
                                              json=meta, deadline=deadline)).get("id"))
    await _store(conn, user_id, kind, folder_id)
    return folder_id


async def children_names(conn, user_id: UUID, folder_id: str, *, deadline: float | None = None) -> set[str]:
    """The names of Pond's files in this Pond folder (not trashed): at most LIST_PAGES pages of LIST_PAGE."""
    q = files_q(folder_id)
    names: set[str] = set()
    token = None
    for _ in range(LIST_PAGES):
        params = {"q": q, "pageSize": LIST_PAGE, "fields": "nextPageToken,files(name)", "spaces": "drive"}
        if token:
            params["pageToken"] = token
        body = _ok(await _call(conn, user_id, "GET", FILES, params=params, deadline=deadline))
        for f in body.get("files") if isinstance(body.get("files"), list) else []:
            if isinstance(f, dict) and isinstance(f.get("name"), str):
                names.add(f["name"])
        token = body.get("nextPageToken")
        if not isinstance(token, str) or not token or len(token) > 2000:
            break
    return names


# --- names ---------------------------------------------------------------------------------------------------------

def _clean(text: str | None) -> str:
    """Letters, digits, spaces, dashes and dots kept; anything else becomes a space; runs of spaces collapsed;
    leading dots (and spaces) stripped."""
    out = []
    for ch in unicodedata.normalize("NFC", text or ""):
        out.append(ch if ch.isalpha() or ch.isdigit() or ch in " -." else " ")
    return re.sub(r" +", " ", "".join(out)).strip().lstrip(". ").strip()


def drive_name(day: date, venture_title: str | None, title: str, ext: str, taken: set[str]) -> str:
    """`YYYY-MM-DD <Venture> - <title><ext>`, the stem at most NAME_STEM_MAX characters; a name in
    `taken` gets " (2)" .. " (99)" (inside the limit). GoogleError("bad_request") when all of those are taken."""
    if ext not in MIME:
        raise ValueError(f"unknown Drive file extension {ext!r}")
    venture, what = _clean(venture_title), _clean(title) or "Untitled"
    stem = f"{day:%Y-%m-%d} {venture} - {what}" if venture else f"{day:%Y-%m-%d} {what}"

    def fit(suffix: str) -> str:
        return stem[:NAME_STEM_MAX - len(suffix)].rstrip(" -.") + suffix + ext  # final review M8: no "v1..pptx"

    name = fit("")
    for n in range(2, CLASH_MAX + 1):
        if name not in taken:
            return name
        name = fit(f" ({n})")
    if name not in taken:
        return name
    raise GoogleError("bad_request", NAME_CLASH)


# --- the resumable upload ------------------------------------------------------------------------------------------

def _session_url(location: str | None) -> str:
    """The resumable session URL Google answered, only when it is www.googleapis.com's upload path with an
    upload_id; anything else is GoogleError("unavailable") and nothing is sent to it."""
    if not isinstance(location, str) or len(location) > 2048:
        raise GoogleError("unavailable", BAD_ANSWER)
    try:
        parts = urlsplit(location)
        port = parts.port
    except ValueError:
        raise GoogleError("unavailable", BAD_ANSWER) from None
    query = parse_qs(parts.query, keep_blank_values=True)
    ids = query.get("upload_id", [])
    if parts.scheme != "https" or parts.hostname != "www.googleapis.com" or parts.netloc != "www.googleapis.com" \
            or port not in (None, 443) or parts.path != UPLOAD or parts.fragment \
            or len(ids) != 1 or not _UPLOAD_ID.fullmatch(ids[0]):
        raise GoogleError("unavailable", BAD_ANSWER)
    return location


def _received(resp: httpx.Response, start: int, end: int) -> int:
    """How many bytes Google holds, from a 308's Range header ("bytes=0-N"; none: nothing), which must lie in
    [start, end]."""
    raw = resp.headers.get("range")
    if raw is None:
        held = 0
    else:
        m = re.fullmatch(r"bytes=0-(\d{1,15})", raw.strip())
        if m is None:
            raise GoogleError("unavailable", BAD_ANSWER)
        held = int(m.group(1)) + 1
    if not start <= held <= end:
        raise GoogleError("unavailable", BAD_ANSWER)
    return held


def _done(resp: httpx.Response, size: int) -> dict:
    body = _json(resp)
    file_id, link, got = body.get("id"), body.get("webViewLink"), body.get("size")
    _check_id(file_id)
    if not isinstance(link, str) or not link.startswith("https://drive.google.com/") or len(link) > 2048:
        raise GoogleError("unavailable", BAD_ANSWER)
    try:
        got = int(got)
    except (TypeError, ValueError):
        raise GoogleError("unavailable", BAD_ANSWER) from None
    if got != size:
        raise GoogleError("unavailable", SIZE_CHANGED)
    return {"id": file_id, "webViewLink": link, "size": got}


def _check_properties(props: dict) -> dict:
    if not isinstance(props, dict) or len(props) > 10:
        raise ValueError("appProperties must be a small dict")
    for k, v in props.items():
        if not isinstance(k, str) or not isinstance(v, str) or not _PROPERTY.fullmatch(k) \
                or len((k + v).encode()) > PROPERTY_MAX:
            raise ValueError("bad appProperties entry")
    return dict(props)


async def upload(conn, user_id: UUID, *, folder_id: str, name: str, mime: str, size: int,
                 chunks: AsyncIterator[bytes], app_properties: dict, deadline: float | None = None) -> dict:
    """Upload `size` bytes from `chunks` as `name` into the Pond folder `folder_id`; answers {id, webViewLink, size}.

    A resumable session: CHUNK-sized PUTs with `Content-Range`; a 308 continues from its Range; a
    5xx, a timeout or a dropped connection asks the session where it stands (`bytes */size`) and goes on from there,
    up to TRIES per chunk; the whole upload within SAVE_LIMIT_S. The last chunk is sent only once `chunks` is
    exhausted, so an error the iterator raises at its end (the file changed) leaves Drive without the
    file. A 404/410 on the session is GoogleError("gone", GONE); a rate-limited answer (429, 403 rate limit) is tried
    again like a 5xx; a 404 on the session start (the Pond folder is gone) forgets the folder, finds or makes it again
    and starts once more; any other refusal carries Drive's own words (drive_error); a stream of another length than
    `size` is GoogleError("bad_request", SIZE_CHANGED), its last chunk unsent. `deadline` (time.monotonic; a save's,
    Task 9) ends it sooner than SAVE_LIMIT_S from now."""
    _check_id(folder_id)
    if mime not in MIME.values():
        raise ValueError("unknown Drive mime type")
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        raise ValueError("size must be a positive int")
    if not isinstance(name, str) or not name or len(name) > 255:
        raise ValueError("bad Drive file name")
    own = time.monotonic() + SAVE_LIMIT_S
    deadline = own if deadline is None else min(deadline, own)

    def left(cap: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GoogleError("unavailable", TOO_LONG)
        return min(cap, remaining)

    async def start(parent: str) -> httpx.Response:
        meta = {"name": name, "mimeType": mime, "parents": [parent],
                "appProperties": _check_properties(app_properties)}
        # _call cuts each try's timeout to what is left of the deadline, also after a rate-limit wait (Task 9)
        left(calendar_google.TIMEOUT_S)
        return await _call(conn, user_id, "POST", UPLOAD, params={"uploadType": "resumable", "fields": FIELDS},
                           json=meta, timeout=calendar_google.TIMEOUT_S, deadline=deadline,
                           headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})

    resp = await start(folder_id)
    if resp.status_code == 404:  # the Pond folder is gone: forget it, find or make it again, start once more
        async with conn.transaction():
            gone = await (await conn.execute(
                "delete from drive_folders where user_id = %s and folder_id = %s returning kind",
                (user_id, folder_id))).fetchone()
        if gone is None:
            raise GoogleError("not_found", NO_FOLDER, status=404)
        resp = await start(await ensure_folder(conn, user_id, gone["kind"], deadline=deadline))
    if resp.status_code != 200:
        raise drive_error(resp, missing=NO_FOLDER)
    session = _session_url(resp.headers.get("location"))

    it = chunks.__aiter__()
    pending = bytearray()  # the bytes from `offset` on that were read and Google does not hold yet
    offset, exhausted, tries, ask, busy = 0, False, 0, False, False

    async def failed_try(rate_limited: bool = False) -> None:
        nonlocal tries, busy
        tries, busy = tries + 1, rate_limited
        wait = RETRY_WAIT_S * tries
        if tries >= TRIES or time.monotonic() + wait >= deadline:
            raise GoogleError("unavailable", BUSY if busy else DOWN)
        await asyncio.sleep(wait)

    def session_error(resp: httpx.Response) -> GoogleError:
        if resp.status_code in (404, 410):
            return GoogleError("gone", GONE, status=resp.status_code)
        return drive_error(resp)

    def retriable(resp: httpx.Response) -> bool:
        return resp.status_code >= 500 or _rate_limited(resp)

    while True:
        if ask:  # where does the session stand?
            try:
                resp = await calendar_google._send("PUT", session, content=b"",
                                                   headers={"Content-Range": f"bytes */{size}"},
                                                   timeout=left(calendar_google.TIMEOUT_S))
            except GoogleError as exc:
                if exc.code != "unavailable" or exc.words == TOO_LONG:
                    raise
                await failed_try()
                continue
            if resp.status_code in (200, 201):
                if not exhausted:
                    raise GoogleError("unavailable", BAD_ANSWER)
                return _done(resp, size)
            if resp.status_code == 308:
                held = _received(resp, offset, offset + len(pending))
                del pending[:held - offset]
                offset, ask = held, False
                continue
            if retriable(resp):
                await failed_try(_rate_limited(resp))
                continue
            raise session_error(resp)

        while not exhausted and len(pending) <= CHUNK:  # read past a full chunk, so the last one is always held
            try:
                piece = await it.__anext__()
            except StopAsyncIteration:
                exhausted = True
                break
            pending += piece
            if offset + len(pending) > size:
                raise GoogleError("bad_request", SIZE_CHANGED)
        if exhausted and offset + len(pending) != size:
            raise GoogleError("bad_request", SIZE_CHANGED)
        n = CHUNK if len(pending) > CHUNK else len(pending)
        if n == 0:  # Google holds every byte but has not said the upload is complete: ask
            ask = True
            await failed_try()
            continue
        try:
            resp = await calendar_google._send("PUT", session, content=bytes(pending[:n]),
                                               headers={"Content-Range": f"bytes {offset}-{offset + n - 1}/{size}"},
                                               timeout=left(CHUNK_TIMEOUT_S))
        except GoogleError as exc:
            if exc.code != "unavailable" or exc.words == TOO_LONG:
                raise
            ask = True
            await failed_try()
            continue
        if resp.status_code in (200, 201):
            if not exhausted or n != len(pending):
                raise GoogleError("unavailable", BAD_ANSWER)
            return _done(resp, size)
        if resp.status_code == 308:
            held = _received(resp, offset, offset + n)
            del pending[:held - offset]
            if held > offset:
                tries, offset = 0, held
            else:  # Google kept nothing of this chunk
                await failed_try()
            continue
        if retriable(resp):
            ask = True
            await failed_try(_rate_limited(resp))
            continue
        raise session_error(resp)

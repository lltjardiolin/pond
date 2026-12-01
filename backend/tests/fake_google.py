"""Release 3.8: Google's OAuth and Calendar APIs as an httpx.MockTransport. No test reaches the real Google.

`FakeGoogle().client()` is the client installed as `calendar_google.HTTP` (the `google` fixture in conftest.py). Every
request is recorded (`requests`, with the body read). Events are plain dicts a test adds with `add_event(cal, {...})`;
the fake keeps an etag and a change version on each, so the list call can answer `syncToken` requests incrementally.

Flags a test may set:
- `invalid_grant`: a refresh answers 400 {"error": "invalid_grant"};
- `refresh_error`: a refresh answers that OAuth error ("invalid_client" 401, any other 400), e.g. after the app's
  secret was replaced; `refresh_status` overrides the status (503: Google down at the token endpoint);
- `gone`: an events list with a syncToken answers 410;
- `revoke_fails`: /revoke answers 500;
- `expire_access()`: every access token issued so far answers 401 (the client's one retry gets a fresh one);
- `calendar_list_fails`: calendarList answers 503;
- `rotate_refresh`: a refresh answers a new refresh token too (and the old one stops working);
- `page_size`: events per list page (nextPageToken beyond it);
- `calendar_errors`: {calendar id: HTTP status} an events list of that calendar answers (e.g. 404 once unshared);
- `calendar_list_page_size`: calendarList entries per page (nextPageToken beyond it).

A full list (no syncToken) leaves out cancelled events and applies timeMin / timeMax (an all-day date is read as
midnight local).

Release 3.10 Task 8: Drive. `drive_files` is an in-memory store ({id: {name, parents, appProperties, trashed,
mimeType, data}}) answering the subset drive_google uses: files.get, files.list (its `q` parsed only for the two fixed
shapes FOLDER_Q and FILES_Q; any other `q` is a 400, so a stray query fails the test; `page_size_drive` per page),
files.create (a folder) and resumable uploads. Every Drive request must name `fields` (else 400). A chunk PUT carries
no token: the session URL is the credential. `drive_faults` is consumed one entry per chunk PUT (status queries
`bytes */N` take none): "ok" (no fault), "5xx" (503, nothing kept), "drop" (the 256 KiB-aligned half of the chunk
kept, then the connection drops), "expire" (the session is gone: 404); "bad_location" is taken by the next session
start, which then answers a Location on another host. `session_location` overrides the Location outright.
`approve(auth_url, drive=True)` grants the scopes a consent URL asked (Drive left out with drive=False), as the
person ticking Google's boxes; `trash(id)` trashes a folder and everything in it, as Drive does.

Fix round 1: Google's error answers carry `error.errors[0].reason`. `start_faults` is consumed one entry per session
start: "404" (no such folder), "401", "429", "rate" (403 userRateLimitExceeded), "quota" (403
storageQuotaExceeded), "403" (403 forbidden), "500". Chunk PUTs also take "429", "rate", "quota" and "403" from
`drive_faults`. `bad_link` answers a finished upload with a webViewLink that is not on drive.google.com.
"""
import re
import json
import secrets as pysecrets
from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote

import httpx

from uacc import calendar_google

TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"
DRIVE = "https://www.googleapis.com/auth/drive.file"
FOLDER_Q = ("appProperties has {{ key='pond' and value='folder' }} and appProperties has {{ key='kind' and "
            "value='{kind}' }} and trashed = false")
FILES_Q = "'{folder}' in parents and appProperties has {{ key='pond' and value='file' }} and trashed = false"
_FOLDER_RE = re.compile(re.escape(FOLDER_Q).replace(re.escape("{kind}"), "(root|decks|documents|videos)")
                        .replace(r"\{\{", r"\{").replace(r"\}\}", r"\}"))
_FILES_RE = re.compile(re.escape(FILES_Q).replace(re.escape("{folder}"), "([A-Za-z0-9_-]+)")
                       .replace(r"\{\{", r"\{").replace(r"\}\}", r"\}"))
GRANULE = 256 * 1024


class FakeGoogle:
    def __init__(self, *, email: str = "owner@example.com", refresh_token: str | None = None):
        self.email = email
        self.refresh_token = refresh_token or "fake-refresh-" + pysecrets.token_hex(8)
        self.requests: list[httpx.Request] = []
        self.access_tokens: set[str] = set()
        self.issued: list[str] = []
        self.codes: list[str] = []  # authorization codes exchanged
        self.revoked: list[str] = []
        self.calendars: list[dict] = [{"id": email, "primary": True, "summary": email, "accessRole": "owner"}]
        self.events: dict[str, dict[str, dict]] = {}
        self.version = 0
        self.page_size = 250
        self.calendar_errors: dict[str, int] = {}
        self.calendar_list_page_size = 250
        self.invalid_grant = False
        self.refresh_error: str | None = None
        self.refresh_status: int | None = None
        self.gone = False
        self.revoke_fails = False
        self.calendar_list_fails = False
        self.rotate_refresh = False
        self.granted_scope = " ".join(calendar_google.SCOPES)
        # Release 3.10 Task 8: Drive
        self.drive_files: dict[str, dict] = {}
        self.drive_faults: list[str] = []
        self.session_location: str | None = None
        self.page_size_drive = 1000
        self.sessions: dict[str, dict] = {}
        self.upload_ids: list[str] = []
        self.start_faults: list[str] = []
        self.bad_link = False
        # Task 9: upload sessions started and not finished, and the most ever open at once
        self.open_sessions = 0
        self.max_open_sessions = 0

    # --- test helpers ------------------------------------------------------------------------------------------
    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler), follow_redirects=False)

    def add_event(self, cal: str, event: dict) -> dict:
        self.version += 1
        ev = {"status": "confirmed", **event}
        ev.setdefault("id", "ev" + pysecrets.token_hex(6))
        ev["etag"] = f'"{self.version}"'
        ev["_v"] = self.version
        ev.setdefault("updated", datetime.now(UTC).isoformat().replace("+00:00", "Z"))
        self.events.setdefault(cal, {})[ev["id"]] = ev
        return ev

    def expire_access(self) -> None:
        self.access_tokens.clear()

    def approve(self, auth_url: str, *, drive: bool = True) -> None:
        """The person consents on Google's page: the scopes the URL asked are granted (Drive only if `drive`)."""
        asked = parse_qs(httpx.URL(auth_url).query.decode())["scope"][0].split()
        self.granted_scope = " ".join(s for s in asked if drive or s != DRIVE)

    def trash(self, file_id: str) -> None:
        self.drive_files[file_id]["trashed"] = True
        for fid, f in self.drive_files.items():
            if file_id in f["parents"] and not f["trashed"]:
                self.trash(fid)

    def add_drive_file(self, name: str, parent: str, *, app_properties: dict | None = None, trashed: bool = False,
                       data: bytes = b"x", mime: str = "application/pdf") -> str:
        fid = "f" + pysecrets.token_hex(8)
        self.drive_files[fid] = {"name": name, "parents": [parent], "trashed": trashed, "mimeType": mime,
                                 "appProperties": {"pond": "file"} if app_properties is None else app_properties,
                                 "data": bytearray(data)}
        return fid

    def paths(self, method: str | None = None) -> list[str]:
        return [r.url.path for r in self.requests if method is None or r.method == method]

    # --- the transport -----------------------------------------------------------------------------------------
    def _new_access(self) -> str:
        token = "fake-access-" + pysecrets.token_hex(8)
        self.access_tokens.add(token)
        self.issued.append(token)
        return token

    def handler(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == TOKEN_URL and request.method == "POST":
            return self._token(request)
        if url == REVOKE_URL and request.method == "POST":
            form = parse_qs(request.content.decode())
            if self.revoke_fails:
                return httpx.Response(500, json={"error": "backend"})
            self.revoked.extend(form.get("token", []))
            return httpx.Response(200, json={})
        if request.url.host != "www.googleapis.com":
            return httpx.Response(404, json={"error": "unknown host"})
        if request.url.path == "/upload/drive/v3/files" and "upload_id" in request.url.params:
            return self._session(request)  # the session URL is the credential: no token
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in self.access_tokens:
            return httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}})
        if request.url.path.startswith(("/drive/", "/upload/drive/")):
            return self._drive(request)
        path = request.url.path.removeprefix("/calendar/v3")
        if path == "/users/me/calendarList" and request.method == "GET":
            if self.calendar_list_fails:
                return httpx.Response(503, json={"error": {"code": 503, "message": "Backend Error"}})
            start = int(request.url.params.get("pageToken", "0") or 0)
            size = self.calendar_list_page_size
            body = {"items": self.calendars[start:start + size]}
            if start + size < len(self.calendars):
                body["nextPageToken"] = str(start + size)
            return httpx.Response(200, json=body)
        parts = path.split("/")
        if len(parts) >= 4 and parts[1] == "calendars" and parts[3] == "events":
            cal = unquote(parts[2])
            if cal in self.calendar_errors:
                status = self.calendar_errors[cal]
                return httpx.Response(status, json={"error": {"code": status, "message": "Calendar error"}})
            if len(parts) == 4:
                if request.method == "GET":
                    return self._list(request, cal)
                if request.method == "POST":
                    return self._insert(request, cal)
            elif len(parts) == 5:
                return self._one(request, cal, unquote(parts[4]))
        return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        grant = form.get("grant_type")
        if grant == "authorization_code":
            if not form.get("code") or not form.get("code_verifier"):
                return httpx.Response(400, json={"error": "invalid_request"})
            self.codes.append(form["code"])
            return httpx.Response(200, json={"access_token": self._new_access(), "expires_in": 3599,
                                             "refresh_token": self.refresh_token, "scope": self.granted_scope,
                                             "token_type": "Bearer"})
        if grant == "refresh_token":
            if self.refresh_error or self.refresh_status:
                status = self.refresh_status or (401 if self.refresh_error == "invalid_client" else 400)
                return httpx.Response(status, json={"error": self.refresh_error or "backend_error"})
            if self.invalid_grant or form.get("refresh_token") != self.refresh_token:
                return httpx.Response(400, json={"error": "invalid_grant",
                                                 "error_description": "Token has been expired or revoked."})
            body = {"access_token": self._new_access(), "expires_in": 3599, "scope": self.granted_scope,
                    "token_type": "Bearer"}
            if self.rotate_refresh:
                self.refresh_token = body["refresh_token"] = "fake-refresh-" + pysecrets.token_hex(8)
            return httpx.Response(200, json=body)
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    @staticmethod
    def _public(ev: dict) -> dict:
        return {k: v for k, v in ev.items() if not k.startswith("_")}

    def _list(self, request: httpx.Request, cal: str) -> httpx.Response:
        q = request.url.params
        events = sorted(self.events.get(cal, {}).values(), key=lambda e: e["_v"])
        if sync := q.get("syncToken"):
            if self.gone:
                return httpx.Response(410, json={"error": {"code": 410, "message": "Sync token is no longer valid"}})
            since = int(sync.removeprefix("sync-"))
            events = [e for e in events if e["_v"] > since]
        else:
            events = [e for e in events if e.get("status") != "cancelled" and self._in_window(e, q)]
        start = int(q.get("pageToken", "0") or 0)
        page = events[start:start + self.page_size]
        body = {"items": [self._public(e) for e in page]}
        if start + self.page_size < len(events):
            body["nextPageToken"] = str(start + self.page_size)
        else:
            body["nextSyncToken"] = f"sync-{self.version}"
        return httpx.Response(200, json=body)

    @staticmethod
    def _when(part) -> datetime | None:
        if not isinstance(part, dict):
            return None
        raw = part.get("dateTime") or (part.get("date") and part["date"] + "T00:00:00+08:00")
        return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None

    def _in_window(self, ev: dict, q) -> bool:
        """timeMin / timeMax as Google applies them: the event ends after timeMin and starts before timeMax."""
        start, end = self._when(ev.get("start")), self._when(ev.get("end"))
        if (lo := q.get("timeMin")) and end and end <= datetime.fromisoformat(lo.replace("Z", "+00:00")):
            return False
        if (hi := q.get("timeMax")) and start and start >= datetime.fromisoformat(hi.replace("Z", "+00:00")):
            return False
        return True

    def _insert(self, request: httpx.Request, cal: str) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if body.get("id") and body["id"] in self.events.get(cal, {}):
            return httpx.Response(409, json={"error": {"code": 409, "message": "The requested identifier already exists."}})
        ev = self.add_event(cal, {**body, "organizer": {"email": self.email, "self": True}})
        return httpx.Response(200, json=self._public(ev))

    def _one(self, request: httpx.Request, cal: str, event_id: str) -> httpx.Response:
        ev = self.events.get(cal, {}).get(event_id)
        if ev is None:
            return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})
        if request.method == "GET":
            return httpx.Response(200, json=self._public(ev))
        if request.method == "PATCH":
            match = request.headers.get("if-match")
            if match and match != ev["etag"]:
                return httpx.Response(412, json={"error": {"code": 412, "message": "Precondition Failed"}})
            self.version += 1
            ev.update(json.loads(request.content or b"{}"))
            ev["etag"], ev["_v"] = f'"{self.version}"', self.version
            return httpx.Response(200, json=self._public(ev))
        return httpx.Response(405, json={"error": {"code": 405}})

    # --- Release 3.10 Task 8: Drive --------------------------------------------------------------------------------
    @staticmethod
    def _drive_error(status: int, message: str, reason: str | None = None) -> httpx.Response:
        err = {"code": status, "message": message}
        if reason:
            err["errors"] = [{"domain": "usageLimits", "reason": reason, "message": message}]
        return httpx.Response(status, json={"error": err})

    _FAULTS = {"404": (404, "File not found", "notFound"), "401": (401, "Invalid Credentials", "authError"),
               "429": (429, "Too Many Requests", "rateLimitExceeded"),
               "rate": (403, "User rate limit exceeded", "userRateLimitExceeded"),
               "quota": (403, "The user's Drive storage quota has been exceeded", "storageQuotaExceeded"),
               "403": (403, "Insufficient permissions for this file", "insufficientFilePermissions"),
               "500": (500, "Backend Error", "backendError"),
               # Task 9: request quotas are Drive being busy, not a full Drive
               "quotaExceeded": (403, "Quota exceeded for quota metric", "quotaExceeded"),
               "dailyLimit": (403, "Daily Limit Exceeded", "dailyLimitExceeded"),
               "sharingRate": (403, "Sharing rate limit exceeded", "sharingRateLimitExceeded")}

    @staticmethod
    def _pick(f: dict, fid: str, fields: str) -> dict:
        full = {"id": fid, "name": f["name"], "trashed": f["trashed"], "mimeType": f["mimeType"],
                "parents": list(f["parents"]), "size": str(len(f["data"])),
                "webViewLink": f"https://drive.google.com/file/d/{fid}/view"}
        return {k: full[k] for k in fields.split(",") if k in full}

    def _drive(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        fields = q.get("fields")
        if not fields:
            return self._drive_error(400, "fields is required by this fake")
        path = request.url.path
        if path == "/upload/drive/v3/files" and request.method == "POST":
            return self._start_session(request)
        if path == "/drive/v3/files" and request.method == "GET":
            return self._drive_list(q)
        if path == "/drive/v3/files" and request.method == "POST":
            meta = json.loads(request.content or b"{}")
            for parent in meta.get("parents", []):
                if parent not in self.drive_files:
                    return self._drive_error(404, "File not found")
            fid = "d" + pysecrets.token_hex(8)
            self.drive_files[fid] = {"name": meta.get("name", ""), "parents": list(meta.get("parents", [])),
                                     "appProperties": dict(meta.get("appProperties", {})), "trashed": False,
                                     "mimeType": meta.get("mimeType", "application/octet-stream"),
                                     "data": bytearray()}
            return httpx.Response(200, json=self._pick(self.drive_files[fid], fid, fields))
        m = re.fullmatch(r"/drive/v3/files/([A-Za-z0-9_-]+)", path)
        if m and request.method == "GET":
            f = self.drive_files.get(m.group(1))
            if f is None:
                return self._drive_error(404, "File not found")
            return httpx.Response(200, json=self._pick(f, m.group(1), fields))
        return self._drive_error(404, "Not Found")

    def _drive_list(self, q) -> httpx.Response:
        query = q.get("q", "")
        if m := _FOLDER_RE.fullmatch(query):
            match = [fid for fid, f in self.drive_files.items() if not f["trashed"]
                     and f["appProperties"].get("pond") == "folder" and f["appProperties"].get("kind") == m.group(1)]
            fields_inner = "id"
        elif m := _FILES_RE.fullmatch(query):
            match = [fid for fid, f in self.drive_files.items() if not f["trashed"] and m.group(1) in f["parents"]
                     and f["appProperties"].get("pond") == "file"]
            fields_inner = "name"
        else:
            return self._drive_error(400, "Invalid Value: a q this fake does not know")
        size = min(int(q.get("pageSize", "100")), self.page_size_drive)
        start = int(q.get("pageToken", "0") or 0)
        page = match[start:start + size]
        body = {"files": [self._pick(self.drive_files[fid], fid, fields_inner) for fid in page]}
        if start + size < len(match):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def _start_session(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        if self.start_faults:
            return self._drive_error(*self._FAULTS[self.start_faults.pop(0)])
        if q.get("uploadType") != "resumable":
            return self._drive_error(400, "uploadType")
        try:
            size = int(request.headers["x-upload-content-length"])
        except (KeyError, ValueError):
            return self._drive_error(400, "X-Upload-Content-Length")
        meta = json.loads(request.content or b"{}")
        for parent in meta.get("parents", []):
            if parent not in self.drive_files:
                return self._drive_error(404, "File not found")
        upload_id = "up" + pysecrets.token_hex(12)
        self.upload_ids.append(upload_id)
        self.sessions[upload_id] = {"meta": meta, "size": size, "data": bytearray(), "fields": q["fields"],
                                    "mime": request.headers.get("x-upload-content-type")}
        self.open_sessions += 1
        self.max_open_sessions = max(self.max_open_sessions, self.open_sessions)
        location = f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id={upload_id}"
        if self.drive_faults and self.drive_faults[0] == "bad_location":
            self.drive_faults.pop(0)
            location = location.replace("www.googleapis.com", "uploads.evil.example")
        if self.session_location is not None:
            location = self.session_location
        return httpx.Response(200, headers={"Location": location})

    def _status(self, sess: dict) -> httpx.Response:
        held = len(sess["data"])
        return httpx.Response(308, headers={"Range": f"bytes=0-{held - 1}"} if held else {})

    def _session(self, request: httpx.Request) -> httpx.Response:
        upload_id = request.url.params["upload_id"]
        sess = self.sessions.get(upload_id)
        if sess is None or request.method != "PUT":
            return self._drive_error(404, "No such upload")
        if "file_id" in sess and request.headers.get("content-range", "").startswith("bytes */"):
            f = self.drive_files[sess["file_id"]]
            return httpx.Response(200, json=self._pick(f, sess["file_id"], sess["fields"]))
        rng = request.headers.get("content-range", "")
        if rng == f"bytes */{sess['size']}":
            return self._status(sess)
        m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", rng)
        if m is None or int(m.group(3)) != sess["size"]:
            return self._drive_error(400, "Content-Range")
        a, b = int(m.group(1)), int(m.group(2))
        body = request.content
        if a > len(sess["data"]) or b - a + 1 != len(body):
            return self._drive_error(400, "Content-Range does not follow")
        final = b + 1 == sess["size"]
        if not final and len(body) % GRANULE:
            return self._drive_error(400, "A chunk but the last must be a multiple of 256 KiB")
        fault = self.drive_faults.pop(0) if self.drive_faults else "ok"
        if fault == "5xx":
            return self._drive_error(503, "Backend Error")
        if fault in ("429", "rate", "quota", "403", "quotaExceeded", "dailyLimit", "sharingRate"):
            return self._drive_error(*self._FAULTS[fault])
        if fault == "expire":
            del self.sessions[upload_id]
            return self._drive_error(404, "No such upload")
        if fault == "drop":
            keep = (len(body) // 2) // GRANULE * GRANULE
            del sess["data"][a:]
            sess["data"] += body[:keep]
            raise httpx.ReadError("connection dropped")
        del sess["data"][a:]
        sess["data"] += body
        if not final:
            return self._status(sess)
        meta = sess["meta"]
        fid = "f" + pysecrets.token_hex(8)
        self.drive_files[fid] = {"name": meta.get("name", ""), "parents": list(meta.get("parents", [])),
                                 "appProperties": dict(meta.get("appProperties", {})), "trashed": False,
                                 "mimeType": meta.get("mimeType") or sess["mime"], "data": bytearray(sess["data"])}
        sess["file_id"] = fid
        self.open_sessions -= 1
        out = self._pick(self.drive_files[fid], fid, sess["fields"])
        if self.bad_link:
            out["webViewLink"] = f"https://evil.example/file/d/{fid}/view"
        return httpx.Response(200, json=out)

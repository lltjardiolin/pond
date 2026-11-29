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
"""
import json
import secrets as pysecrets
from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote

import httpx

from uacc import calendar_google

TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"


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
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in self.access_tokens:
            return httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}})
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

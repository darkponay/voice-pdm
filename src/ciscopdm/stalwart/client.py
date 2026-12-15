"""JMAP client for one Stalwart server, as Cisco PDM's own account.

- Login: HTTP Basic with the account's address and an app password ("app_...").
  Stalwart checks an app password itself, never against AD. A secret that is not
  one is refused here, before anything is sent: Stalwart would check it against
  AD (a bind, counting toward the AD account's lockout).
- One request at a time: Stalwart allows 4 concurrent HTTP requests per account,
  JMAP and CardDAV together, and Cisco PDM needs no more.
- Refused logins. Stalwart bans an address after 100 failed logins in a day,
  counted per address AND per login name (failures by anyone against Cisco PDM's
  name count), by default for ever. A refusal is an HTTP 401 (wrong, expired or
  deleted app password), a 403 (the app password is not allowed from this
  address, Cisco PDM's address is banned, or the account may not log in), or a
  429 "Too Many Authentication Attempts". After one, nothing is sent with that
  login for AUTH_RETRY_SECONDS, whatever the secret, then ONE request tries again
  (see AuthPause: the pause is shared by the service and every command through a
  file, so restarts and "cisco-pdm check" do not try more often: at most 24 tries
  a day). "cisco-pdm stalwart reset" ends it once the app password is fixed.
- Busy (429 "Too Many Requests", 503, or too many requests at once): nothing is
  sent before the time the server asks for (Retry-After), or BUSY_SECONDS.
- The session (GET /jmap/session) is read once, and again when a response's
  sessionState differs from it, or when asked.
- Requests go to the server Cisco PDM was configured with: the session's apiUrl
  only gives a path, which must be a plain absolute path, and every request URL
  is checked against the configured origin before the credentials go out.
- Answers larger than MAX_ANSWER_BYTES are refused (a shared book is written by
  any user of the server).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
import ssl
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from ciscopdm.contacts import clean_text
from ciscopdm.secrets import SecretError, SecretRefused

log = logging.getLogger(__name__)

CORE = "urn:ietf:params:jmap:core"
CONTACTS = "urn:ietf:params:jmap:contacts"
PRINCIPALS = "urn:ietf:params:jmap:principals"
PRINCIPALS_OWNER = "urn:ietf:params:jmap:principals:owner"
USING = [CORE, CONTACTS, PRINCIPALS]

AUTH_RETRY_SECONDS = 3600.0
BUSY_SECONDS = 60.0
MAX_BUSY_SECONDS = 3600.0
MAX_CALLS = 16  # Stalwart's maxCallsInRequest (default); the session may say less
MAX_OBJECTS = 500  # Stalwart's maxObjectsInGet (default); more explicit ids => requestTooLarge
MAX_ANSWER_BYTES = 20 * 1024 * 1024
SESSION_PATH = "/jmap/session"
DEFAULT_API_PATH = "/jmap/"
AUTH_BANNED_TITLE = "Too Many Authentication Attempts"
# "app_" + 22 bytes in Stalwart's base32 (encodify base32::STALWART, no padding): exactly 36
# symbols of "abcdefghijklmnopqrstuvwxyz792013". Anything else is not parsed as an app password.
_APP_PASSWORD = re.compile(r"app_[a-z792013]{36}")
MAX_API_PATH = 1024
_PLAIN_PATH = re.compile(r"/(?!/)[A-Za-z0-9._~!$&'()*+,;=:%/-]*")


class StalwartError(Exception):
    """The server could not be read now (network, busy, unexpected answer). Data read
    before stays as it is."""


class StalwartAuthError(StalwartError, SecretRefused):
    """The server refused Cisco PDM's login. `retry_in`: seconds before the next try."""

    def __init__(self, message: str, retry_in: float) -> None:
        super().__init__(message)
        self.retry_in = retry_in


class NotSent(StalwartError):
    """The request never reached the server (no connection): it cannot have been refused."""


class MethodError(StalwartError):
    """A JMAP method answered with an error ("accountNotFound", "requestTooLarge"...)."""

    def __init__(self, method: str, error_type: str, description: str = "") -> None:
        super().__init__(f"{method}: {error_type}" + (f" ({description})" if description else ""))
        self.method = method
        self.type = error_type
        self.description = description


# Errors meaning "this account shares no address book with Cisco PDM (any more)":
# the owner removed the last share (accountNotFound), or still shares something else,
# a calendar or a mailbox, but no book (accountNotSupportedByMethod).
NOT_SHARED = ("accountNotFound", "accountNotSupportedByMethod")


def check_app_password(secret: str, name: str) -> str:
    """The secret must be a Stalwart app password: anything else (the AD password by
    mistake, a stray space) would be checked against AD by Stalwart."""
    if not _APP_PASSWORD.fullmatch(secret):
        raise SecretError(f"secret {name!r} is not a Stalwart app password (app_ followed by 36 lower-case letters "
                          "and digits, nothing else): create one in Stalwart, Account > Credentials > App Passwords")
    return secret


@dataclass(frozen=True)
class Account:
    id: str
    name: str  # the owner's account name: its primary address
    is_personal: bool
    is_read_only: bool  # for the whole account: false as soon as ANY share to Cisco PDM allows writing
    capabilities: frozenset[str]
    principal_id: str | None = None  # from urn:ietf:params:jmap:principals:owner


@dataclass(frozen=True)
class Session:
    username: str
    api_path: str
    state: str
    accounts: Mapping[str, Account]
    max_calls: int = MAX_CALLS
    max_objects: int = MAX_OBJECTS
    capabilities: frozenset[str] = field(default_factory=frozenset)

    @property
    def own(self) -> Account | None:
        """Cisco PDM's own account."""
        return next((a for a in self.accounts.values() if a.is_personal), None)

    def shared(self) -> list[Account]:
        """The other accounts: owners that share something with Cisco PDM, and groups
        it is a member of."""
        return [a for a in self.accounts.values() if not a.is_personal]


Call = tuple[str, dict[str, Any], str]


class AuthPause:
    """The refused logins to one server as one login, shared by every Cisco PDM process
    (the service, "cisco-pdm check"...) through a small JSON file, and kept in memory.

    The rule: after a refusal, nothing is sent with that login for AUTH_RETRY_SECONDS,
    whatever the secret. Then ONE process claims the try: it stores the claim before
    sending, under the lock, so the others wait another hour. An answer from the server
    that is not a refusal ends the pause. "cisco-pdm stalwart reset" ends it at once
    (after the app password was fixed).

    The file: {login: {"at", "state": "refused", "trying" or "ok", "reason"}, "*": {...}}.
    The newest entry for a login counts: "ok" (an answer came) ends its pause. "*"
    pauses every login for an hour after the file could not be read (it is replaced,
    and a copy kept as <file>.bad when possible); each login ends it for itself only,
    with its own newer entry. An answer ends a pause only for the claimed try: a request
    sent without a claim saw no pause, so a refusal another process stored meanwhile
    (another secret) still holds.
    It fails closed: the first request of a client rewrites the file (a real write, so
    a full disk or a wrong owner shows), and nothing is sent when that fails; every
    change is read, merged and written under the lock in one step; a refusal that
    cannot be written still holds in this process. A time in the future (the clock
    went back) is stored back as now."""

    def __init__(self, path: Path | None, key: str, retry_seconds: float, clock: Callable[[], float]) -> None:
        self.path = path
        self.key = key
        self.retry_seconds = retry_seconds
        self._clock = clock
        self._memory: dict[str, Any] | None = None  # what this process knows (the file wins when it can be written)
        self._unsaved = path is None  # True: the memory holds something the file does not
        self._checked = False

    # ----- what the client asks -------------------------------------------

    def waiting(self) -> tuple[float, str] | None:
        """(seconds left, reason) while nothing may be sent; None otherwise."""
        entry = self._current()
        if entry is None:
            return None
        left = float(entry["at"]) + self.retry_seconds - self._clock()
        return (left, str(entry.get("reason") or "login refused")) if left > 0 else None

    def reason(self) -> str | None:
        """Why the server last refused this login, while it is not cleared."""
        entry = self._current()
        return str(entry.get("reason") or "login refused") if entry else None

    def begin(self) -> float | None:
        """Before a request. Raises PauseWaiting while the login waits, StalwartError when
        the pause cannot be shared (then nothing may be sent). Returns the claim (its
        time) when this request is the one try after a pause, else None."""
        self._check()
        waiting = self.waiting()
        if waiting:
            raise PauseWaiting(*waiting)
        if self._current() is None:
            return None
        now = self._clock()
        claimed = []

        def claim(data: dict[str, Any]) -> None:
            entry = self._newest(data)
            if entry is None or entry.get("state") == "ok":
                return  # ended meanwhile (an answer, a reset): no pause, no claim
            if float(entry["at"]) + self.retry_seconds > now:
                raise PauseWaiting(float(entry["at"]) + self.retry_seconds - now,
                                   str(entry.get("reason") or "login refused"))
            reason = str(entry.get("reason") or "login refused")
            data[self.key] = {"at": now, "state": "trying", "reason": reason}  # newer than "*": this login only
            claimed.append(now)

        self._change(claim, fail_closed=True)
        return claimed[0] if claimed else None

    def release(self, claim: float) -> None:
        """The claimed try was not sent (no connection) or got an answer that is not about
        the login (busy): another try may be made at once. Only this claim is undone."""
        def undo(data: dict[str, Any]) -> None:
            entry = data.get(self.key)
            if isinstance(entry, dict) and entry.get("state") == "trying" and entry.get("at") == claim:
                data[self.key] = {**entry, "state": "refused", "at": claim - self.retry_seconds}

        self._change(undo, fail_closed=False)

    def refused(self, reason: str) -> None:
        now = self._clock()

        def record(data: dict[str, Any]) -> None:
            data[self.key] = {"at": now, "state": "refused", "reason": reason}

        self._change(record, fail_closed=False)

    def cleared(self, claim: float | None) -> bool:
        """The server answered the request without refusing. Only the claimed try after a
        pause ends a pause, and only while the claim is still the newest entry: a request
        sent without a claim saw no pause, so any refusal found now was stored after it
        was sent (another process, another secret) and still holds. True when it ended."""
        if claim is None:
            return False
        now = self._clock()
        ended = []

        def clear(data: dict[str, Any]) -> None:
            entry = self._newest(data)
            if entry is not None and entry.get("state") == "trying" and entry.get("at") == claim:
                data[self.key] = {"at": now, "state": "ok"}
                ended.append(True)

        self._change(clear, fail_closed=False)
        return bool(ended)

    def reset(self) -> bool:
        """End the pause at once (an admin fixed the app password). True if there was one."""
        had = self._current() is not None
        now = self._clock()

        def clear(data: dict[str, Any]) -> None:
            data[self.key] = {"at": now, "state": "ok"}

        self._change(clear, fail_closed=True)
        return had

    # ----- storage --------------------------------------------------------

    def _newest(self, data: dict[str, Any] | None) -> dict[str, Any] | None:
        entries = []
        if data is not None:
            for key in (self.key, "*"):
                e = data.get(key)
                if isinstance(e, dict) and isinstance(e.get("at"), (int, float)) and not isinstance(e["at"], bool):
                    entries.append(e)
        if self._unsaved and self._memory is not None:
            entries.append(self._memory)
        return max(entries, key=lambda e: float(e["at"])) if entries else None

    def _current(self) -> dict[str, Any] | None:
        """The newest pause entry for this login; None when there is none or it says "ok"."""
        data = self._load() if self.path is not None else None
        entry = self._newest(data)
        if entry is not None and entry.get("state") == "ok":
            return None
        if entry is not None and float(entry["at"]) > self._clock():  # the clock went back
            now = self._clock()
            entry = {**entry, "at": now}

            def fix(d: dict[str, Any]) -> None:
                for key in (self.key, "*"):
                    if isinstance(d.get(key), dict) and float(d[key].get("at", 0)) > now:
                        d[key] = {**d[key], "at": now}

            self._change(fix, fail_closed=False)
        return entry

    def _load(self) -> dict[str, Any]:
        """The file's entries; an unreadable file is moved aside and every login waits."""
        data = self._read()
        if data is not None:
            return data
        marker = self._unreadable()

        try:
            with _locked(self.path):
                again = self._read()
                if again is not None:
                    return again  # a passing failure: the file is fine
                self._keep_bad()
                self._replace({"*": marker})  # replaces the unreadable file only once written
        except (OSError, StalwartError) as exc:
            log.error("cannot repair %s: %s", self.path, exc)
            self._memory, self._unsaved = marker, True
        return {"*": marker}

    def _unreadable(self) -> dict[str, Any]:
        """The pause of every login after the file could not be read: an hour from its
        last change."""
        try:
            at = min(self.path.stat().st_mtime, self._clock())
        except OSError:
            at = self._clock()
        return {"at": at, "state": "refused",
                "reason": f"the pause file {self.path} could not be read (a copy is kept as {self.path.name}.bad "
                          "when possible)"}

    def _read(self) -> dict[str, Any] | None:
        """The file's entries ({} when it does not exist); None when it cannot be read."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def _change(self, change: Callable[[dict[str, Any]], None], *, fail_closed: bool) -> None:
        """Read, change and write the file in one step under the lock (PauseWaiting from
        `change` goes through). Without a file, or when it cannot be written, the change
        is kept in memory."""
        if self.path is None:
            data = {self.key: self._memory} if self._memory is not None else {}
            change(data)
            self._memory = data.get(self.key)
            return
        try:
            with _locked(self.path):
                data = self._read()
                if data is None:  # unreadable: every login waits (see _load)
                    data = {"*": self._unreadable()}
                    self._keep_bad()
                    try:
                        change(data)
                    except PauseWaiting:
                        self._replace(data)  # the "*" pause is written before anyone is told to wait
                        raise
                else:
                    change(data)
                self._replace(data)
                self._memory, self._unsaved = data.get(self.key), False
        except (OSError, StalwartError) as exc:
            if fail_closed:
                raise StalwartError(f"cannot write {self.path} ({exc}): nothing is sent, so that several Cisco PDM "
                                    "processes cannot try a refused login together") from None
            data = {self.key: self._memory} if self._memory is not None else {}
            change(data)
            self._memory, self._unsaved = data.get(self.key), True
            log.error("cannot write %s (%s): the pause after a refused Stalwart login holds in this process only",
                      self.path, exc)

    def _keep_bad(self) -> None:
        """Keep a copy of an unreadable file beside it (best effort): it is never removed
        before its replacement is written, so a pause always exists."""
        with contextlib.suppress(OSError):
            shutil.copyfile(self.path, self.path.with_name(self.path.name + ".bad"))

    def _replace(self, data: dict[str, Any]) -> None:
        """Write the whole file through a temporary file renamed over it (atomic); readable
        by the group too, so a run by another user never leaves a file Cisco PDM cannot read."""
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".stalwart-pause.")
        try:
            with contextlib.suppress(OSError, AttributeError):
                os.fchmod(fd, 0o640)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(10):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:  # Windows: a reader has the file open for a moment
                    if attempt == 9:
                        raise
                    time.sleep(0.02)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def _check(self) -> None:
        """Once per client: rewrite the file (a real write). Nothing is sent if it fails."""
        if self._checked or self.path is None:
            return
        try:
            self._change(lambda data: None, fail_closed=True)
        except StalwartError as exc:
            raise StalwartError(f"{exc}. Run Cisco PDM as its own user, or fix the owner of {self.path} and "
                                f"{self.path.name}.lock") from None
        self._checked = True


class PauseWaiting(Exception):
    def __init__(self, left: float, reason: str) -> None:
        super().__init__(reason)
        self.left = left
        self.reason = reason


@contextlib.contextmanager
def _locked(path: Path):
    """An exclusive lock beside `path`. StalwartError when none can be taken (the claim
    after a pause would not be one try any more)."""
    lock = path.with_name(path.name + ".lock")
    try:
        import fcntl
    except ImportError:
        fcntl = None
    try:
        fh = open(lock, "a+b")
    except PermissionError:  # left by another user: flock also works on a read-only file
        fh = open(lock, "rb")
    with fh:
        if fcntl is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
            return
        try:
            import msvcrt
        except ImportError:
            raise StalwartError("no file lock on this system") from None
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def reset_pause(pause_file: Path, url: str, user: str) -> bool:
    """End the pause of one server and login (cisco-pdm stalwart reset). True if there was one."""
    parts = urlsplit(url.rstrip("/"))
    origin = httpx.URL(urlunsplit((parts.scheme, parts.netloc, "", "", "")))
    return AuthPause(pause_file, _pause_key(origin, user), AUTH_RETRY_SECONDS, time.time).reset()


def _pause_key(origin: httpx.URL, user: str) -> str:
    """The login name: Stalwart counts failures per login name (and per address),
    whatever host name or address was used to reach it."""
    return user.casefold()


class JmapClient:
    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        *,
        verify: ssl.SSLContext | bool = True,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_seconds: float = AUTH_RETRY_SECONDS,
        pause_file: Path | None = None,
        clock: Callable[[], float] = time.time,
        max_answer_bytes: int = MAX_ANSWER_BYTES,
    ) -> None:
        parts = urlsplit(base_url.rstrip("/"))
        if parts.scheme not in ("https", "http") or not parts.hostname or "@" in parts.netloc:
            raise ValueError(f"not an http(s) URL without user info: {base_url!r}")
        self.origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        self._origin_url = httpx.URL(self.origin)
        self.user = user
        self._http = httpx.AsyncClient(
            auth=httpx.BasicAuth(user, password), verify=verify, timeout=timeout, transport=transport,
            follow_redirects=False,
            # identity: a compressed answer could expand far beyond MAX_ANSWER_BYTES before it is counted
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        self._lock = asyncio.Lock()
        self._session: Session | None = None
        self._retry_seconds = retry_seconds
        self._clock = clock
        self._pause = AuthPause(pause_file, _pause_key(self._origin_url, user), retry_seconds, clock)
        self._answered = False  # a 200 came: the login works, a dropped keep-alive may be retried
        self._busy_until = 0.0
        self._max_answer = max_answer_bytes

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> JmapClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def refused(self) -> str | None:
        """Why the server last refused this login, if it did (and no answer came since)."""
        return self._pause.reason()

    def retry_in(self) -> float | None:
        """Seconds before the login may be sent again; None when it may be sent now."""
        waiting = self._pause.waiting()
        return waiting[0] if waiting else None

    def reset_pause(self) -> bool:
        """End the pause after a refused login at once (the app password was fixed)."""
        return self._pause.reset()

    # ----- session ------------------------------------------------------

    async def session(self, *, refresh: bool = False) -> Session:
        if self._session is None or refresh:
            body = await self._send("GET", SESSION_PATH)
            self._session = parse_session(body, self.origin)
        return self._session

    # ----- method calls -------------------------------------------------

    async def call(self, calls: Sequence[Call]) -> list[Call]:
        """Send method calls in one request (at most the session's maxCallsInRequest) and
        return the method responses, error responses included (see `result`)."""
        session = await self.session()
        if not calls:
            return []
        if len(calls) > session.max_calls:
            raise StalwartError(f"{len(calls)} method calls in one request, the server takes {session.max_calls}")
        body = await self._send("POST", session.api_path, {"using": USING, "methodCalls": [list(c) for c in calls]})
        responses = body.get("methodResponses")
        if not isinstance(responses, list):
            raise StalwartError("the server's answer has no methodResponses")
        state = body.get("sessionState")
        if isinstance(state, str) and state != session.state:
            self._session = None  # someone shared or unshared something: read it again next time
        out = []
        for item in responses:
            if not (isinstance(item, list) and len(item) == 3 and isinstance(item[0], str) and isinstance(item[1], dict)):
                raise StalwartError("the server's answer has a malformed method response")
            out.append((item[0], item[1], str(item[2])))
        return out

    # ----- HTTP ---------------------------------------------------------

    def _url(self, path: str) -> httpx.URL:
        try:
            url = self._origin_url.copy_with(raw_path=path.encode("ascii"))
        except (httpx.InvalidURL, UnicodeEncodeError):
            raise StalwartError(f"refusing an odd request path {path[:100]!r}") from None
        if (url.scheme, url.host, url.port, url.userinfo) != (
            self._origin_url.scheme, self._origin_url.host, self._origin_url.port, b""
        ):  # cannot happen with a checked path; the credentials must never leave the origin
            raise StalwartError(f"refusing to send Cisco PDM's login to {url}")
        return url

    async def _send(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:  # one request at a time; and one login try after a refusal
            busy = self._busy_until - self._clock()
            if busy > 0:
                raise StalwartError(f"{self.origin} asked Cisco PDM to wait: tried again in {math.ceil(busy)} s")
            try:
                claimed = self._pause.begin()
            except PauseWaiting as wait:
                raise StalwartAuthError(
                    f"{wait.reason} (not sent again for {math.ceil(wait.left / 60)} minute(s), so that the server "
                    "does not ban Cisco PDM's address; then one request tries again. A new app password saved "
                    "on the config page, System > Stalwart Servers, ends the pause)",
                    retry_in=wait.left,
                ) from None
            url = self._url(path)
            content = None if payload is None else json.dumps(payload).encode()
            headers = {} if content is None else {"Content-Type": "application/json"}
            try:
                status, body, retry_after = await self._request(method, url, content, headers,
                                                                may_retry=claimed is None and self._answered)
            except NotSent:
                if claimed is not None:
                    self._pause.release(claimed)  # never reached the server: the try is given back
                raise
            # Any other error: the request may have reached the server; a claimed try stays used.
            if status in (401, 403) or (status == 429 and _problem_title(body) == AUTH_BANNED_TITLE):
                raise self._refused_now(status, body)
            if status in (429, 503) or (status == 400 and _problem_type(body).endswith(":limit")
                                        and _problem_field(body, "limit") == "maxConcurrentRequests"):
                if claimed is not None:
                    self._pause.release(claimed)
                delay = min(max(retry_after or BUSY_SECONDS, 1.0), MAX_BUSY_SECONDS)
                self._busy_until = self._clock() + delay
                raise StalwartError(f"{url}: the server is busy (HTTP {status} {_problem_text(body)}); "
                                    f"tried again in {math.ceil(delay)} s")
            if status != 200:
                if claimed is not None:
                    self._pause.release(claimed)  # not a refusal, but no proof that the login works either
                raise StalwartError(f"{url}: HTTP {status} {_problem_text(body)}")
            self._answered = True
            if self._pause.cleared(claimed):
                log.warning("%s accepts Cisco PDM's login again", self.origin)
            try:
                parsed = json.loads(body)
            except (ValueError, RecursionError):
                raise StalwartError(f"{url}: the answer is not JSON") from None
            if not isinstance(parsed, dict):
                raise StalwartError(f"{url}: unexpected answer")
            return parsed

    async def _request(self, method: str, url: httpx.URL, content: bytes | None, headers: dict[str, str], *,
                       may_retry: bool) -> tuple[int, bytes, float | None]:
        """Send one request. A refusal (401, 403) is returned without reading its body. A
        connection dropped by the server is tried once more only when the login is known
        to work (`may_retry`): Stalwart closes idle connections, and Cisco PDM only reads."""
        for attempt in (1, 2):
            try:
                async with self._http.stream(method, url, content=content, headers=headers) as response:
                    status = response.status_code
                    retry_after = _retry_after(response.headers.get("Retry-After"))
                    if status in (401, 403):
                        return status, b"", retry_after
                    declared = response.headers.get("Content-Length")
                    if declared and declared.isdigit() and int(declared) > self._max_answer:
                        raise StalwartError(f"{url}: answer too large ({declared} bytes)")
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self._max_answer:
                            raise StalwartError(f"{url}: answer too large (over {self._max_answer} bytes)")
                        chunks.append(chunk)
                    return status, b"".join(chunks), retry_after
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                raise NotSent(f"{url}: {exc}{self._ban_hint()}") from None
            except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
                if attempt == 2 or not may_retry:
                    raise StalwartError(f"{url}: {exc}{self._ban_hint()}") from None
            except httpx.HTTPError as exc:
                raise StalwartError(f"{url}: {exc}{self._ban_hint()}") from None
        raise AssertionError("unreachable")

    def _ban_hint(self) -> str:
        """After a ban, Stalwart drops Cisco PDM's connections: say so when a refusal was seen."""
        if self._pause.reason() is None:
            return ""
        return (" (the server refused Cisco PDM's login before: it may have banned Cisco PDM's address, see "
                "its Blocked IPs)")

    def _refused_now(self, status: int, body: bytes) -> StalwartAuthError:
        if status == 401:
            why = "app password wrong, expired or deleted"
        elif status == 403:
            why = ("Cisco PDM's address is not allowed for this app password, or the server banned it (Blocked IPs), "
                   "or the account may not log in")
        else:
            why = "too many failed logins: the server banned Cisco PDM's address (Blocked IPs)"
        reason = f"{self.origin} refused Cisco PDM's login ({self.user}): HTTP {status}, {why}"
        self._pause.refused(reason)
        log.error("%s: nothing is sent before %s, then one request tries again", reason,
                  time.strftime("%H:%M", time.localtime(time.time() + self._retry_seconds)))
        return StalwartAuthError(reason, retry_in=self._retry_seconds)


def result(responses: Sequence[Call], call_id: str, method: str) -> dict[str, Any]:
    """The arguments of the response to call `call_id`; MethodError if it failed."""
    for name, args, cid in responses:
        if cid != call_id:
            continue
        if name == "error":
            raise MethodError(method, short(args.get("type") or "serverFail", 60), short(args.get("description"), 200))
        if name != method:
            raise StalwartError(f"{method}: the server answered {short(name, 60)}")
        return args
    raise StalwartError(f"{method}: no answer from the server")


def parse_session(body: Mapping[str, Any], origin: str) -> Session:
    accounts = {}
    raw_accounts = body.get("accounts")
    if not isinstance(raw_accounts, dict):
        raise StalwartError("the JMAP session has no accounts")
    for account_id, raw in raw_accounts.items():
        if not isinstance(raw, dict):  # an owner that seemed to leave would have its books emptied
            raise StalwartError("the JMAP session has a malformed account")
        caps = as_dict(raw.get("accountCapabilities"))
        owner = as_dict(caps.get(PRINCIPALS_OWNER))
        accounts[str(account_id)] = Account(
            id=str(account_id),
            name=short(raw.get("name"), 256),
            is_personal=raw.get("isPersonal") is True,
            is_read_only=raw.get("isReadOnly") is True,
            capabilities=frozenset(str(c) for c in caps),
            principal_id=str(owner["principalId"]) if owner.get("principalId") else None,
        )
    capabilities = as_dict(body.get("capabilities"))
    core = as_dict(capabilities.get(CORE))
    api_url = str(body.get("apiUrl") or DEFAULT_API_PATH)[:MAX_API_PATH * 2]
    try:
        parts = urlsplit(api_url)
        path = parts.path
    except ValueError:
        parts, path = urlsplit(""), ""
    if len(path) > MAX_API_PATH or not _PLAIN_PATH.fullmatch(path or ""):
        log.warning("the JMAP session gives an odd apiUrl %r: Cisco PDM uses %s", api_url[:200], DEFAULT_API_PATH)
        path = DEFAULT_API_PATH
    elif parts.netloc and urlunsplit((parts.scheme, parts.netloc, "", "", "")) != origin:
        log.info("the JMAP session names %s; Cisco PDM keeps sending to %s", api_url[:200], origin)
    return Session(
        username=short(body.get("username"), 256),
        api_path=path,
        state=str(body.get("state") or ""),
        accounts=accounts,
        max_calls=_positive(core.get("maxCallsInRequest"), MAX_CALLS),
        max_objects=_positive(core.get("maxObjectsInGet"), MAX_OBJECTS),
        capabilities=frozenset(str(c) for c in capabilities),
    )


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def short(value: Any, limit: int) -> str:
    """Text from the server, cleaned (no control characters) and cut, for names and messages."""
    if value is None:
        return ""
    return clean_text(str(value)[: limit * 4])[:limit]


def _positive(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def _retry_after(value: str | None) -> float | None:
    if value and value.strip().isdigit():
        return float(value.strip())
    return None


def _problem(body: bytes) -> dict[str, Any]:
    if len(body) > 64 * 1024:
        return {}
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _problem_title(body: bytes) -> str:
    return short(_problem(body).get("title"), 100)


def _problem_type(body: bytes) -> str:
    return short(_problem(body).get("type"), 100)


def _problem_field(body: bytes, name: str) -> str:
    return short(_problem(body).get(name), 100)


def _problem_text(body: bytes) -> str:
    """A short reason from an RFC 7807 problem answer (never the whole body)."""
    p = _problem(body)
    return short(p.get("detail") or p.get("title") or p.get("type") or "", 200)

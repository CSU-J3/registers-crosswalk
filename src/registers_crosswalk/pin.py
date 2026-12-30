"""Pin a document: fetch it once, hash it, and mint a source node that POINTS at it.

Nothing here ever writes a fetched document's bytes into this repo. `pin()` refuses a `blob_dir`
that resolves inside the repo root, and a `Source` holds only facts about the document as an object
(where it lives, when it was fetched, what it hashes to, who published it, when). Blobs live in the
consuming project or in the archive copy; the artifact hash verifies either.

CLI: `python -m registers_crosswalk.pin {add,archive,note,rekey,search,check,blobs,ledger}`.
"""

from __future__ import annotations

import argparse
import functools
import gzip
import hashlib
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import urlencode, urljoin, urlsplit

from .apikey import CredentialFailure, redact, redact_text
from .ids import SRC_ID
from .models import (
    ArchiveCopy,
    Artifact,
    CitationRef,
    DriftKey,
    Fetcher,
    Grade,
    KnownFinding,
    Source,
    XrModel,
    check_public_url,
)
from .registry import (
    DATA_DIR,
    Crosswalk,
    check_source_invariants,
    duplicate_of,
    live_sources,
    same_document_of,
    title_adds_anything,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

# A fetch is always injectable so tests never touch the network (working rule 5).
# (url, headers) -> (body, media_type)
FetchFn = Callable[[str, Mapping[str, str] | None], tuple[bytes, str]]
# archive() needs RESPONSE HEADERS rather than a body (Wayback answers in Content-Location), so it
# gets its own injection point of a different shape. Same rule, different signature.
HeadersFn = Callable[[str, Mapping[str, str] | None], Mapping[str, str]]
# SPN2 and the CDX API answer in a JSON body rather than in response headers, so they share a
# third injection point. (url, headers, data) -> parsed JSON: an object from SPN2, a list of rows
# from CDX. `data` None is a GET, bytes is a POST.
JsonFn = Callable[[str, Mapping[str, str] | None, bytes | None], object]
# Polling has to wait between attempts; tests pass a fake so the suite neither sleeps nor drifts.
SleepFn = Callable[[float], None]
# Fetching a capture's `id_` copy has to say WHICH capture Wayback served: it redirects a timestamp
# it does not hold to the nearest one it does. So this fetch also returns the final URL after
# redirects and the response headers (for Memento-Datetime). (url) -> (body, final url, headers)
# A returned fetch is a 2xx; anything else raises urllib's HTTPError, which carries the status.
CaptureFn = Callable[[str], tuple[bytes, str, Mapping[str, str]]]
# The CLI's archiving step, injected for the same reason: tests stay offline. `archive()` answers
# an ArchiveFailure when there is no capture; a plain None is still accepted from an injected fake
# and normalised by `add_source`, so a test double stays a one-liner.
#
# Called as `archive_fn(url, expected=ExpectedDrift(...))`. The pin's drift value is what a capture
# must reproduce before it is attached, reused or new; it is keyword-only so a fake that does not
# care can take `**_` and ignore it.
ArchiveFn = Callable[..., "ArchiveCopy | ArchiveFailure | None"]

_UA = "registers-crosswalk/0.1 (+https://github.com/CSU-J3/registers-crosswalk)"
# eCFR's versioner returns 406 without an Accept-Encoding the client will take (the spec
# handoff's claim, dated 2026-09-17; never observed from this tree, whose `default_fetch` has
# always sent gzip), so gzip is requested on every fetch and decompressed here. The hash is
# ALWAYS over the decompressed bytes, so a server switching its transfer encoding is not drift.
_BASE_HEADERS = {"User-Agent": _UA, "Accept-Encoding": "gzip"}

_EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "text/html": ".html",
    "application/json": ".json",
    "text/plain": ".txt",
}
_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


class MissingKey(RuntimeError):
    """A fetcher needs an API key from the environment and it isn't set."""

    def __init__(self, env_var: str, fetcher: str) -> None:
        super().__init__(f"{fetcher}: environment variable {env_var} is not set")
        self.env_var = env_var
        self.fetcher = fetcher


class MalformedKey(MissingKey):
    """A key is set, but even with its surrounding whitespace stripped it holds whitespace or a
    control character, so whatever it is, it is not the key.

    A MissingKey, so every place that reports a missing key reports this one the same way: exit 2
    from `add` and `search`, KEY_MISSING from `check`, 400 from the console. The message names the
    variable and never the value.
    """

    def __init__(self, env_var: str, fetcher: str) -> None:
        RuntimeError.__init__(
            self,
            f"{fetcher}: environment variable {env_var} contains whitespace or a control character",
        )
        self.env_var = env_var
        self.fetcher = fetcher


# Whitespace and the C0/C1 control characters (Unicode category Cc). None belongs inside a key.
_NOT_IN_A_KEY = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")


def clean_credential(env: Mapping[str, str], env_var: str, fetcher: str) -> str | None:
    """The credential under `env_var` with its surrounding whitespace stripped, or None if unset.

    Stripped the way the console's `.env` parser strips a value: a `.env` saved with CRLF line
    endings and sourced by bash leaves a CR on the end of every value, and a CR sent as part of a
    key is a key api.data.gov does not know. What is left is refused if it still holds whitespace
    or a control character (MalformedKey), naming `env_var` and never the value.
    """
    value = (env.get(env_var) or "").strip()
    if value and _NOT_IN_A_KEY.search(value):
        raise MalformedKey(env_var, fetcher)
    return value or None


def read_key(env: Mapping[str, str], env_var: str, fetcher: str) -> str:
    """`clean_credential`, for a fetcher that cannot run without it: unset is MissingKey."""
    value = clean_credential(env, env_var, fetcher)
    if value is None:
        raise MissingKey(env_var, fetcher)
    return value


def sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _media_type(content_type: str | None) -> str:
    """The bare media type, parameters dropped: "text/html; charset=utf-8" -> "text/html"."""
    if not content_type:
        return "application/octet-stream"
    return content_type.split(";", 1)[0].strip().lower() or "application/octet-stream"


def _request(
    url: str,
    headers: Mapping[str, str] | None = None,
    *,
    base: Mapping[str, str] = _BASE_HEADERS,
    data: bytes | None = None,
) -> urllib.request.Request:
    """A request carrying `base` and `headers`, with any Authorization header unredirected.

    urllib copies a request's ordinary headers onto the request a redirect makes, to whatever host
    the Location names, so a credential among them would follow the redirect there. An
    unredirected header goes only to the host that was asked.

    urllib writes unredirected headers first, so an Authorization header added that way alone would
    go out ahead of Host and change the request on the wire. On a request that carries one, every
    header urllib would have written is laid down unredirected in the order it would have written
    them: the body's Content-Type and Content-Length, then Host, then the rest. The first request's
    bytes are what they were; the ordinary headers still ride on a redirect; Authorization does not.

    The price: a redirect on an authenticated call, even to the same host, arrives without the
    credential and is answered as an anonymous request would be. The credential is never carried
    on, and nothing says it was dropped.
    """
    merged = {**base, **(headers or {})}
    ordinary = {name: value for name, value in merged.items() if name.lower() != "authorization"}
    req = urllib.request.Request(url, data=data, headers=ordinary)
    if len(ordinary) == len(merged):
        return req
    # What urllib's do_request_ would add to the unredirected headers, in its order. It skips each
    # one already present, so it adds nothing more.
    if data is not None:
        if not req.has_header("Content-type"):
            req.add_unredirected_header("Content-type", "application/x-www-form-urlencoded")
        req.add_unredirected_header("Content-length", str(len(data)))
    req.add_unredirected_header("Host", req.host)
    for name, value in merged.items():
        req.add_unredirected_header(name, value)
    return req


def default_fetch(
    url: str, headers: Mapping[str, str] | None = None, *, timeout: float = 60
) -> tuple[bytes, str]:
    """Fetch `url` and return (decompressed body, media type). Follows redirects."""
    req = _request(url, headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        media_type = _media_type(_header(resp.headers, "Content-Type"))
        return _decoded(raw, resp.headers), media_type


_GZIP_MAGIC = b"\x1f\x8b"
# Set by `_fetch_capture` on the headers it returns, never by a server: the capture came with
# "Content-Encoding: gzip" over a body that is not gzip, and the body was taken as served.
ENCODING_MISMATCH = "x-registers-crosswalk-encoding-mismatch"


def _decoded(raw: bytes, headers: Mapping[str, str]) -> bytes:
    """`raw` with its Content-Encoding undone. The hash is ALWAYS over the decoded bytes.

    The header is looked up case-insensitively, always. Wayback sends `content-encoding` in
    lowercase, and an exact-case lookup of a plain dict of those headers hashed still-gzipped bytes
    for seven courtlistener captures in a verification run on 2026-09-24, which then read as seven
    mismatches.

    Only bytes that are gzip are decompressed. On 2026-10-14 Wayback served a capture of the
    Nebraska Examiner with its stored "Content-Encoding: gzip" over a body it had already
    decompressed, and `gzip.decompress` refused it. A body without the gzip magic bytes is taken as
    served; `_fetch_capture` flags it (`ENCODING_MISMATCH`) so a pin's note can say so.
    """
    encoding = (_header(headers, "Content-Encoding") or "").lower()
    if encoding == "gzip":
        return gzip.decompress(raw) if raw[:2] == _GZIP_MAGIC else raw
    if encoding == "deflate":
        return zlib.decompress(raw)
    return raw


@dataclass(frozen=True)
class PinSpec:
    """Everything a fetcher knows about a document before its bytes are read.

    A frozen dataclass rather than an XrModel because `drift_value` is a callable, and typing that
    on a pydantic model would mean turning on `arbitrary_types_allowed` repo-wide (decision 2). A
    PinSpec never serializes; only the `Source` it produces does.
    """

    fetcher: Fetcher
    # Stored on the Source. Key-free, always (decision 1).
    canonical_url: str
    citation: str
    title: str
    grade: Grade
    # Reads the fetched body and returns the value re-fetching will compare against.
    drift_value: Callable[[bytes], str]
    # What to actually request, when that differs from what we store (govinfo re-attaches its key
    # here). Never stored, never printed. None means "fetch canonical_url".
    fetch_url: str | None = None
    drift_key: DriftKey = "sha256"
    # Copied from the fetcher module's VERIFIED / VERIFIED_AT onto every record it mints, so the
    # claim is set once per fetcher rather than re-typed per record.
    fetcher_verified: bool = False
    verified_at: date | None = None
    publisher: str | None = None
    point_in_time: date | None = None
    published_at: date | None = None
    headers: Mapping[str, str] | None = None
    # The Wayback capture the document is read from, by its 14-digit timestamp: `wayback` only.
    # When set, `pin()` reads that capture's `id_` bytes instead of the canonical URL, refuses a
    # capture Wayback does not serve at exactly this timestamp, and attaches it as the archive copy.
    capture_timestamp: str | None = None


@dataclass(frozen=True)
class SearchHit:
    """One candidate document from a fetcher's search, in the shape `add` needs next.

    The point of `search` is the round trip: a case name or a respondent goes in, and what comes
    back is the identifier `add` takes — a cluster id, an AO or MUR number. Everything else on the
    hit is there so a human can tell two hits apart before pinning one.

    A frozen dataclass for the same reason as `PinSpec`: it never serializes to `data/`. It is a
    view of somebody else's search index, not a fact this repo stores.

    `url` is the hit's own public page where the API gives one. It is NEVER a URL carrying a key:
    openfec's search call is authenticated, and the key is used for the query and then forgotten
    (decision 1, `docs/operations.md`).
    """

    identifier: str
    label: str
    court_or_office: str | None = None
    date: str | None = None
    docket_or_number: str | None = None
    citation: str | None = None
    url: str | None = None


_GENERIC_TYPES = frozenset({"binary/octet-stream", "application/octet-stream"})
_URL_SUFFIX = re.compile(r"\.[a-z0-9]{1,8}$")


def _extension(media_type: str, url: str) -> str:
    """The file extension a pinned document is written and listed under.

    A specific served type names it. A generic one says nothing about the file, so the URL's own
    suffix does, when it has one: docquery serves an FEC `.fec` filing as `binary/octet-stream`,
    and `.bin` would hide what it is. No suffix falls back to `.bin`, as before.
    """
    if media_type in _GENERIC_TYPES:
        suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
        if _URL_SUFFIX.fullmatch(suffix):
            return suffix
    return _EXTENSIONS.get(media_type, ".bin")


def _check_blob_dir(blob_dir: Path, *, flag: str = "--blob-dir") -> Path:
    """A blob dir belongs to the CONSUMING project. Refuse anything inside this repo."""
    resolved = blob_dir.expanduser().resolve()
    if resolved.is_relative_to(REPO_ROOT):
        raise ValueError(
            f"blob_dir {resolved} is inside {REPO_ROOT}; this repo never stores document bytes. "
            f"Point {flag} at the consuming project (e.g. New Gray's pins/)."
        )
    return resolved


def pin(
    spec: PinSpec,
    *,
    next_id: str,
    fetch: FetchFn = default_fetch,
    blob_dir: Path | None = None,
    now: datetime | None = None,
    capture_fn: CaptureFn | None = None,
) -> Source:
    """Fetch the document `spec` describes and return the `Source` node for it.

    With `blob_dir` (a path outside this repo), the bytes are also written to
    `<blob_dir>/<sha256><ext>` if that file is not already there — content-addressed, so pinning
    the same bytes twice writes once.

    A spec with a `capture_timestamp` is read from that Wayback capture through `capture_fn`, never
    from its canonical URL, and the capture comes back as the record's archive copy. A capture
    Wayback does not serve at exactly that timestamp raises `CaptureNotServed`: pinning the nearest
    one it redirects to would name one capture and hash another.
    """
    check_public_url(spec.canonical_url)
    target = _check_blob_dir(blob_dir) if blob_dir is not None else None

    archives: list[ArchiveCopy] = []
    if spec.capture_timestamp is not None:
        served = _capture_at(
            spec.canonical_url, spec.capture_timestamp, capture_fn=capture_fn or _fetch_capture
        )
        if isinstance(served, str):
            raise CaptureNotServed(f"{spec.citation}: {served}; nothing pinned")
        body, headers = served
        media_type = _media_type(_header(headers, "Content-Type"))
        archives = [_capture_from_timestamp(spec.canonical_url, spec.capture_timestamp)]
    else:
        body, media_type = fetch(spec.fetch_url or spec.canonical_url, spec.headers)
    if not body:
        # An empty body hashes to a perfectly valid-looking sha256; pinning it would record a
        # failed fetch as a document. Refuse rather than mint a hash of nothing.
        raise ValueError(f"{spec.citation}: fetch returned an empty body; nothing to pin")

    source = Source(
        xr_id=next_id,
        kind="source",
        citation=spec.citation,
        title=spec.title,
        publisher=spec.publisher,
        canonical_url=spec.canonical_url,
        fetcher=spec.fetcher,
        fetcher_verified=spec.fetcher_verified,
        verified_at=spec.verified_at,
        point_in_time=spec.point_in_time,
        published_at=spec.published_at,
        artifact=Artifact(
            sha256=sha256_hex(body),
            byte_length=len(body),
            media_type=media_type,
            fetched_at=now or datetime.now(tz=UTC),
            drift_key=spec.drift_key,
            drift_value=spec.drift_value(body),
        ),
        grade=spec.grade,
        archives=archives,
    )
    if target is not None:
        target.mkdir(parents=True, exist_ok=True)
        blob = target / f"{source.artifact.sha256}{_extension(media_type, source.canonical_url)}"
        if not blob.exists():
            blob.write_bytes(body)
    return source


# --------------------------------------------------------------------------- archiving

_WAYBACK_SAVE = "https://web.archive.org/save/"
# SPN2: POST the url, then poll the job. The anonymous GET above is the synchronous save path,
# which answered 500 for the uscode section URL on 2026-09-18 (anonymous) and again on 2026-09-19
# with keys — see docs/operations.md. SPN2 is the interface Wayback documents for keyholders.
_WAYBACK_SPN2 = "https://web.archive.org/save"
_WAYBACK_SPN2_STATUS = "https://web.archive.org/save/status/"
# Appended to every failure of the anonymous path, the one a run without keys takes.
_ANONYMOUS_PATH = (
    "no WAYBACK keys in this environment, so the anonymous save path was used; "
    "it has answered 500 for these hosts before"
)
_WAYBACK_TS = re.compile(r"/web/(\d{14})/")
# How long to wait between polls of an SPN2 job, and the shape of the wait. Injected in tests so
# they neither sleep nor reach the network.
_SPN2_POLL_SECONDS = 5.0
# Waits between retries of a 5xx, in order: three retries over about a minute. Wayback's
# "Temporarily Offline" blips are short — one on 2026-09-20 was over inside a minute — so the
# schedule is shaped to outlast one without making a failed pin take appreciably longer to fail.
_ARCHIVE_RETRY_WAITS: tuple[float, ...] = (10.0, 20.0, 30.0)
# 429 is a different animal from 5xx and gets its own budget. It is not a fault, it is the service
# telling us the rate: the wait comes from Retry-After when the response carries one, so the only
# number we invent is the fallback. Three tries, because a rate limit that has not lifted after two
# waits is not going to lift inside this pin.
_RATE_LIMIT_TRIES = 3
_RATE_LIMIT_WAIT = 60.0
# Where to ask which captures already exist. Read-only, and not part of Save Page Now: asking
# costs nothing and takes no capture. The CDX API lists every capture of a url; the availability
# API it replaced returns only the one closest, which is no help when that one does not verify.
_WAYBACK_CDX = "https://web.archive.org/cdx/search/cdx"
# How many existing captures reuse will fetch before giving up and asking for a new one. Captures
# whose CDX digest already failed to reproduce the pin are skipped without counting, since a digest
# names the payload.
_REUSE_TRIES = 8
# A new capture is checked by fetching it back at its exact timestamp. Wayback can take a while to
# serve one it has just taken, answering 404 or redirecting to a different timestamp meanwhile, so
# the check is tried three times over ten minutes before the capture is reported as "capture not
# served at returned timestamp" (or "could not be checked", when the last try failed in transport).
_NEW_CAPTURE_WAITS: tuple[float, ...] = (0.0, 300.0, 300.0)
_SERVED_TS = re.compile(r"/web/(\d{14})id_/")


def _response_headers(
    url: str, headers: Mapping[str, str] | None = None, *, timeout: float = 90
) -> Mapping[str, str]:
    req = _request(url, headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return dict(resp.headers)


# A Wayback read's timeout: seconds, which urllib gives the connection and then each read on it;
# or (connect, read), as `requests` spells it, which keeps a server that never takes the connection
# apart from one that takes it and is slow to answer. The weekly archive check uses the pair.
Timeout = float | tuple[float, float]


class _ConnectTimeout(TimeoutError):
    """No connection, TLS handshake included, within a connect timeout: the server never took the
    request, so nothing reached it."""


@functools.cache
def _connecting(
    base: type[http.client.HTTPConnection], connect: float
) -> type[http.client.HTTPConnection]:
    """`base`, making its connection within `connect` seconds and then reading at its own
    timeout. One class per pair, however many requests use it."""

    class Connection(base):
        def connect(self) -> None:
            read, self.timeout = self.timeout, connect
            try:
                super().connect()
            except TimeoutError as exc:
                raise _ConnectTimeout(f"no connection to {self.host} within {connect:g} s") from exc
            finally:
                self.timeout = read
            self.sock.settimeout(read)

    return Connection


class _HTTPWithin(urllib.request.HTTPHandler):
    def __init__(self, connect: float) -> None:
        super().__init__()
        self._connection = _connecting(http.client.HTTPConnection, connect)

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._connection, req)


class _HTTPSWithin(urllib.request.HTTPSHandler):
    def __init__(self, connect: float) -> None:
        super().__init__()
        self._connection = _connecting(http.client.HTTPSConnection, connect)

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._connection, req, context=self._context)


def _urlopen(req: urllib.request.Request, timeout: Timeout) -> http.client.HTTPResponse:
    """`urllib.request.urlopen`, where `timeout` may be (connect, read). A connection not made in
    time raises `URLError` with a `_ConnectTimeout` as its reason; a read that times out raises
    `TimeoutError`, as urlopen's does."""
    if not isinstance(timeout, tuple):
        return urllib.request.urlopen(req, timeout=timeout)
    connect, read = timeout
    opener = urllib.request.build_opener(_HTTPWithin(connect), _HTTPSWithin(connect))
    return opener.open(req, timeout=read)


def _fetch_capture(url: str, *, timeout: Timeout = 90) -> tuple[bytes, str, Mapping[str, str]]:
    """`default_fetch`'s request, returning the final URL and the headers along with the body."""
    req = urllib.request.Request(url, headers=_BASE_HEADERS)
    with _urlopen(req, timeout) as resp:
        raw = resp.read()
        final = resp.geturl()
        headers = {key.lower(): value for key, value in resp.headers.items()}
    if headers.get("content-encoding", "").lower() == "gzip" and raw[:2] != _GZIP_MAGIC:
        headers[ENCODING_MISMATCH] = "gzip declared over a body that is not gzip; taken as served"
    return _decoded(raw, headers), final, headers


def _json_call(
    url: str,
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
    *,
    timeout: Timeout = 90,
) -> Mapping[str, object]:
    """POST (with `data`) or GET `url` and parse the JSON reply. No gzip: these bodies are tiny."""
    req = _request(url, headers, base={"User-Agent": _UA}, data=data)
    with _urlopen(req, timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _header(headers: Mapping[str, str], name: str) -> str | None:
    want = name.lower()
    for key, value in headers.items():
        if key.lower() == want:
            return value
    return None


def _capture_from_timestamp(url: str, timestamp: str) -> ArchiveCopy:
    return ArchiveCopy(
        service="wayback",
        url=f"https://web.archive.org/web/{timestamp}/{url}",
        captured_at=datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC),
    )


@dataclass(frozen=True)
class ExpectedDrift:
    """What a capture must reproduce before it is attached to a pin: the pin's drift value.

    One rule for every capture, reused or new: its `id_` copy, fetched at its exact timestamp,
    must give the pin's drift value when the pin's own fetcher reads it. For a fixed document that
    is the sha256 of the bytes. For a U.S. Code prelim it is the section's last amendment, because
    the page carries per-request session data and its bytes never match twice.
    """

    fetcher: Fetcher
    drift_key: DriftKey
    drift_value: str

    @classmethod
    def of(cls, source: Source) -> ExpectedDrift:
        return cls(source.fetcher, source.artifact.drift_key, source.artifact.drift_value)

    def value_of(self, body: bytes) -> str:
        """The drift value the pin's own fetcher reads from `body`, for the pin's own drift key.
        Raises what the fetcher does."""
        from . import fetchers

        return fetchers.drift_value(self.fetcher, body, self.drift_key)


# `unreadable` is a capture served at its timestamp that the pin's fetcher could not read (a prelim
# page without its source credit). Reuse and a new capture treat it as `mismatch`, as before; the
# weekly check keeps it apart, since it says nothing about whether the pin's text is still there.
CaptureVerdict = Literal["ok", "not_served", "mismatch", "unreadable"]


def _memento_time(value: str) -> datetime | None:
    """A `Memento-Datetime` value as an aware datetime, or None where it names no time.

    Always aware: a date with no zone, or RFC 5322's "-0000", is UTC. `parsedate_to_datetime`
    returns those naive, and a naive datetime is read as this machine's local time by everything
    that converts it, which named another capture on any machine not on UTC.
    """
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when


def _served_timestamps(status: int, final_url: str, headers: Mapping[str, str]) -> set[str]:
    """The capture Wayback actually served: the one `Memento-Datetime` names, and the one the
    final URL names if it names one.

    The status is read first, and only a 200 serves a capture. A 404 comes back at the very URL
    that was asked for, so its URL names the requested timestamp while nothing was served (Part A
    of the weekly-check handoff, 2026-09-26). Only `Memento-Datetime` says which capture a 200 is,
    so a 200 without it serves no capture, whatever its URL names. Either answers the empty set,
    which matches no timestamp. A final URL naming a different capture from the header's is added
    beside it, so the two disagreeing never reads as served.
    """
    if status != 200:
        return set()
    memento = _header(headers, "Memento-Datetime")
    when = _memento_time(memento) if memento else None
    if when is None:
        return set()
    served = {when.astimezone(UTC).strftime("%Y%m%d%H%M%S")}
    m = _SERVED_TS.search(final_url)
    if m is not None:
        served.add(m.group(1))
    return served


class CaptureNotServed(ValueError):
    """A capture pin names a timestamp Wayback does not serve. Nothing was pinned."""


def _capture_at(
    url: str, timestamp: str, *, capture_fn: CaptureFn
) -> tuple[bytes, Mapping[str, str]] | str:
    """The capture of `url` at exactly `timestamp`, as its body and headers; or, as a string, why
    Wayback served none there.

    Wayback serves no capture at a timestamp when it answers 404, when it answers 200 without
    `Memento-Datetime`, or when it serves some other capture (it redirects a timestamp it does not
    hold to the nearest one it does). Any other HTTP error, and any other transport error,
    propagates; the caller decides what it means. One rule for the weekly check, `--repair`, and a
    capture pin's own fetch, so the three cannot disagree about what was served.
    """
    try:
        body, final, headers = capture_fn(f"https://web.archive.org/web/{timestamp}id_/{url}")
        status = 200
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        # A 404 is Wayback's answer about the capture, not a failure to ask it.
        body, final, headers, status = b"", exc.geturl() or "", exc.headers or {}, exc.code
    served = _served_timestamps(status, final, headers)
    if served != {timestamp}:
        if status != 200:
            return f"Wayback serves nothing at {timestamp} (HTTP {status})"
        if not served:
            memento = _header(headers, "Memento-Datetime")
            if memento:
                return (
                    f"Wayback answered for {timestamp} with a Memento-Datetime that names no "
                    f"time: {memento!r}"
                )
            return f"Wayback answered for {timestamp} with no Memento-Datetime"
        return f"Wayback served {', '.join(sorted(served))} for {timestamp}"
    return body, headers


def _check_capture(
    url: str, timestamp: str, expected: ExpectedDrift, *, capture_fn: CaptureFn
) -> tuple[CaptureVerdict, str]:
    """Fetch the capture of `url` at exactly `timestamp` and say whether it reproduces `expected`.

    `not_served` when Wayback served no capture at that timestamp (see `_capture_at`). `mismatch`
    when it served that capture and the bytes do not give the pin's drift value. Drift values are
    compared only once the served timestamp is the one asked for. Any other HTTP error, and any
    other transport error, propagates; the caller decides what it means.
    """
    served = _capture_at(url, timestamp, capture_fn=capture_fn)
    if isinstance(served, str):
        return "not_served", served
    body, _ = served
    try:
        value = expected.value_of(body)
    except Exception as exc:  # noqa: BLE001 - a page the fetcher cannot parse reproduces nothing
        return (
            "unreadable",
            f"the pin's {expected.fetcher} fetcher could not read the capture at {timestamp} "
            f"({type(exc).__name__}: {exc})",
        )
    if value != expected.drift_value:
        return (
            "mismatch",
            f"the capture at {timestamp} does not reproduce the pin's {expected.drift_key}",
        )
    return "ok", f"the capture at {timestamp} reproduces the pin's {expected.drift_key}"


# What one check of an attached archive copy can answer. The first four are `_check_capture`'s;
# `unreachable` is no answer at all (a timeout, a connection error, or an HTTP error other than
# 404), and `not_checkable` is a copy there is nothing to check at (not a Wayback capture with a
# timestamp).
AttachedStatus = Literal[
    "ok", "not_served", "mismatch", "unreadable", "unreachable", "not_checkable"
]


@dataclass(frozen=True)
class AttachedCheck:
    status: AttachedStatus
    detail: str
    # How long a 429 asked a caller to wait before asking again, in seconds: its Retry-After, or
    # `_RATE_LIMIT_WAIT` when it gives none (or 0), as `_retrying` reads it. None for anything else.
    retry_after: float | None = None


def _not_checkable(copy: ArchiveCopy) -> str | None:
    """Why `copy` can't be checked at a timestamp, or None when it can: only a Wayback capture
    with a timestamp can be (a Perma.cc or GovInfo copy is valid, and unchecked)."""
    if copy.service == "wayback" and _WAYBACK_TS.search(copy.url) is not None:
        return None
    return f"the attached {copy.service} copy {copy.url} is not a Wayback capture with a timestamp"


def _check_attached(
    copy: ArchiveCopy, expected: ExpectedDrift, *, capture_fn: CaptureFn
) -> AttachedCheck:
    """One check of a capture attached to a pin: its own URL, at its own timestamp. Never raises.

    `repair_archive` asks it once, about `archives[0]`; the weekly check asks it about every entry
    of every record, up to four times. Both read the answer the same way because it is the same
    answer: only an unreachable Wayback is kept apart from what Wayback said.
    """
    why = _not_checkable(copy)
    if why is not None:
        return AttachedCheck("not_checkable", why)
    m = _WAYBACK_TS.search(copy.url)
    assert m is not None  # _not_checkable said so
    try:
        verdict, detail = _check_capture(
            copy.url[m.end() :], m.group(1), expected, capture_fn=capture_fn
        )
    except urllib.error.HTTPError as exc:
        asked_to_wait = (_retry_after(exc) or _RATE_LIMIT_WAIT) if exc.code == 429 else None
        return AttachedCheck("unreachable", f"HTTP {exc.code}", asked_to_wait)
    except Exception as exc:  # noqa: BLE001 - unreachable is not the same as wrong
        return AttachedCheck("unreachable", f"{type(exc).__name__}: {exc}")
    return AttachedCheck(verdict, detail)


@dataclass(frozen=True)
class ArchiveFailure:
    """Why a capture did not happen, in words fit to print after "archive step failed:".

    `archive()` used to answer None for everything — service down, url refused, still pending —
    and `add_source` turned every one of those into the same sentence. A transient 503 and a URL
    Wayback will never take are not the same problem, and the operator can only act on the first
    one; saying which is which is the whole point of this type.
    """

    reason: str
    # A new capture Save Page Now took and Wayback hasn't served yet. Nothing is kept for it:
    # Wayback's index holds the capture, and the reuse path finds it once it is served, so asking
    # again later is the whole remedy. Each caller says how, in its own terms (`again_later`).
    not_served_yet: bool = False


def again_later(how: str) -> str:
    """What a caller appends to a refusal whose capture isn't served yet: how to ask again.

    Only while the capture still matches: a `pin add` run later re-fetches the document, and a
    document that has changed gets a fresh capture instead of this one.
    """
    return f": {how} again later, and it reuses this capture once it is served, if it still matches"


def _spn2_reason(payload: Mapping[str, object]) -> str:
    """The failure as SPN2 itself described it: status, status_ext and message, when present."""
    bits = []
    for field in ("status", "status_ext", "message"):
        value = payload.get(field)
        if value:
            bits.append(f"{field}={value}")
    return ", ".join(bits) if bits else "no reason given"


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    """The Retry-After header as seconds, accepting both forms the spec allows.

    Delta-seconds is what Wayback sends in practice; the HTTP-date form is parsed too rather than
    ignored, because ignoring it would silently substitute our own number for the one the service
    actually asked for, which is the opposite of honouring it.
    """
    value = (exc.headers.get("Retry-After") if exc.headers else None) or ""
    value = value.strip()
    if not value:
        return None
    try:
        return max(0.0, float(int(value)))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(tz=UTC)).total_seconds())


def _never_connected(exc: BaseException) -> bool:
    """Whether a request failed before a connection was made: refused, or not made within a
    connect timeout. Nothing reached the server, so asking again is safe for any request."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, ConnectionRefusedError | _ConnectTimeout)


def _retrying(
    call: Callable[[], object],
    *,
    sleep_fn: SleepFn,
    waits: Sequence[float] = _ARCHIVE_RETRY_WAITS,
    rate_limit_tries: int = _RATE_LIMIT_TRIES,
    refused: bool = False,
) -> object:
    """Run `call`, retrying a 5xx or a 429, and with `refused` a connection that was never made.
    The 5xx and the 429 have budgets of their own, because each means something different.

    **5xx.** Save Page Now answers 503 with an HTML "Internet Archive: Temporarily Offline" page
    during short outages — one was observed lasting under a minute on 2026-09-20, with the very
    next request succeeding. Before this, that blip propagated as a bare failure and refused an
    otherwise good pin, which for `uscode` (where --archive is required) meant the pin could not
    be made at all until someone tried again by hand.

    **429.** Not a fault but a rate: the service is telling us when to come back, so `Retry-After`
    is honoured when it is sent and `_RATE_LIMIT_WAIT` used only when it is not.

    Any other 4xx is Wayback saying no — a url it will not take, a bad credential — and asking
    again cannot change the answer.

    **A connection never made**, refused or not made within a connect timeout (`_never_connected`),
    is retried with `refused`, on the 5xx schedule and its budget. Only a CDX read asks for it: on
    2026-09-28 one was refused once, got no second attempt, and left `xr_src_0017` UNCHECKED
    where its two answers pointed to ARCHIVE-MISSING.
    """
    server_failures = 0
    rate_limit_tries_used = 0
    while True:
        try:
            return call()
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                rate_limit_tries_used += 1
                if rate_limit_tries_used >= rate_limit_tries:
                    raise
                sleep_fn(_retry_after(exc) or _RATE_LIMIT_WAIT)
                continue
            if exc.code < 500:
                raise
            server_failures += 1
            if server_failures > len(waits):
                raise
            sleep_fn(waits[server_failures - 1])
        except OSError as exc:
            if not (refused and _never_connected(exc)):
                raise
            server_failures += 1
            if server_failures > len(waits):
                raise
            sleep_fn(waits[server_failures - 1])


class _NotAListing(ValueError):
    """A CDX reply that is not a listing: not a list, or a first row that is not its header."""


def _cdx_listing(url: str, *, json_fn: JsonFn, sleep_fn: SleepFn) -> list[dict[str, object]]:
    """Every capture the CDX API lists for `url`, each keyed by the listing's header row.

    `[]` when it lists none, an empty reply or a header row alone, and that is an answer. A reply
    that is not a listing raises `_NotAListing`; a request that fails raises what it raised, once
    `_retrying` has retried a 5xx, a 429 or a connection never made.
    """
    query = urlencode({"url": url, "output": "json", "fl": "timestamp,statuscode,digest"})
    rows = _retrying(
        lambda: json_fn(f"{_WAYBACK_CDX}?{query}", None, None), sleep_fn=sleep_fn, refused=True
    )
    if not isinstance(rows, list):
        raise _NotAListing(f"the reply is a {type(rows).__name__}, not a list")
    if not rows:
        return []
    if "timestamp" not in rows[0]:
        raise _NotAListing("its first row is not a header naming `timestamp`")
    return [dict(zip(rows[0], row, strict=False)) for row in rows[1:]]


def _existing_capture(
    url: str,
    expected: ExpectedDrift,
    *,
    json_fn: JsonFn,
    capture_fn: CaptureFn,
    sleep_fn: SleepFn,
    why: list[str] | None = None,
) -> ArchiveCopy | None:
    """The newest capture Wayback already holds that reproduces the pin's drift value, or None.

    Asking first is worth a request because Save Page Now will not take a new capture of a url it
    captured in the last hour anyway — it answers `success` with the older capture's timestamp
    (observed 2026-09-20: `duration_sec: 0.52`, `resources: []`, nothing fetched). So for a
    document already in the archive, the SPN2 round trip buys nothing and costs a write against a
    rate-limited service. This route skips it.

    The drift value is the whole safety of it. A capture of that url says only that SOMETHING was
    captured there, which is a different claim from "what we pinned is recoverable": a url that
    served a different document last year has a capture, and reusing it would attach a recoverable
    copy of the wrong thing to the record. So the CDX API lists every capture, newest first, and
    each one's own bytes are fetched through the `id_` form (the original response, without
    Wayback's banner or rewriting) at its exact timestamp. The first that Wayback serves at that
    timestamp and that reproduces the pin's drift value is the one reused.

    Best-effort in both directions: any failure here returns None and the caller asks SPN2, which
    is what it would have done anyway. A broken CDX API must not be able to refuse a pin. The
    listing is retried on a 5xx or a 429, as Save Page Now is: the CDX API answered 503 twice in a
    row on 2026-09-24 and then served the listing. With `why`, a list, the reason nothing was
    found is appended to it for a caller that reports one (`repair_archive`).
    """

    def found_nothing(reason: str) -> None:
        if why is not None:
            why.append(reason)

    try:
        # Parsed inside the try: a malformed listing is a broken optimisation, not an error.
        entries = _cdx_listing(url, json_fn=json_fn, sleep_fn=sleep_fn)
    except _NotAListing:
        entries = []
    except Exception as exc:  # noqa: BLE001 - an optimisation may not raise; fall through to SPN2
        code = getattr(exc, "code", None)
        found_nothing(
            f"the CDX listing of {url} could not be read "
            f"({f'HTTP {code}' if code else type(exc).__name__})"
        )
        return None
    if not entries:
        found_nothing(f"the CDX API lists no capture of {url}")
        return None
    rejected_digests: set[str] = set()
    tried = 0
    counts = {"mismatch": 0, "not_served": 0, "unreachable": 0}
    for entry in sorted(entries, key=lambda e: str(e.get("timestamp", "")), reverse=True):
        timestamp, digest = str(entry.get("timestamp", "")), str(entry.get("digest") or "")
        # "-" is a revisit record, whose payload is an earlier capture's; a 3xx, 4xx or 5xx
        # capture holds no document at all.
        if entry.get("statuscode") not in ("200", "-") or len(timestamp) != 14:
            continue
        if digest and digest in rejected_digests:
            continue
        if tried >= _REUSE_TRIES:
            break
        tried += 1
        try:
            verdict, _ = _check_capture(url, timestamp, expected, capture_fn=capture_fn)
        except Exception:  # noqa: BLE001 - one unreachable capture is not a reason to stop
            counts["unreachable"] += 1
            continue
        if verdict == "ok":
            return _capture_from_timestamp(url, timestamp)
        if verdict == "unreadable":
            verdict = "mismatch"  # it reproduces nothing, and its digest will not either
        counts[verdict] += 1
        if verdict == "mismatch" and digest:
            rejected_digests.add(digest)
    found_nothing(
        f"none of the {tried} capture(s) of {url} tried reproduces the pin's {expected.drift_key} "
        f"({counts['mismatch']} did not match, {counts['not_served']} were not served at their "
        f"timestamp, {counts['unreachable']} could not be fetched"
        + (f"; the search stops at {_REUSE_TRIES}" if tried >= _REUSE_TRIES else "")
        + ")"
    )
    return None


def _verified_new_capture(
    url: str,
    copy: ArchiveCopy,
    expected: ExpectedDrift,
    *,
    capture_fn: CaptureFn,
    sleep_fn: SleepFn,
) -> ArchiveCopy | ArchiveFailure:
    """`copy`, if its `id_` copy at the timestamp Save Page Now reported reproduces the pin.

    Save Page Now's word that it took a capture is not a check of what it took: on 2026-09-22 it
    reported two captures (xr_src_0012, xr_src_0013) that Wayback, when they were checked, served
    only by redirecting to an older one, so both records named captures nobody could read at their
    own timestamps. A capture can take days to be served, and `pin archive` can attach it once it
    is (docs/operations.md has the dates). So the capture is fetched back at its exact timestamp.
    One not served there (a 404, an answer without Memento-Datetime, or a redirect to a different
    timestamp) is retried, three tries over ten minutes, and is then reported as "capture not
    served at returned timestamp". A capture that is served and does not reproduce the pin, or
    that the pin's fetcher cannot read, is refused at once. A transport error on the last try says
    so instead, since it is no evidence of what Wayback serves.
    """
    m = _WAYBACK_TS.search(copy.url)
    if m is None:
        return ArchiveFailure(
            f"new capture {copy.url} has no timestamp to verify; nothing attached"
        )
    timestamp = m.group(1)
    refused: list[int] = []  # the status of an HTTP error the last try's fetch answered with

    def fetch(capture_url: str) -> tuple[bytes, str, Mapping[str, str]]:
        refused.clear()
        try:
            return capture_fn(capture_url)
        except urllib.error.HTTPError as exc:
            refused.append(exc.code)
            raise

    last, not_served = "not tried", True
    for wait in _NEW_CAPTURE_WAITS:
        if wait:
            sleep_fn(wait)
        try:
            # A 404 comes back as `not_served`; what raises is an answer that says nothing.
            verdict, detail = _check_capture(url, timestamp, expected, capture_fn=fetch)
        except urllib.error.HTTPError as exc:
            last, not_served = f"HTTP {exc.code}", False
            continue
        except Exception as exc:  # noqa: BLE001 - retried; it says nothing about what is served
            last, not_served = f"{type(exc).__name__}: {exc}", False
            continue
        if verdict == "ok":
            # The capture that was checked: the pin's URL at the timestamp Save Page Now reported,
            # not whatever `original_url` or Content-Location spelled it as.
            return _capture_from_timestamp(url, timestamp)
        if verdict in ("mismatch", "unreadable"):
            return ArchiveFailure(
                f"new capture does not reproduce the pin's {expected.drift_key}: {copy.url}; "
                "nothing attached"
            )
        # The URL already names the timestamp, so a 404 is said as its status alone.
        last, not_served = (f"HTTP {refused[0]}" if refused else detail), True
    tries = f"{len(_NEW_CAPTURE_WAITS)} tries over {sum(_NEW_CAPTURE_WAITS) / 60:.0f} minutes"
    if not_served:
        return ArchiveFailure(
            f"capture not served at returned timestamp: {copy.url}, after {tries} "
            f"(last answer: {last}); nothing attached. Wayback can take days to serve a new "
            "capture",
            not_served_yet=True,
        )
    # No parentheses round the last try: an exception's own text carries them often enough.
    return ArchiveFailure(
        f"new capture could not be checked: {copy.url}, after {tries}, the last ending in {last}; "
        "nothing attached"
    )


def _archive_spn2(
    url: str,
    auth: Mapping[str, str],
    *,
    json_fn: JsonFn,
    sleep_fn: SleepFn,
    timeout: float,
) -> ArchiveCopy | ArchiveFailure:
    """Capture `url` through Wayback's SPN2 job interface: POST the url, then poll the job.

    Raises nothing of its own; `archive()` owns the best-effort contract. `timeout` is the whole
    poll budget, not a per-request one — a job that is still pending when it runs out is a failed
    capture, the same as an error, because the caller has a pin to write or refuse now.

    A `success` here does NOT mean a capture was just taken. SPN2 reuses a capture under an hour
    old and says so in `message`, returning that older capture's timestamp. This function passes it
    on as a success; `archive()` then checks it like any new capture, fetching it back at that
    timestamp. It is why an archive can predate the fetch it belongs to. See docs/operations.md.
    """
    headers = {**auth, "Accept": "application/json"}
    started = _retrying(
        lambda: json_fn(
            _WAYBACK_SPN2,
            {**headers, "Content-Type": "application/x-www-form-urlencoded"},
            urlencode({"url": url}).encode("utf-8"),
        ),
        sleep_fn=sleep_fn,
    )
    assert isinstance(started, Mapping)  # noqa: S101 - json_fn's contract
    job_id = started.get("job_id")
    if not job_id:
        # SPN2 refuses some urls outright (robots, a host it will not fetch) and says so here
        # instead of handing back a job.
        return ArchiveFailure(f"save refused {url}: {_spn2_reason(started)}")
    waited = 0.0
    while waited < timeout:
        sleep_fn(_SPN2_POLL_SECONDS)
        waited += _SPN2_POLL_SECONDS
        state = _retrying(
            lambda: json_fn(f"{_WAYBACK_SPN2_STATUS}{job_id}", headers, None), sleep_fn=sleep_fn
        )
        assert isinstance(state, Mapping)  # noqa: S101 - json_fn's contract
        status = state.get("status")
        if status == "pending":
            continue
        if status != "success":
            # "error", or a status this code does not know: either way there is no capture.
            return ArchiveFailure(f"save job for {url} ended: {_spn2_reason(state)}")
        timestamp = state.get("timestamp")
        if not timestamp:
            return ArchiveFailure(f"save job for {url} reported success with no timestamp")
        return _capture_from_timestamp(str(state.get("original_url") or url), str(timestamp))
    return ArchiveFailure(f"save job for {url} still pending after {timeout:.0f}s")


def archive(
    url: str,
    *,
    expected: ExpectedDrift | None = None,
    headers_fn: HeadersFn | None = None,
    json_fn: JsonFn | None = None,
    capture_fn: CaptureFn | None = None,
    sleep_fn: SleepFn | None = None,
    timeout: float = 90,
    env: Mapping[str, str] | None = None,
) -> ArchiveCopy | ArchiveFailure:
    """Ask the Wayback Machine to capture `url`; return the capture, or why there isn't one.

    Best-effort by design: archiving is a courtesy copy, not the pin. No failure raises — a slow
    or broken archive can't cost you a good fetch — but every failure now says what it was, so
    `add_source` can print a reason the operator can act on rather than one sentence for all of
    them. A transient 5xx or a 429 is retried first; see `_retrying`.

    With `expected`, the pin's drift value, every capture is checked before it is returned: an
    existing one that reproduces it is reused and no capture is requested at all (see
    `_existing_capture`), and a new one is fetched back at its exact timestamp and returned only if
    it reproduces it too (see `_verified_new_capture`). Without it there is no reuse and no check,
    because there would be nothing to check against; every caller that attaches a capture to a
    record passes it.

    Two interfaces, chosen by whether WAYBACK_ACCESS_KEY/WAYBACK_SECRET_KEY are both set. With
    keys, the documented SPN2 job interface: POST the url, poll the job, read `timestamp` from the
    success reply. Without them, the anonymous synchronous save, which answers in
    `Content-Location`. The keyed path is not merely the anonymous one with a header: sending the
    Authorization header on that GET was tried against the uscode section URL on 2026-09-19 and
    answered 500, as the anonymous GET had the day before.

    `env` defaults to `os.environ`, and a caller holding keys OUTSIDE the environment must pass
    its own mapping — `registers_crosswalk.console` does, and a pin made through it took the
    anonymous path for as long as it did not.

    TODO: Perma.cc as a second service (needs an API key and a registrar account).
    """
    env = os.environ if env is None else env
    sleep_fn = sleep_fn or time.sleep
    json_call = json_fn or functools.partial(_json_call, timeout=timeout)
    capture_call = capture_fn or functools.partial(_fetch_capture, timeout=timeout)

    # Ask before asking for a capture, and only with a drift value to check against: a capture is
    # reused when it reproduces what we pinned, never merely because a capture of that url exists.
    if expected is not None:
        existing = _existing_capture(
            url, expected, json_fn=json_call, capture_fn=capture_call, sleep_fn=sleep_fn
        )
        if existing is not None:
            return existing

    new = _new_capture(
        url, env=env, headers_fn=headers_fn, json_fn=json_call, sleep_fn=sleep_fn, timeout=timeout
    )
    if isinstance(new, ArchiveFailure) or expected is None:
        return new
    return _verified_new_capture(url, new, expected, capture_fn=capture_call, sleep_fn=sleep_fn)


def _new_capture(
    url: str,
    *,
    env: Mapping[str, str],
    headers_fn: HeadersFn | None,
    json_fn: JsonFn,
    sleep_fn: SleepFn,
    timeout: float,
) -> ArchiveCopy | ArchiveFailure:
    """Ask Save Page Now for a capture of `url`: SPN2 with keys, the anonymous save without."""
    auth: dict[str, str] = {}
    try:
        access = clean_credential(env, "WAYBACK_ACCESS_KEY", "archive")
        secret = clean_credential(env, "WAYBACK_SECRET_KEY", "archive")
    except MalformedKey as exc:
        # Not the anonymous path instead: a malformed key is an operator's mistake to fix, and
        # quietly archiving without it would hide it behind the anonymous save's own failures.
        return ArchiveFailure(str(exc))
    if access and secret:
        auth["Authorization"] = f"LOW {access}:{secret}"
    try:
        if auth:
            return _archive_spn2(
                url,
                auth,
                json_fn=json_fn,
                sleep_fn=sleep_fn,
                timeout=timeout,
            )
        fn = headers_fn or functools.partial(_response_headers, timeout=timeout)
        headers = _retrying(lambda: fn(f"{_WAYBACK_SAVE}{url}", None), sleep_fn=sleep_fn)
        assert isinstance(headers, Mapping)  # noqa: S101 - headers_fn's contract
        location = _header(headers, "Content-Location")
        if location:
            captured_at = None
            m = _WAYBACK_TS.search(location)
            if m is not None:
                captured_at = datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
            return ArchiveCopy(
                service="wayback",
                url=urljoin("https://web.archive.org", location),
                captured_at=captured_at,
            )
        failure = ArchiveFailure(f"anonymous save of {url} returned no Content-Location")
    except urllib.error.HTTPError as exc:
        # 5xx and 429 have already been retried by the time they reach here.
        if exc.code == 429:
            failure = ArchiveFailure(
                f"HTTP 429 from the Wayback Machine for {url}: still rate limited after "
                f"{_RATE_LIMIT_TRIES} tries"
            )
        else:
            failure = ArchiveFailure(f"HTTP {exc.code} from the Wayback Machine for {url}")
    except Exception as exc:  # noqa: BLE001 - best-effort contract: nothing here may raise
        failure = ArchiveFailure(f"{type(exc).__name__}: {exc}")
    # A keyless run looks exactly like a Wayback outage from the outside: the anonymous save has
    # answered 500 for uscode.house.gov and storage.courtlistener.com while SPN2 took the same urls
    # minutes later. Say which path failed, so the fix (load the keys) is not mistaken for a wait.
    if not auth:
        failure = ArchiveFailure(f"{failure.reason}; {_ANONYMOUS_PATH}")
    return failure


# --------------------------------------------------------------------------- drift

# A transport failure is NOT drift. Every urllib transport error — HTTPError (non-2xx), URLError
# (refused), gaierror (DNS), TimeoutError — subclasses OSError, so that one type cleanly separates
# "we could not reach the document" from "we read the document and it had changed".
_TRANSPORT = OSError
# `check_all` waits this long, ONCE per run, and then re-checks every pin that came back
# fetch_failed. Once per run, not once per pin: on 2026-09-23, 20 of the 45 live pins sat on
# docquery.fec.gov, and 30s each while that one host refused would be ten minutes of sleep, the
# whole job budget of sources-drift.yml and status-page.yml. Nothing else is retried: DRIFT,
# AMENDED and ERROR are answers about the document, and KEY_MISSING cannot change while the
# process runs. Why retry at all: that same day a push-triggered run reported five eCFR pins
# FETCH_FAILED, a run started two and a half minutes later reported two uscode pins timed out, and
# each of the seven was OK on the next run that checked it.
_CHECK_RETRY_WAIT = 30.0


def _failure(exc: Exception, secret: str | None) -> str:
    """A failed re-fetch as a report detail, with the fetcher's key masked out of it first.

    A pin on a keyed host is re-fetched with its key attached, and urllib and http.client quote
    the URL they were given in their errors. The detail goes to stdout, `--json` and the CI log.
    """
    if secret:
        redact(exc, secret)
    return f"{type(exc).__name__}: {exc}"


# A 200 is not always the document. Since 2026-10-04 uscode.house.gov has answered every pinned
# section address with House's "Under Maintenance" page as a 200, and the parse refused it as a
# section that had lost its source credit: ERROR, exit 1, a changed document, while the endpoint
# was down. So `check` reads a body's marks before it parses anything. A pinned PDF starts "%PDF-"
# and a pinned FEC filing starts with its HDR record, whoever fetched them, and a fetcher may name
# marks of its own (uscode: the section heading). A body without them is FETCH_FAILED, exit 3,
# retried once with the rest, and its detail says what was served.
_MARKS: dict[str, tuple[bytes, str]] = {
    ".pdf": (b"%PDF-", "a PDF starts %PDF-"),
    ".fec": (b"HDR", "a .fec filing starts with its HDR line"),
}
_TITLE = re.compile(rb"<title[^>]*>(.*?)</title>", re.I | re.S)


def _served(body: bytes, media_type: str) -> str:
    """What a fetch served, for a report line: its type, its `<title>` or first bytes, its size."""
    m = _TITLE.search(body, 0, 65536)
    if m is None:
        what = f"starting {body[:16]!r}"
    else:
        title = " ".join(html.unescape(m.group(1).decode("utf-8", "replace")).split())
        what = f'"{title[:100]}"' if title else "an empty <title>"
    return f"{media_type or 'no media type'} {what} ({len(body):,} bytes)"


def _not_the_document(source: Source, body: bytes, media_type: str) -> str | None:
    """Why a 200's `body` is not the pinned document at all, or None when it may be.

    Judged before any parse. A body that passes and then fails to parse is the document no longer
    stating what was read from it, which is ERROR, not this.
    """
    from . import fetchers

    ext = _extension(source.artifact.media_type, source.canonical_url)
    if ext in _MARKS and not body.startswith(_MARKS[ext][0]):
        why: str | None = _MARKS[ext][1]
    else:
        why = fetchers.not_the_document(source.fetcher, body)
    if why is None:
        return None
    return f"served {_served(body, media_type)}, not the document: {why}"


def _quoted(detail: str, secret: str | None) -> str:
    """A detail that quotes what a server sent, with the fetcher's key masked out of it."""
    return redact_text(detail, secret) if secret else detail


def _server_error(exc: OSError) -> bool:
    """Whether a failed fetch is the server answering 5xx: its own failure at that address, which
    a second address for the same document may not share. Observed 2026-10-19 and 2026-10-20
    (UTC): three of the four pinned uscode addresses answered HTTP 500 while their temporary pages
    served the sections."""
    return isinstance(exc, urllib.error.HTTPError) and 500 <= exc.code <= 599


def _gone(exc: OSError) -> bool:
    """Whether a failed fetch is the server saying the address itself is gone, 404 or 410: the
    case a second address for the same document exists for. Observed from 2026-10-26: all four
    pinned uscode addresses answered HTTP 404 every week, while the site served the sections at
    its undated addresses."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 410)


DriftStatus = Literal["ok", "fixed", "drift", "amended", "key_missing", "fetch_failed", "error"]

# What `check` says about a pin read from one Wayback capture (`wayback`), instead of fetching it.
FIXED_DETAIL = (
    "read from a Wayback capture, whose bytes cannot change; `pin check --archives` re-verifies "
    "the capture"
)

# status -> process exit code. A check that could not RUN (2, 3) is reported separately from a
# check that ran and found a problem (1); conflating them is how a dead endpoint gets mistaken for
# a changed document. Precedence when a run mixes statuses: 2 > 3 > 1 > 0 — fix the environment
# first, then the transport, and only then read the drift answers, which are meaningless until
# every source was actually reachable.
_EXIT_CODES: dict[str, int] = {
    "ok": 0,
    # Not fetched, by design, and not a problem: see `check`.
    "fixed": 0,
    "drift": 1,
    "amended": 1,
    # A parse failure means the document no longer states what we read from it (uscode dropped its
    # source credit, an API changed shape). The fetch worked, so it is a content problem: exit 1.
    "error": 1,
    "key_missing": 2,
    # The document could not be reached: a transport error, or a 200 that is not the document at
    # all (`_not_the_document`), such as House's maintenance page where a section should be.
    "fetch_failed": 3,
}
# `add` and `search` exit with this when api.data.gov refuses the key, after printing one line,
# `CREDENTIAL FAILURE <fetcher> <status> <code>`. `check` never does: no pin sits on a keyed host.
# It is not 2, which says a key is absent, because this one is present and was turned away, and
# the fix is different: read the code, not the environment.
EXIT_CREDENTIAL_FAILURE = 4

# Reporting precedence, which is NOT numeric order: 2 and 3 outrank 1 because they mean the check
# never ran. Keyed by exit code.
_EXIT_RANK: dict[int, int] = {0: 0, 1: 1, 3: 2, 2: 3}


class DriftReport(XrModel):
    xr_id: str
    citation: str
    status: DriftStatus
    drift_key: DriftKey
    expected: str
    actual: str | None = None
    detail: str | None = None
    # Whether the pin has an archive copy. Drift on an archived source is recoverable — you can
    # still read the old text and diff it. Drift on an unarchived one is not: the digest becomes
    # the only surviving evidence that the old text existed, and it cannot tell you what it said.
    # Same exit code, very different situation, so the row says which.
    archived: bool = True
    # Set when an entry of data/acknowledged.json matches this finding: it still prints and keeps
    # its status, and the exit code leaves it out (`acknowledged.py`).
    acknowledged: KnownFinding | None = None


def check_all(
    sources: Sequence[Source],
    *,
    fetch: FetchFn = default_fetch,
    env: Mapping[str, str] | None = None,
    sleep_fn: SleepFn = time.sleep,
) -> list[DriftReport]:
    """`check` every source, in order; then, if any came back `fetch_failed`, wait
    `_CHECK_RETRY_WAIT` seconds once and check just those again.

    The second answer is the one reported, whatever it is. A pin that fails both times says so in
    its detail, so a FETCH_FAILED line always means two failures at least 30 seconds apart.
    """
    reports = [check(source, fetch=fetch, env=env) for source in sources]
    failed = [i for i, report in enumerate(reports) if report.status == "fetch_failed"]
    if not failed:
        return reports
    sleep_fn(_CHECK_RETRY_WAIT)
    for i in failed:
        retried = check(sources[i], fetch=fetch, env=env)
        if retried.status == "fetch_failed":
            retried = retried.model_copy(
                update={"detail": f"{retried.detail} (retried once after {_CHECK_RETRY_WAIT:g}s)"}
            )
        reports[i] = retried
    return reports


# ----------------------------------------------------------------------- the weekly archive check

# `pin check --archives` re-verifies every capture attached to a pin, at its exact timestamp. A
# capture that verified once can stop existing: Wayback removes captures on an owner's request and
# on exclusion. And Wayback's index for recent captures is not settled: a new capture can take days
# to be served, one Wayback has served can stop being served, and two of its servers can disagree
# about the same URL minutes apart (docs/operations.md has the dates). So one answer settles
# nothing unless it is good, and the verdict keeps three cases apart: a capture that is gone
# (LOST), one Wayback can't find right now (MISSING), and a run that couldn't tell (UNCHECKED).

# Every Wayback request waits at least this long after the one before, which keeps a run under 12
# a minute. Playback is rate-limited as well as Save Page Now: `id_` fetches have been answered 429
# (docs/operations.md has the dates).
_ARCHIVE_GAP = 5.0
# A first sample of every entry, then up to three more rounds for the entries not yet ok, five
# minutes apart, or a 429's Retry-After apart if that is longer, up to ten minutes.
_ARCHIVE_SAMPLES = 4
_ARCHIVE_ROUND_WAIT = 300.0
_ARCHIVE_ROUND_WAIT_MAX = 600.0
# A capture fetch's timeout. Part A's slowest took 2.7 seconds.
_ARCHIVE_CAPTURE_TIMEOUT = 60.0
# A CDX listing's, `_json_call`'s own.
_ARCHIVE_LISTING_TIMEOUT = 90.0
# How long Wayback gets to take each connection, before either of those starts. On 2026-09-28 the
# first runner run's refused connections took about 18 seconds each (15 to 25) rather than failing
# at once, and its 21 of them took 6.3 minutes of the 25-minute budget.
_ARCHIVE_CONNECT_TIMEOUT = 10.0
# This many unanswered requests in a row end a round, and the next round starts with the entries
# it didn't reach. Twenty timeouts would say no more about an outage than three do.
_ARCHIVE_UNREACHABLE_STOP = 3
# The check keeps two budgets, on the clock it is given, and takes no wait that would end past the
# one in force, whether it spaces the rounds or honours a Retry-After, on a capture or on a CDX
# read. The first pass has 25 minutes from the start: when they run out it ends there, and the
# entries it didn't reach go first in the resample rounds. The resample rounds and the CDX reads
# then have 20 minutes from the first pass's end. Until 2026-12-29 one budget covered both: on
# 2026-12-28 the first pass over 149 captures took 21 of its 25 minutes, round 2's five-minute wait
# would have ended past it, and two captures that answered not_served once stayed UNCHECKED.
# Three 300 s waits plus the reads don't fit in 15 minutes, since the third wait would end past
# them; 20 leaves room for all three and for the listing. What is still pending when a budget
# runs out is UNCHECKED with the reason (LOST where a sample was already a mismatch), and the run
# ends on its own verdicts. archives.yml's timeout-minutes: 60 is the backstop behind both, not
# the plan.
_ARCHIVE_BUDGET = 25 * 60.0
_RESAMPLE_BUDGET = 20 * 60.0

ArchiveStatus = Literal["ok", "lost", "missing", "unchecked", "not_checkable"]
_ARCHIVE_LABELS: dict[str, str] = {
    "ok": "OK",
    "lost": "ARCHIVE-LOST",
    "missing": "ARCHIVE-MISSING",
    "unchecked": "UNCHECKED",
    "not_checkable": "NOT CHECKABLE",
}
# status -> exit code. The strongest finding wins, which is NOT numeric order: 5 > 6 > 7 > 0. It
# inverts the drift check's precedence on purpose. A LOST rests on an answer Wayback gave about
# that capture, so an outage elsewhere in the run doesn't weaken it; a MISSING rests on several;
# an UNCHECKED on none. `check --archives` exits 7 only for WAYBACK UNREACHABLE, no answer about
# any capture: a run whose only findings are UNCHECKED, with Wayback answering, exits 0 and names
# them in one `::warning::` line. A known finding (data/acknowledged.json) counts for nothing.
EXIT_ARCHIVE_LOST = 5
EXIT_ARCHIVE_MISSING = 6
EXIT_ARCHIVE_UNCHECKED = 7
_ARCHIVE_EXIT_CODES: dict[str, int] = {
    "ok": 0,
    "not_checkable": 0,
    "lost": EXIT_ARCHIVE_LOST,
    "missing": EXIT_ARCHIVE_MISSING,
    "unchecked": EXIT_ARCHIVE_UNCHECKED,
}
_ARCHIVE_EXIT_RANK: dict[int, int] = {0: 0, 7: 1, 6: 2, 5: 3}


class ArchiveSample(XrModel):
    """One answer about one capture, as `_check_attached` gave it."""

    status: AttachedStatus
    detail: str


class ArchiveReport(XrModel):
    """The weekly check's verdict on one archive entry, from all of its samples."""

    xr_id: str
    citation: str
    fetcher: Fetcher
    drift_key: DriftKey
    expected: str
    archive_url: str
    timestamp: str | None
    status: ArchiveStatus
    detail: str
    samples: list[ArchiveSample]
    # As on DriftReport: a known finding, left out of the exit code.
    acknowledged: KnownFinding | None = None


class _OutOfBudget(Exception):
    """A wait or a request the run's budget can't cover. Its message is the reason."""


class _RateLimited(_OutOfBudget):
    """A 429 in a run told to end at one (`on_429`): what is pending is cut short, as when the
    budget runs out. Its message is the reason."""


class _Paced:
    """Every request at least `_ARCHIVE_GAP` after the one before, and every wait inside the run's
    budget. A wait already taken between two requests (a round's five minutes, a retry's) counts
    towards the gap. `ready` goes before each request and `request` makes it: kept apart because
    `_check_attached` turns anything a fetch raises into an answer, and running out of budget is
    not one."""

    def __init__(self, sleep_fn: SleepFn, clock: Callable[[], float], budget: float) -> None:
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._deadline = clock() + budget
        self._asked = False
        self._rested = 0.0

    def wait(self, seconds: float, why: str) -> None:
        """Sleep `seconds`; or, if that would end past the deadline, don't, and raise `why`."""
        if self._clock() + seconds > self._deadline:
            raise _OutOfBudget(why)
        self._sleep_fn(seconds)
        self._rested += seconds

    def ready(self, why: str) -> None:
        if self._asked and self._rested < _ARCHIVE_GAP:
            self.wait(_ARCHIVE_GAP - self._rested, why)
        if self._clock() > self._deadline:
            raise _OutOfBudget(why)

    def request(self, fn: Callable[..., object], *args: object) -> object:
        self._asked, self._rested = True, 0.0
        return fn(*args)

    def restart(self, budget: float) -> None:
        """A new budget, from now: the resample rounds' own, once the first pass has ended."""
        self._deadline = self._clock() + budget


@dataclass
class _ArchiveEntry:
    source: Source
    copy: ArchiveCopy
    samples: list[AttachedCheck]
    report: ArchiveReport | None = None

    @property
    def timestamp(self) -> str | None:
        m = _WAYBACK_TS.search(self.copy.url)
        return m.group(1) if m else None

    @property
    def url(self) -> str:
        m = _WAYBACK_TS.search(self.copy.url)
        return self.copy.url[m.end() :] if m else self.copy.url


def bytes_vary(source: Source) -> bool:
    """Whether a pin's bytes vary from one request to the next, so none could be kept that hash to
    it: a U.S. Code prelim (`last_amended`), whose page carries per-request session data. Such a
    pin is record-only, left out of the manifest and of `pin blobs`, and its capture is its only
    preservation copy. A `text_and_links` pin is not one: its pinned bytes were kept and hash to
    its artifact, and only their markup churns on the live page."""
    return source.artifact.drift_key == "last_amended"


def _only_copy(source: Source, *, repairable: bool) -> str:
    """What a LOST or MISSING detail adds for a U.S. Code prelim, whose capture is all there is.
    The clause about `--repair` goes only where repair has a listing to search."""
    if not bytes_vary(source):
        return ""
    note = " This capture is the pin's only preservation copy (`pin blobs` leaves prelims out)"
    if not repairable:
        return f"{note}."
    return (
        f"{note}; `--repair` can find another with the same last amendment until the section is "
        "next amended."
    )


def _verdict_from_samples(entry: _ArchiveEntry) -> tuple[ArchiveStatus, str] | None:
    """The verdict on an entry no sample settled as ok, where its samples decide it. None where the
    CDX listing decides it instead: every answer `not_served`, and at least two of them, since one
    is too few to call a capture missing whatever the listing says."""
    xr_id, samples = entry.source.xr_id, entry.samples
    answered = [s for s in samples if s.status != "unreachable"]
    mismatched = [s for s in answered if s.status == "mismatch"]
    if mismatched:
        return "lost", (
            f"{mismatched[-1].detail}, in {len(mismatched)} of {len(samples)} sample(s). "
            f"Next: `pin archive --repair {xr_id}`.{_only_copy(entry.source, repairable=True)}"
        )
    unreadable = [s for s in answered if s.status == "unreadable"]
    if unreadable:
        return "unchecked", (
            f"{unreadable[-1].detail}, so whether it still holds the pin's text can't be told"
        )
    if not samples:
        return "unchecked", "not tried: Wayback unreachable"
    if not answered:
        return "unchecked", f"no answer in {len(samples)} sample(s); the last: {samples[-1].detail}"
    if len(answered) == 1:
        return "unchecked", (
            f"one answer in {len(samples)} sample(s) ({answered[0].detail}); one is too few to "
            "call the capture missing"
        )
    return None


def _verdict_from_listing(
    entry: _ArchiveEntry,
    listing: Callable[[_ArchiveEntry], list[dict[str, object]]],
    now: datetime,
) -> tuple[ArchiveStatus, str]:
    """The verdict on an entry every answer about which was `not_served`: MISSING if the CDX
    listing answers without a row holding a document at that timestamp (`[]` is an answer)."""
    xr_id, ts = entry.source.xr_id, entry.timestamp
    answered = [s for s in entry.samples if s.status != "unreachable"]
    seen = f"not served at {ts} in {len(answered)} answer(s) ({answered[-1].detail})"
    try:
        rows = listing(entry)
    except _OutOfBudget:
        raise  # not an answer about the listing: the run stops asking
    except Exception as exc:  # noqa: BLE001 - a listing that can't be read decides nothing
        code = getattr(exc, "code", None)
        return "unchecked", (
            f"{seen}, and the CDX listing could not be read "
            f"({f'HTTP {code}' if code else f'{type(exc).__name__}: {exc}'})"
        )
    held = [r for r in rows if r.get("timestamp") == ts and r.get("statuscode") in ("200", "-")]
    if held:
        return "unchecked", (
            f"{seen}, but the CDX listing still holds {ts} (statuscode {held[0]['statuscode']}): "
            "an index that is not settled, or a capture on its way out"
        )
    try:
        captured = datetime.strptime(str(ts), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        age = f"the capture is {(now - captured).days} day(s) old"
    except ValueError:
        age = f"{ts} names no date, so the capture's age is unknown"
    # The rows `--repair` would try, as `_existing_capture` picks them: a document, at a timestamp.
    usable = [
        r
        for r in rows
        if r.get("statuscode") in ("200", "-") and len(str(r.get("timestamp", ""))) == 14
    ]
    if usable:
        return "missing", (
            f"{seen}, and the CDX listing has no capture at {ts}; {age}. Next: dispatch the "
            "workflow again after a day, and if it is still missing next Monday, run "
            f"`pin archive --repair {xr_id}`.{_only_copy(entry.source, repairable=True)}"
        )
    listed = "is empty" if not rows else "holds no capture that `--repair` could use"
    return "missing", (
        f"{seen}, and the CDX listing {listed}; {age}. Next: dispatch the workflow again after a "
        "day. `pin archive --repair` has nothing to find: if it is still missing next Monday, it "
        "needs a fresh capture, which this check never takes."
        f"{_only_copy(entry.source, repairable=False)}"
    )


def check_archives(
    sources: Sequence[Source],
    *,
    capture_fn: CaptureFn,
    json_fn: JsonFn,
    sleep_fn: SleepFn,
    now: datetime,
    on_final: Callable[[ArchiveReport], None] | None = None,
    clock: Callable[[], float] | None = None,
    budget: float = _ARCHIVE_BUDGET,
    on_429: Callable[[str], None] | None = None,
    resample_budget: float = _RESAMPLE_BUDGET,
) -> list[ArchiveReport]:
    """Check every entry of every source's `archives`, and return one report each, in order.

    A copy that isn't a Wayback capture with a timestamp is NOT CHECKABLE at once, and nothing is
    asked about it. Every other entry is sampled once; each that isn't ok is sampled again, in up
    to three more rounds, five minutes apart (a 429's Retry-After apart, if longer, up to ten
    minutes). One good answer settles an entry: served at its timestamp and reproducing the pin,
    in any sample, is ok, and it isn't sampled again. Three unanswered in a row end a round, and
    the next round starts with the entries that one didn't reach, so failures at the front of the
    list can't keep the rest from being asked. After the last round, the verdicts the samples
    decide come first, then the CDX listing is read for each entry it decides. The first pass has
    `budget` seconds from the start, on `clock` (`time.monotonic`, looked up at call time), and
    ends where they run out, the entries it didn't reach going first in the next round. The
    resample rounds and the listing have `resample_budget` seconds from the first pass's end. No
    wait is taken that would end past the budget in force: what is pending when the resample
    budget runs out is UNCHECKED, with the reason, or LOST where a sample was already a mismatch.
    `on_final` hears each
    report as soon as it is final, so a run cut short by the job's timeout has already said what
    it reached. With `on_429` (`--stop-on-429`), the first 429, on a capture or on a CDX read,
    ends the run there instead of being waited out: nothing more is asked, what is pending is cut
    short as when the budget runs out, with the reason "429 at xr_src_NNNN", and `on_429` hears
    it. A connection never made is no 429, and is retried or sampled again as before. Never
    writes.
    """
    paced = _Paced(sleep_fn, clock or time.monotonic, budget)
    entries = [_ArchiveEntry(source, copy, []) for source in sources for copy in source.archives]
    fetch = functools.partial(paced.request, capture_fn)
    refusals: list[OSError] = []  # what the CDX API, or a connection to it, refused, reading one

    def end_at_429(entry: _ArchiveEntry) -> None:
        """With `on_429`, the run ends at this 429, answered about `entry`; without it, the 429
        is waited out as before."""
        if on_429 is not None:
            reason = f"429 at {entry.source.xr_id}"
            on_429(reason)
            raise _RateLimited(reason)

    def ask_listing(entry: _ArchiveEntry, *args: object) -> object:
        paced.ready("budget spent while reading the CDX listing")
        try:
            return paced.request(json_fn, *args)
        except OSError as exc:
            refusals.append(exc)
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                end_at_429(entry)
            raise

    def wait_to_retry_listing(seconds: float) -> None:
        last = refusals[-1] if refusals else None
        limited = isinstance(last, urllib.error.HTTPError) and last.code == 429
        asked = _retry_after(last) if limited else None
        why = (
            f"the CDX listing's Retry-After {asked:g} s exceeds the run's budget"
            if asked
            else f"a {seconds:g} s wait to retry the CDX listing exceeds the run's budget"
        )
        # a retry is a request too, so it waits at least as long as any other
        paced.wait(max(seconds, _ARCHIVE_GAP), why)

    def listing(entry: _ArchiveEntry) -> list[dict[str, object]]:
        refusals.clear()
        ask = functools.partial(ask_listing, entry)
        return _cdx_listing(entry.url, json_fn=ask, sleep_fn=wait_to_retry_listing)

    def settle(entry: _ArchiveEntry, status: ArchiveStatus, detail: str) -> None:
        entry.report = ArchiveReport(
            xr_id=entry.source.xr_id,
            citation=entry.source.citation,
            fetcher=entry.source.fetcher,
            drift_key=entry.source.artifact.drift_key,
            expected=entry.source.artifact.drift_value,
            archive_url=entry.copy.url,
            timestamp=entry.timestamp,
            status=status,
            detail=detail,
            samples=[ArchiveSample(status=s.status, detail=s.detail) for s in entry.samples],
        )
        if on_final is not None:
            on_final(entry.report)

    # Nothing to ask Wayback about these, so nothing is asked, and no outage can hold them back.
    for entry in entries:
        why = _not_checkable(entry.copy)
        if why is not None:
            settle(entry, "not_checkable", why)

    def cut_short(pending: Iterable[_ArchiveEntry], reason: str) -> None:
        """What the budget left pending: UNCHECKED, with the reason and the answers so far. LOST
        where a sample was already a mismatch: that is Wayback's own answer about the capture,
        more samples wouldn't change it, and UNCHECKED would hide a finding behind a budget."""
        for entry in pending:
            if entry.report is None:
                so_far = ", ".join(s.status for s in entry.samples) or "none"
                detail = f"{reason}; its answers so far: {so_far}"
                if any(s.status == "mismatch" for s in entry.samples):
                    repair = f"`pin archive --repair {entry.source.xr_id}`"
                    only = _only_copy(entry.source, repairable=True)
                    settle(entry, "lost", f"{detail}. Next: {repair}.{only}")
                else:
                    settle(entry, "unchecked", detail)

    order = [entry for entry in entries if entry.report is None]
    round_wait, retry_afters = _ARCHIVE_ROUND_WAIT, []
    try:
        for n in range(_ARCHIVE_SAMPLES):
            order = [entry for entry in order if entry.report is None]
            if not order:
                break
            if n:
                stretched = bool(retry_afters) and max(retry_afters) > _ARCHIVE_ROUND_WAIT
                paced.wait(
                    round_wait,
                    f"Retry-After {max(retry_afters):g} s exceeds the run's budget before round "
                    f"{n + 1}"
                    if stretched
                    else f"budget spent before round {n + 1}",
                )
            unanswered_in_a_row, retry_afters, asked = 0, [], 0
            try:
                for entry in order:
                    if unanswered_in_a_row >= _ARCHIVE_UNREACHABLE_STOP:
                        break  # the rest wait for the next round, which starts with them
                    paced.ready(f"budget spent in round {n + 1}")
                    asked += 1
                    expected = ExpectedDrift.of(entry.source)
                    check = _check_attached(entry.copy, expected, capture_fn=fetch)
                    entry.samples.append(check)
                    if check.retry_after is not None:  # a 429
                        end_at_429(entry)
                    if check.status == "unreachable":
                        unanswered_in_a_row += 1
                        if check.retry_after is not None:
                            retry_afters.append(check.retry_after)
                    else:
                        unanswered_in_a_row = 0
                    if check.status == "ok":
                        earlier = ", ".join(s.status for s in entry.samples[:-1])
                        after = (
                            f", on sample {len(entry.samples)} after {earlier}" if earlier else ""
                        )
                        settle(entry, "ok", check.detail + after)
            except _RateLimited:
                raise
            except _OutOfBudget:
                if n:
                    raise
                # The first pass ran out its own budget and ends here. The entries it didn't
                # reach go first in round 2, inside the resample budget.
            order = order[asked:] + order[:asked]
            round_wait = min(_ARCHIVE_ROUND_WAIT_MAX, max([_ARCHIVE_ROUND_WAIT, *retry_afters]))
            if n == 0:
                paced.restart(resample_budget)
    except _OutOfBudget as spent:
        cut_short(entries, str(spent))
        return [entry.report for entry in entries if entry.report is not None]

    # The verdicts the samples decide first, so none of them waits behind another entry's listing.
    by_listing = []
    for entry in entries:
        if entry.report is None:
            verdict = _verdict_from_samples(entry)
            if verdict is None:
                by_listing.append(entry)
            else:
                settle(entry, *verdict)
    try:
        if by_listing and retry_afters:
            # The last round heard a 429, and the listing is Wayback too: wait as long as it asked.
            paced.wait(
                min(_ARCHIVE_ROUND_WAIT_MAX, max(retry_afters)),
                f"Retry-After {max(retry_afters):g} s exceeds the run's budget before the CDX "
                "listing",
            )
        for entry in by_listing:
            settle(entry, *_verdict_from_listing(entry, listing, now))
    except _OutOfBudget as spent:
        cut_short(by_listing, str(spent))
    return [entry.report for entry in entries if entry.report is not None]


def _archive_line(report: ArchiveReport) -> str:
    """`pin check`'s layout, with a label column wide enough for ARCHIVE-MISSING. A known finding
    prints KNOWN after its label, and a line saying since and until when."""
    label = _ARCHIVE_LABELS[report.status]
    if report.acknowledged is not None:
        label += " KNOWN"
    line = f"{label:<15} {report.xr_id}  {report.citation}\n{'':16}{report.detail}"
    if report.acknowledged is not None:
        line += f"\n{'':16}{_known_line(report.acknowledged)}"
    return line


def check(
    source: Source, *, fetch: FetchFn = default_fetch, env: Mapping[str, str] | None = None
) -> DriftReport:
    """Re-fetch a pinned document and compare it against what was pinned. One attempt; the retry
    of a `fetch_failed` lives in `check_all`.

    A 200 that is not the document at all by its marks (`_not_the_document`) is `fetch_failed`
    too, with a detail that names what was served, and nothing is parsed out of it. Where the
    fetcher knows a second address for the document (uscode: the section's undated address), that
    address is read once instead, as it is when the pinned address answers HTTP 5xx, 404 or 410,
    and the report's detail says so. Any other transport failure is the answer as it came: a 403,
    a timeout, DNS, a refused connection.

    Compares the fetcher's own drift key, not always the hash: uscode.house.gov re-renders its
    markup, so for those sources the parsed "laws in effect on" date is the signal. For eCFR
    sources a matching hash is not the end of it — the point-in-time URL keeps returning the same
    bytes after the part is amended, so the amendment history is checked too.

    A pin read from one Wayback capture (a fetcher with FIXED_BYTES) is never fetched: its bytes
    are the capture's, which cannot change, and its canonical URL is a live page that was pinned
    this way because it would not hold still. Whether the capture is still served is the weekly
    archive check's question, asked there on Wayback's pacing; asking it here too would double the
    requests for the same answer. It reports `fixed`, so every run still accounts for it.
    """
    # Imported here, not at module scope: the fetchers import PinSpec and default_fetch from this
    # module, so a top-level import either way round would be circular.
    from . import fetchers

    base = {
        "xr_id": source.xr_id,
        "citation": source.citation,
        "drift_key": source.artifact.drift_key,
        "expected": source.artifact.drift_value,
        "archived": bool(source.archives),
    }
    if fetchers.fixed_bytes(source.fetcher):
        return DriftReport(**base, status="fixed", detail=FIXED_DETAIL)
    env = os.environ if env is None else env
    try:
        url, headers = fetchers.content_request(source.fetcher, source.canonical_url, env=env)
    except MissingKey as exc:
        return DriftReport(**base, status="key_missing", detail=str(exc))
    except ValueError as exc:
        # A stored URL no key can be attached to (`apikey.keyed_url`, which names only the URL).
        # One pin's bad record is that pin's error, not the end of the run.
        return DriftReport(**base, status="error", detail=f"{type(exc).__name__}: {exc}")
    secret = fetchers.credential(source.fetcher, env)
    # A fetcher may know a second address for the same document (uscode: the section's undated
    # address). It is read once when the pinned address does not serve the document, and the
    # report says so; without one, what the pinned address did is the answer.
    fallback = fetchers.fallback_url(source.fetcher, source.canonical_url)
    pinned: str | None = None
    # The fetch and the parse are caught separately on purpose: whatever the fetch callable raises
    # is a transport problem, whatever the parse raises is a content problem, and they get
    # different exit codes. A 200 that is not the document at all goes with the transport: the
    # endpoint answered, but not with the document.
    try:
        body, media_type = fetch(url, headers)
    except _TRANSPORT as exc:
        # A 5xx is the server failing at that address, and the second address may not share it.
        # A 404 or a 410 says the address itself is gone, which is what the second one is for.
        # Anything else (a 403, a timeout, DNS, a refused connection) is the answer as it came.
        if fallback is None or not (_server_error(exc) or _gone(exc)):
            return DriftReport(**base, status="fetch_failed", detail=_failure(exc, secret))
        pinned = f"the pinned address: {_failure(exc, secret)}"
    except Exception as exc:
        return DriftReport(**base, status="error", detail=_failure(exc, secret))
    else:
        refused = _not_the_document(source, body, media_type)
        if refused is not None:
            if fallback is None:
                return DriftReport(**base, status="fetch_failed", detail=_quoted(refused, secret))
            pinned = f"the pinned address {refused}"
    via: str | None = None
    if pinned is not None:
        try:
            body, media_type = fetch(fallback, headers)
        except _TRANSPORT as exc:
            detail = f"{pinned}; the fallback address {fallback}: {_failure(exc, secret)}"
            return DriftReport(**base, status="fetch_failed", detail=_quoted(detail, secret))
        except Exception as exc:
            return DriftReport(**base, status="error", detail=_failure(exc, secret))
        again = _not_the_document(source, body, media_type)
        if again is not None:
            detail = f"{pinned}; the fallback address {fallback} {again}"
            return DriftReport(**base, status="fetch_failed", detail=_quoted(detail, secret))
        stated = fetchers.stated_currency(source.fetcher, body)
        said = f", which states {stated}" if stated else ""
        via = _quoted(f"read at the fallback address {fallback}{said}; {pinned}", secret)
    try:
        actual = fetchers.drift_value(source.fetcher, body, source.artifact.drift_key)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        return DriftReport(**base, status="error", detail=f"{detail}; {via}" if via else detail)

    if actual != source.artifact.drift_value:
        if via is None:
            return DriftReport(**base, status="drift", actual=actual)
        detail = f"expected {source.artifact.drift_value}, got {actual}; {via}"
        return DriftReport(**base, status="drift", actual=actual, detail=detail)

    amended_since = fetchers.amended_since(source.fetcher)
    if amended_since is not None:
        try:
            amended = amended_since(source, fetch=fetch)
        except _TRANSPORT as exc:
            return DriftReport(
                **base,
                status="fetch_failed",
                actual=actual,
                detail=f"amendment history unreachable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            return DriftReport(
                **base, status="error", actual=actual, detail=f"{type(exc).__name__}: {exc}"
            )
        if amended is not None:
            return DriftReport(
                **base,
                status="amended",
                actual=actual,
                detail=f"amended since pin: latest substantive amendment {amended.isoformat()}",
            )
    return DriftReport(**base, status="ok", actual=actual, detail=via)


# --------------------------------------------------------------------------- emitting


def _slug(citation: str) -> str:
    return _SLUG_STRIP.sub("-", citation.casefold()).strip("-")


def to_ledger_markdown(source: Source) -> str:
    """One entry in the New Gray source-links house style (three lines)."""
    from . import fetchers

    capture_pin = fetchers.fixed_bytes(source.fetcher)
    # A capture pin's point in time is its capture's day, which the line already names as the
    # capture's; in the head it would read as the document's date. With no publication date given,
    # its head carries no date.
    when = source.published_at if capture_pin else source.published_at or source.point_in_time
    head_bits = [b for b in (source.publisher, when.isoformat() if when else None) if b]
    head = ", ".join(head_bits) if head_bits else "undated"
    # `fetched_at` is UTC, and the day it names can be tomorrow for a reader west of Greenwich, so
    # the entry says which day it means. The document dates beside it are dates, not instants.
    retrieved = f"Retrieved {source.artifact.fetched_at:%Y-%m-%d} UTC"
    # Fetchers with a point in time put it in the title too ("11 CFR Part 114, as of 2026-09-14"),
    # so appending it unconditionally printed the same date twice on one line.
    if source.point_in_time is not None and source.point_in_time.isoformat() not in source.title:
        retrieved += f", as of {source.point_in_time.isoformat()}"
    captured = source.archives[0].captured_at if source.archives else None
    if capture_pin and captured is not None:
        # A capture pin's bytes came from the capture, not from the URL on the next line, and New
        # Gray copies this entry verbatim: so it says so, and names the capture's instant, which is
        # the version of the page the pin holds.
        retrieved = (
            f"Wayback capture of {captured:%Y-%m-%d %H:%M:%S} UTC, "
            f"retrieved {source.artifact.fetched_at:%Y-%m-%d} UTC"
        )
    archive_url = source.archives[0].url if source.archives else "pending"
    # A title that already opens with its citation carries it ("11 CFR Part 114, as of
    # 2026-09-14"), and appending it again would print it twice. A title that does not — a Federal
    # Register document's name, a case name — would otherwise leave the entry naming a document it
    # never cites, which is the one thing a source-links entry has to do. Same predicate as the
    # status page's document cell, from one definition, so the page and the ledger cannot end up
    # describing the same pin two ways.
    document = f"{source.title}, {source.citation}" if title_adds_anything(source) else source.title
    return (
        f"- **{head} ({source.grade.code()})** — {document}. "
        f"{retrieved}; sha256 {source.artifact.sha256[:16]}…; {source.xr_id}.\n"
        f"  {source.canonical_url}\n"
        f"  Archive: {archive_url}"
    )


def to_manifest_line(source: Source) -> str:
    """One line in `sha256sum` format, for verifying a consuming project's blob directory.

    The filename leads with the id because citations are not unique: the six MUR pins share two
    citations, and a manifest naming one file three times cannot pass `sha256sum -c`. The id also
    travels with the file into a `pins/` directory, so no trailing comment is needed to say which
    pin a line is — and `sha256sum` would read such a comment as part of the filename.
    """
    return f"{source.artifact.sha256}  {manifest_name(source)}"


def to_record_line(source: Source) -> str:
    """One line of the record: every pin's sha256 with its id, fetch time, drift key and citation.

    The record is what was pinned; the manifest is what can be re-obtained and checked. A pin whose
    bytes vary per request (`bytes_vary`: a U.S. Code prelim) is in the record and marked
    `record-only`, because its bytes exist nowhere and no manifest line could verify. Every other
    pin, a `text_and_links` one included, is marked `manifest`.
    """
    kind = "record-only" if bytes_vary(source) else "manifest"
    fetched = source.artifact.fetched_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"{source.artifact.sha256}  {source.xr_id}  {fetched}  {source.artifact.drift_key}  "
        f"{kind}  {source.citation}"
    )


def manifest_name(source: Source) -> str:
    """The file name a pin's bytes go under in a consuming project's pins/ directory."""
    ext = _extension(source.artifact.media_type, source.canonical_url)
    return f"{source.xr_id}-{_slug(source.citation)}{ext}"


# --------------------------------------------------------------------------- blobs

MANIFEST_FILE = "MANIFEST.sha256"

BlobStatus = Literal[
    "written", "present", "mismatch", "conflict", "key_missing", "fetch_failed", "error"
]


@dataclass(frozen=True)
class BlobReport:
    """What `save_blobs` did with one pin. Only `written` and `present` leave its bytes in DIR."""

    xr_id: str
    name: str
    status: BlobStatus
    detail: str | None = None
    # A pin whose bytes vary per request (`bytes_vary`) never promised the same bytes twice:
    # uscode's prelim pages carry per-request session tokens, so they cannot hash to the pin, and
    # their Wayback copy is their preservation copy. Such a mismatch is reported, but it is not a
    # failure. A `text_and_links` pin's is one: its bytes are checked by its artifact's sha256.
    expected: bool = False


class _CaptureReads:
    """`blobs`' reads of capture pins from Wayback: each at least `_ARCHIVE_GAP` after the one
    before, as the weekly archive check paces them, and none at all once Wayback has answered 429
    in this run. The pins after a 429 are reported, not asked about."""

    def __init__(self, capture_fn: CaptureFn, sleep_fn: SleepFn) -> None:
        self._capture_fn = capture_fn
        self._sleep_fn = sleep_fn
        self._asked = False
        self._refused_at: str | None = None

    def read(self, source: Source, base: Mapping[str, str]) -> bytes | BlobReport:
        """The bytes of the capture `source` was read from, or the report of why there are none."""
        if self._refused_at is not None:
            detail = (
                f"not asked: Wayback answered 429 at {self._refused_at} in this run; "
                "run blobs again later"
            )
            return BlobReport(**base, status="fetch_failed", detail=detail)
        held = source.archives[0] if source.archives else None
        m = _WAYBACK_TS.search(held.url) if held is not None else None
        if held is None or m is None:
            return BlobReport(**base, status="error", detail="no Wayback capture to read it from")
        if self._asked:
            self._sleep_fn(_ARCHIVE_GAP)
        self._asked = True
        try:
            served = _capture_at(held.url[m.end() :], m.group(1), capture_fn=self._capture_fn)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                self._refused_at = source.xr_id
            detail = f"Wayback answered HTTP {exc.code}"
            return BlobReport(**base, status="fetch_failed", detail=detail)
        except _TRANSPORT as exc:
            return BlobReport(**base, status="fetch_failed", detail=f"{type(exc).__name__}: {exc}")
        if isinstance(served, str):
            return BlobReport(**base, status="fetch_failed", detail=served)
        return served[0]


def _keep_blob(source: Source, target: Path, base: Mapping[str, str], body: bytes) -> BlobReport:
    """Write `body` to `target` if it hashes to the pin; if not, write nothing and say so."""
    actual = sha256_hex(body)
    if actual != source.artifact.sha256:
        expected = bytes_vary(source)
        detail = f"expected {source.artifact.sha256}, got {actual}"
        if expected:
            detail += "; its bytes vary per request, so its Wayback copy is its preservation copy"
        return BlobReport(**base, status="mismatch", detail=detail, expected=expected)
    part = target.with_name(target.name + ".part")
    part.write_bytes(body)
    os.replace(part, target)
    return BlobReport(**base, status="written")


def save_blobs(
    targets: Sequence[Source],
    out_dir: Path,
    *,
    fetch: FetchFn = default_fetch,
    env: Mapping[str, str] | None = None,
    capture_fn: CaptureFn | None = None,
    sleep_fn: SleepFn = time.sleep,
) -> list[BlobReport]:
    """Put each target's bytes in `out_dir` under its manifest name, but only bytes that hash to
    the pin. They are re-fetched through the fetcher's own request path, exactly as `check` does.

    A file already there is never overwritten. Identical bytes are left as they are (`present`, and
    not re-fetched); different bytes are reported (`conflict`) and left alone. A download that does
    not hash to the pin writes nothing (`mismatch`). Each write goes through a `.part` file and a
    rename, so a crash never leaves a truncated file under a pin's name.

    A capture pin (a fetcher with FIXED_BYTES) is read from the capture it was pinned from, at its
    exact timestamp, because its canonical URL is the live page whose bytes never held still. Those
    reads are paced and stop at a 429 (`_CaptureReads`).
    """
    from . import fetchers

    out = _check_blob_dir(out_dir, flag="--out")
    out.mkdir(parents=True, exist_ok=True)
    env = os.environ if env is None else env
    captures = _CaptureReads(capture_fn or _fetch_capture, sleep_fn)
    reports = []
    for source in targets:
        name = manifest_name(source)
        target = out / name
        base = {"xr_id": source.xr_id, "name": name}
        if target.exists():
            held = sha256_hex(target.read_bytes())
            if held == source.artifact.sha256:
                reports.append(BlobReport(**base, status="present"))
            else:
                detail = f"a file with other bytes is already there ({held}); left as it is"
                reports.append(BlobReport(**base, status="conflict", detail=detail))
            continue
        if fetchers.fixed_bytes(source.fetcher):
            read = captures.read(source, base)
            reports.append(
                read if isinstance(read, BlobReport) else _keep_blob(source, target, base, read)
            )
            continue
        try:
            url, headers = fetchers.content_request(source.fetcher, source.canonical_url, env=env)
        except MissingKey as exc:
            reports.append(BlobReport(**base, status="key_missing", detail=str(exc)))
            continue
        except ValueError as exc:  # a stored URL no key can be attached to, as in `check`
            detail = f"{type(exc).__name__}: {exc}"
            reports.append(BlobReport(**base, status="error", detail=detail))
            continue
        secret = fetchers.credential(source.fetcher, env)
        try:
            body, _ = fetch(url, headers)
        except _TRANSPORT as exc:
            reports.append(BlobReport(**base, status="fetch_failed", detail=_failure(exc, secret)))
            continue
        except Exception as exc:
            reports.append(BlobReport(**base, status="error", detail=_failure(exc, secret)))
            continue
        reports.append(_keep_blob(source, target, base, body))
    return reports


def write_blob_manifest(sources: Iterable[Source], out_dir: Path) -> tuple[list[str], list[str]]:
    """Write `out_dir/MANIFEST.sha256`: one `sha256sum` line for every pin whose file in `out_dir`
    hashes to the pin, whether this run wrote it or an earlier run did. Nothing else is listed, so
    `sha256sum -c` passes there. Returns (the lines that verify, the lines the manifest could not
    keep).

    Every pin in `sources` is looked for, not only this run's targets, so an `--only` run adds to
    the manifest instead of shrinking it. The manifest only ever grows: when the one already there
    lists a line that no longer verifies (a copy changed or went missing) or that this command did
    not write, the file is left exactly as it is, and those lines come back for the caller to
    report. Quietly dropping the line of a damaged copy would let `sha256sum -c` pass over it. An
    unchanged manifest is not rewritten, and none is written when no file verifies, because
    `sha256sum -c` fails on an empty one.
    """
    out = _check_blob_dir(out_dir, flag="--out")
    lines = []
    for source in sorted(sources, key=manifest_name):
        held = out / manifest_name(source)
        if held.is_file() and sha256_hex(held.read_bytes()) == source.artifact.sha256:
            lines.append(to_manifest_line(source))
    manifest = out / MANIFEST_FILE
    old = manifest.read_bytes() if manifest.is_file() else b""
    kept = set(lines)
    dropped = [line for line in old.decode("utf-8", "replace").splitlines() if line not in kept]
    if dropped or not lines:
        return lines, dropped
    # "\n" on every platform: `sha256sum -c` would read a "\r" as part of the filename.
    content = ("\n".join(lines) + "\n").encode("utf-8")
    if old != content:
        part = manifest.with_name(MANIFEST_FILE + ".part")
        part.write_bytes(content)
        os.replace(part, manifest)
    return lines, dropped


# --------------------------------------------------------------------------- CLI


def _sources_dir(data_dir: Path) -> Path:
    return data_dir / "sources"


def next_source_id(data_dir: Path) -> str:
    """Mint the next id: the highest existing xr_src_NNNN plus one, zero-padded."""
    highest = 0
    for p in _sources_dir(data_dir).glob("xr_src_*.json"):
        if SRC_ID.match(p.stem):
            highest = max(highest, int(p.stem.rsplit("_", 1)[1]))
    return f"xr_src_{highest + 1:04d}"


def _src_id_arg(value: str) -> str:
    if not SRC_ID.match(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not an xr_src_NNNN id")
    return value


def _cited_in_arg(value: str) -> CitationRef:
    register, sep, local_id = value.partition(":")
    if not sep or not register or not local_id:
        raise argparse.ArgumentTypeError(f"--cited-in expects register:local_id, got {value!r}")
    try:
        return CitationRef(register=register, local_id=local_id, ref_type="record_mention")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _default_targets(xw: Crosswalk) -> list[Source]:
    """`check`'s default target set, in id order: every pin that still claims to be current, plus
    the superseded pins of any fetcher that declares CHECK_SUPERSEDED (`fecfiling` alone).

    One pin per *citation* was the earlier rule, and it was wrong as soon as a citation named a
    proceeding rather than a text. An FEC MUR is one citation over several documents — the
    certification of the vote, the General Counsel's report, the closing notification — and they
    are not versions of each other, so picking the "latest" silently dropped the other two from
    every drift run. A pin nothing supersedes is a document this repo still stands behind, and
    standing behind it is exactly what `check` re-tests.

    Liveness is `registry.live_sources`, the same predicate the duplicate rule and the load-path
    invariant use, so a pin `add` would refuse as a live duplicate is a pin `check` re-fetches.

    A superseded pin is history. Most history cannot be re-tested at its URL (see
    `fetchers.check_superseded`), but a superseded FEC filing can, and the record cites the original
    alongside the amendment, so the original is checked too. A `merged_into` loser never is: it was
    wrong, not old.
    """
    from . import fetchers

    live = live_sources(xw.sources)
    return sorted(
        (
            s
            for s in xw.sources.values()
            if s.xr_id in live or (s.merged_into is None and fetchers.check_superseded(s.fetcher))
        ),
        key=lambda s: s.xr_id,
    )


@dataclass(frozen=True)
class AddOutcome:
    """What `add_source` did, in the shape both callers need to report it.

    A frozen dataclass rather than an exception per refusal: a refusal here is an ordinary answer
    ("that document is already pinned"), not a failure of the program, and the console has to put
    it on a page as readily as the CLI puts it on stderr. `message` is the CLI's own wording,
    unchanged, so the two cannot describe the same refusal differently. The one thing each says
    in its own terms is how to ask again, where `not_served_yet` says asking again will help.
    """

    status: Literal["written", "unchanged", "refused", "archive_failed"]
    message: str
    source: Source | None = None
    path: Path | None = None
    ledger: str | None = None
    # An `archive_failed` whose new capture Wayback hasn't served yet (`ArchiveFailure`'s flag).
    # The message stops at the reason; each caller adds how to ask again, in its own terms.
    not_served_yet: bool = False


def add_source(
    spec: PinSpec,
    *,
    data_dir: Path,
    archive: bool = False,
    supersedes: str | None = None,
    cited_in: list[CitationRef] | None = None,
    notes: str | None = None,
    blob_dir: Path | None = None,
    fetch: FetchFn = default_fetch,
    # Bound at definition time, where `archive` is still the module-level function; the `archive`
    # parameter above only shadows it inside the body.
    archive_fn: ArchiveFn = archive,
    capture_fn: CaptureFn | None = None,
) -> AddOutcome:
    """Guard, fetch, archive and write one pin. The whole write side of `add`, minus argparse.

    Extracted from `_cmd_add` so the console reaches the guards through the same code rather than
    around it (working rule 5 of the console handoff). `_cmd_add` keeps only what is genuinely
    about the command line: the two refusals that can be decided from flags alone, and turning
    `args` into a `PinSpec`. Everything from the `duplicate_of` early exit to the write lives
    here, and every refusal string is the one `tests/test_pin_cli.py` already asserts.

    Returns rather than prints, and never calls `sys.exit`: the caller decides what a refusal
    looks like. `archive_failed` is kept distinct from `refused` because it is the one outcome the
    operator can fix by retrying, which is worth saying on a page with a button on it.
    """
    xw = Crosswalk(data_dir)

    # A capture pin is its own archive copy: the capture it is read from. A second request to
    # Wayback could only attach the same bytes again, so it is refused before any work, here
    # rather than in `_cmd_add` because the console reaches this function with a checkbox.
    if archive and spec.capture_timestamp is not None:
        return AddOutcome(
            status="refused",
            message=(
                f"a {spec.fetcher} pin is its own archive copy (the capture it is read from); "
                "pin it without --archive"
            ),
        )

    # Cheap early exit on the one refusal we can reach without doing any work: re-pinning a
    # document version we already hold. Placed before pin() and before the archive step so a
    # duplicate `add` costs no document fetch and — more to the point — sends no Save Page Now
    # request to archive.org for a URL that is already pinned. It shares duplicate_of() with the
    # authoritative check below, so it is a shortcut, not a second opinion.
    already = duplicate_of(xw.sources, spec.canonical_url, spec.point_in_time)
    if already is not None:
        return AddOutcome(
            status="refused",
            message=(
                f"{spec.canonical_url} at point_in_time {spec.point_in_time} is already pinned "
                f"as {already}"
            ),
        )

    xr_id = next_source_id(data_dir)
    path = _sources_dir(data_dir) / f"{xr_id}.json"
    if path.exists():
        return AddOutcome(status="refused", message=f"refusing to overwrite {path}")

    try:
        source = pin(spec, next_id=xr_id, fetch=fetch, blob_dir=blob_dir, capture_fn=capture_fn)
    except CaptureNotServed as exc:
        return AddOutcome(status="refused", message=str(exc))

    # The other duplicate rule: the same citation at the same drift value is the same document,
    # however its URL and point_in_time happen to read. It cannot join the early exit above,
    # because drift_value is only known once pin() has fetched. It must still run BEFORE the
    # archive step: a refused pin should not cost a Save Page Now capture, which is slow,
    # rate-limited, and leaves a public artifact behind for a pin that was never written.
    #
    # --supersedes is applied first, because naming a pin is the whole override — it makes that pin
    # not live, so the collision disappears. Asking over "every existing source plus this one" is
    # the same question check_source_invariants answers below, which is why the shortcut cannot
    # disagree with the authority; a hit on the new record's own id just means nothing else holds
    # this document.
    candidate = source.model_copy(update={"supersedes": supersedes})
    artifact = candidate.artifact
    held = same_document_of(
        {**xw.sources, candidate.xr_id: candidate},
        candidate.citation,
        artifact.drift_key,
        artifact.drift_value,
    )
    if held is not None and held != candidate.xr_id:
        return AddOutcome(
            status="refused",
            message=(
                f"{candidate.citation} with {artifact.drift_key} {artifact.drift_value} is already "
                f"pinned as {held} and the document has not changed; pass --supersedes {held} to "
                "chain a new pin anyway"
            ),
        )

    # A capture pin arrives with its capture attached; every other pin arrives with none.
    archives: list[ArchiveCopy] = list(source.archives)
    if archive:
        # The drift value goes with the request: `archive()` attaches no capture, reused or new,
        # that does not reproduce it.
        result = archive_fn(source.canonical_url, expected=ExpectedDrift.of(source))
        if not isinstance(result, ArchiveCopy):
            # --archive is a requirement, not a courtesy: the caller asked for a recoverable pin
            # and we could not make one, so there is nothing worth writing. What differs now is
            # that the operator is told WHICH failure it was — a transient 5xx reads differently
            # from a url Wayback will not take, and only one of them is worth retrying.
            #
            # A bare None is still accepted, from an injected fake that has no reason to give,
            # and keeps the wording this refusal has always had.
            reason = (
                result.reason
                if isinstance(result, ArchiveFailure)
                else f"no capture returned for {source.canonical_url}; nothing written"
            )
            return AddOutcome(
                status="archive_failed",
                message=f"archive step failed: {reason}",
                not_served_yet=isinstance(result, ArchiveFailure) and result.not_served_yet,
            )
        archives = [result]
    # pin() builds the document facts; the crosswalk facts (who cites it, what it replaces) are the
    # caller's. Re-validate the assembled node rather than trusting model_copy, which skips it.
    source = Source.model_validate(
        source.model_copy(
            update={
                "archives": archives,
                "cited_in": cited_in or [],
                "supersedes": supersedes,
                "notes": notes,
            }
        ).model_dump()
    )

    # The read path is the authority. Run the would-be record through exactly the invariants
    # Crosswalk applies on load — against every existing source plus this one — so `add` can never
    # leave behind a file that the next validate/check/ledger refuses to load. This is also where
    # a duplicate (canonical_url, point_in_time) is caught: one rule, one implementation, one
    # message, rather than a second copy of the check that can drift from the first.
    try:
        check_source_invariants({**xw.sources, source.xr_id: source}, xw.nodes)
    except ValueError as exc:
        return AddOutcome(status="refused", message=str(exc))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return AddOutcome(
        status="written",
        message=f"wrote {path}",
        source=source,
        path=path,
        ledger=to_ledger_markdown(source),
    )


def archive_source(
    xr_id: str,
    *,
    data_dir: Path,
    archive_fn: ArchiveFn = archive,
) -> AddOutcome:
    """Archive a pin that has none, after the fact. The other half of `--archive`.

    `add --archive` is all-or-nothing: the capture has to succeed or the pin is not written at all.
    That is right when the archive is a requirement — a `uscode` pin without one drifts straight to
    "DRIFT unrecoverable" — but it means a Wayback outage can cost a good fetch of a document that
    only wants an archive as a matter of practice. This is the other order: pin now, archive when
    the service is up, without re-fetching the document or re-deciding anything about it.

    It goes through the SAME `archive_fn` the CLI hands `add_source`, so the reuse-or-capture path
    is one implementation: an existing capture that reproduces this pin's drift value is adopted
    without asking Save Page Now for anything, exactly as it would be at pin time.

    Only the `archives` field is rewritten. Everything else in the file is left as the bytes it
    already was — this is an amendment to one fact about a record, not a re-serialisation of it,
    and a command that quietly reformatted a record while adding an archive would make every such
    run unreviewable.
    """
    xw = Crosswalk(data_dir)
    source = xw.sources.get(xr_id)
    if source is None:
        return AddOutcome(status="refused", message=f"unknown source {xr_id!r}")
    if source.archives:
        held = source.archives[0]
        return AddOutcome(
            status="refused",
            message=f"{xr_id} already has an archive copy: {held.url}",
        )

    result = archive_fn(source.canonical_url, expected=ExpectedDrift.of(source))
    if not isinstance(result, ArchiveCopy):
        reason = (
            result.reason
            if isinstance(result, ArchiveFailure)
            else f"no capture returned for {source.canonical_url}; nothing written"
        )
        return AddOutcome(
            status="archive_failed",
            message=f"archive step failed: {reason}",
            not_served_yet=isinstance(result, ArchiveFailure) and result.not_served_yet,
        )
    return _write_archives(
        xw, source, [result], data_dir=data_dir, message=f"archived {xr_id}: {result.url}"
    )


def _write_archives(
    xw: Crosswalk, source: Source, archives: list[ArchiveCopy], *, data_dir: Path, message: str
) -> AddOutcome:
    """Validate `source` with `archives`, then rewrite that one field of its record and no other."""
    xr_id = source.xr_id
    updated = Source.model_validate(source.model_copy(update={"archives": archives}).model_dump())
    # The read path is the authority here too: an archive can make a record invalid (a cited
    # source is REQUIRED to carry one, and the rules about what an archive may be live in the
    # same place), so the amended record goes through the same gate `add` uses before it is
    # written, against every existing source with this one replaced.
    try:
        check_source_invariants({**xw.sources, xr_id: updated}, xw.nodes)
    except ValueError as exc:
        return AddOutcome(status="refused", message=str(exc))

    path = _sources_dir(data_dir) / f"{xr_id}.json"
    # Read, touch one key, write. Not `model_dump_json` of the whole node: that would rewrite
    # every field and turn a one-fact amendment into a diff nobody can read.
    record = json.loads(path.read_text(encoding="utf-8"))
    record["archives"] = [a.model_dump(mode="json") for a in archives]
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return AddOutcome(
        status="written",
        message=message,
        source=updated,
        path=path,
        ledger=to_ledger_markdown(updated),
    )


def repair_archive(
    xr_id: str,
    *,
    data_dir: Path,
    json_fn: JsonFn | None = None,
    capture_fn: CaptureFn | None = None,
    sleep_fn: SleepFn | None = None,
) -> AddOutcome:
    """Re-verify a pin's attached capture at its exact timestamp, and replace it if it fails.

    If the attached capture reproduces the pin's drift value, nothing changes. If Wayback serves
    no capture at its timestamp (a 404, an answer without Memento-Datetime, or some other
    capture), or serves one whose bytes do not reproduce the pin or that the pin's fetcher cannot
    read, the newest existing capture that does reproduce it (`_existing_capture`, through the CDX
    API) replaces that entry, and only the `archives` field is rewritten. If none can be verified,
    if the attached capture cannot be reached at all, or if it is not a Wayback capture with a
    timestamp (a Perma.cc or GovInfo copy), nothing changes and the reason is reported. Never
    requests a new capture.
    """
    capture_call = capture_fn or _fetch_capture
    json_call = json_fn or _json_call
    xw = Crosswalk(data_dir)
    source = xw.sources.get(xr_id)
    if source is None:
        return AddOutcome(status="refused", message=f"unknown source {xr_id!r}")
    if not source.archives:
        return AddOutcome(
            status="refused",
            message=f"{xr_id} has no archive copy to repair; `pin archive` adds one",
        )
    held = source.archives[0]
    expected = ExpectedDrift.of(source)
    # The capture the record names: its own URL at its own timestamp.
    check = _check_attached(held, expected, capture_fn=capture_call)
    # Only a Wayback capture it can check is ever replaced. Anything else (a Perma.cc or GovInfo
    # copy, or a Wayback URL with no timestamp) is left as it is: unchecked is not wrong.
    if check.status == "not_checkable":
        return AddOutcome(
            status="refused",
            message=f"{xr_id}: {check.detail}, so repair cannot check it; nothing changed",
        )
    if check.status == "unreachable":
        return AddOutcome(
            status="archive_failed",
            message=(
                f"{xr_id}: could not reach the attached capture {held.url} "
                f"({check.detail}); nothing changed"
            ),
        )
    detail = check.detail
    if check.status == "ok":
        return AddOutcome(
            status="unchanged",
            message=f"{xr_id}: {detail}; nothing changed ({held.url})",
            source=source,
        )
    why: list[str] = []
    found = _existing_capture(
        source.canonical_url,
        expected,
        json_fn=json_call,
        capture_fn=capture_call,
        sleep_fn=sleep_fn or time.sleep,
        why=why,
    )
    if found is None:
        return AddOutcome(
            status="archive_failed",
            message=f"{xr_id}: {detail}, and {why[-1]}; nothing changed",
        )
    return _write_archives(
        xw,
        source,
        [found, *source.archives[1:]],
        data_dir=data_dir,
        message=f"repaired {xr_id}: {held.url} -> {found.url} ({detail})",
    )


def note_source(xr_id: str, text: str, *, data_dir: Path) -> AddOutcome:
    """Set a pin's `notes`, offline. The same one-field amendment `archive_source` makes.

    `notes` is a plain-language label — what the document IS in the matter, which the status page
    prints ahead of the title — and it is the one field of a record that is ours rather than a fact
    read off the document, so it is the one field worth being able to restate without re-pinning.
    Nothing is fetched and nothing else in the file is touched: read, replace one key, write.
    """
    text = text.strip()
    if not text:
        return AddOutcome(status="refused", message="a note must not be empty")
    xw = Crosswalk(data_dir)
    source = xw.sources.get(xr_id)
    if source is None:
        return AddOutcome(status="refused", message=f"unknown source {xr_id!r}")

    updated = Source.model_validate(source.model_copy(update={"notes": text}).model_dump())
    try:
        check_source_invariants({**xw.sources, xr_id: updated}, xw.nodes)
    except ValueError as exc:
        return AddOutcome(status="refused", message=str(exc))

    path = _sources_dir(data_dir) / f"{xr_id}.json"
    # Read, touch one key, write — as `archive_source` does, and for the same reason.
    record = json.loads(path.read_text(encoding="utf-8"))
    record["notes"] = text
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return AddOutcome(
        status="written",
        message=f"noted {xr_id}: {text}",
        source=updated,
        path=path,
    )


REKEY_KEY: DriftKey = "text_and_links"


def rekey_source(xr_id: str, *, blob_dir: Path, data_dir: Path) -> AddOutcome:
    """Re-key a pinned HTML page to `text_and_links`, offline, from its pinned bytes.

    For a `manual` HTML pin whose markup churns while its text holds. The bytes are the pin's own
    file in `blob_dir`, under its manifest name or its sha256 name, refused unless they hash to the
    record's `artifact.sha256`; nothing is fetched. Two fields change, `drift_key` and
    `drift_value`, and nothing else in the file: `sha256`, `byte_length` and `fetched_at` stay, so
    the pin keeps its manifest line and `pin blobs` still checks its bytes by their hash.
    """
    from .fetchers import manual

    try:
        folder = _check_blob_dir(blob_dir)
    except ValueError as exc:
        return AddOutcome(status="refused", message=str(exc))
    xw = Crosswalk(data_dir)
    source = xw.sources.get(xr_id)
    if source is None:
        return AddOutcome(status="refused", message=f"unknown source {xr_id!r}")
    artifact = source.artifact
    if source.fetcher != "manual":
        return AddOutcome(
            status="refused",
            message=f"{xr_id} is a {source.fetcher} pin; only manual pins take {REKEY_KEY}",
        )
    if bytes_vary(source):
        return AddOutcome(status="refused", message=f"{xr_id}'s bytes vary per request")
    names = (manifest_name(source), f"{artifact.sha256}{_extension(artifact.media_type, '')}")
    held = next((folder / n for n in names if (folder / n).is_file()), None)
    if held is None:
        return AddOutcome(
            status="refused", message=f"{xr_id}: neither {' nor '.join(names)} is in {folder}"
        )
    body = held.read_bytes()
    got = sha256_hex(body)
    if got != artifact.sha256:
        return AddOutcome(
            status="refused",
            message=(
                f"{xr_id}: {held} hashes {got}, not the pin's {artifact.sha256}; nothing changed"
            ),
        )
    value = manual.text_and_links(body)
    if artifact.drift_key == REKEY_KEY and artifact.drift_value == value:
        return AddOutcome(
            status="unchanged", message=f"{xr_id} is already keyed {REKEY_KEY} {value}"
        )

    rekeyed = artifact.model_copy(update={"drift_key": REKEY_KEY, "drift_value": value})
    try:
        updated = source.model_copy(update={"artifact": rekeyed})
        updated = Source.model_validate(updated.model_dump())
        check_source_invariants({**xw.sources, xr_id: updated}, xw.nodes)
    except ValueError as exc:
        return AddOutcome(status="refused", message=str(exc))

    path = _sources_dir(data_dir) / f"{xr_id}.json"
    # Read, touch two keys, write, as `note_source` does.
    record = json.loads(path.read_text(encoding="utf-8"))
    record["artifact"]["drift_key"] = REKEY_KEY
    record["artifact"]["drift_value"] = value
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return AddOutcome(
        status="written",
        message=f"rekeyed {xr_id}: drift key {REKEY_KEY}, drift value {value}, from {held}",
        source=updated,
        path=path,
    )


def _cmd_rekey(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    """argparse in, exit code out. The guards and the write live in `rekey_source`."""
    del fetch, archive_fn, sleep_fn  # offline: the pinned bytes are read, nothing is fetched
    outcome = rekey_source(args.xr_id, blob_dir=args.blob_dir, data_dir=args.data_dir)
    if outcome.status == "refused":
        print(outcome.message, file=sys.stderr)
        return 1
    print(outcome.message)
    return 0


def _cmd_add(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    """argparse in, exit code out. The guards and the write live in `add_source`."""
    del sleep_fn  # the archive step keeps its own waits, inside archive_fn
    from . import fetchers

    # Refused before any network call: the load path requires a cited source to carry an archive,
    # so this combination could only ever produce a record that cannot be read back. --cited-in
    # does NOT imply --archive — archiving is a separate act with its own failure mode, and
    # silently performing it on the caller's behalf would hide that.
    #
    # This and the next refusal stay here rather than in add_source because both are decided from
    # the flags alone, before there is a spec to hand over — and because both name a flag, which
    # is a fact about the command line and not about pinning. A capture pin is exempt: it carries
    # the capture it is read from, which is the archive copy the load path asks a cited pin for.
    if args.cited_in and not args.archive and not fetchers.fixed_bytes(args.fetcher):
        print("cited sources must carry an archive copy; pass --archive", file=sys.stderr)
        return 1

    # Same shape, fetcher's own requirement: where the canonical URL cannot reproduce the pinned
    # document once it moves, the archive copy is the only thing that can, so the pin is refused
    # without one. Also before any network call.
    if fetchers.requires_archive(args.fetcher) and not args.archive:
        print(f"{args.fetcher} pins must carry an archive copy; pass --archive", file=sys.stderr)
        return 1

    module = fetchers.get(args.fetcher)
    try:
        spec = module.spec_from_args(args, fetch=fetch)
    except MissingKey as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except CredentialFailure as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CREDENTIAL_FAILURE

    outcome = add_source(
        spec,
        data_dir=args.data_dir,
        archive=args.archive,
        supersedes=args.supersedes,
        cited_in=args.cited_in,
        notes=args.notes,
        blob_dir=args.blob_dir,
        fetch=fetch,
        archive_fn=archive_fn,
    )
    if outcome.status != "written":
        again = "nothing was written, so run the same `pin add`"
        print(
            outcome.message + (again_later(again) if outcome.not_served_yet else ""),
            file=sys.stderr,
        )
        return 1
    print(outcome.message)
    print(outcome.ledger)
    return 0


def _cmd_archive(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    """argparse in, exit code out. The guards and the write live in `archive_source` and
    `repair_archive`."""
    del fetch  # the document is not re-fetched: this amends a record, it does not re-pin one
    if args.repair:
        # The CDX listing is retried on a 5xx; its waits go through the injected sleep.
        outcome = repair_archive(args.xr_id, data_dir=args.data_dir, sleep_fn=sleep_fn)
    else:
        # the archive step keeps its own waits, inside archive_fn
        outcome = archive_source(args.xr_id, data_dir=args.data_dir, archive_fn=archive_fn)
    if outcome.status == "unchanged":
        print(outcome.message)
        return 0
    if outcome.status != "written":
        again = again_later(f"run `pin archive {args.xr_id}`") if outcome.not_served_yet else ""
        print(outcome.message + again, file=sys.stderr)
        return 1
    print(outcome.message)
    print(outcome.ledger)
    return 0


def _cmd_note(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    """argparse in, exit code out. The guards and the write live in `note_source`."""
    del fetch, archive_fn, sleep_fn  # offline: a label is restated, the document is not touched
    outcome = note_source(args.xr_id, args.text, data_dir=args.data_dir)
    if outcome.status != "written":
        print(outcome.message, file=sys.stderr)
        return 1
    print(outcome.message)
    return 0


def _cmd_check_archives(args: argparse.Namespace, sleep_fn: SleepFn) -> int:
    """`check --archives`: every attached capture, never the documents. Reads Wayback, anonymously;
    never writes, never asks Save Page Now for anything, needs no key."""
    if args.all:
        # Refused, not ignored: it would read as a change of scope, and there is none to add.
        print(
            "--archives already checks every entry of every record that has one; --all adds "
            "nothing to it",
            file=sys.stderr,
        )
        return 1
    xw = Crosswalk(args.data_dir)
    if args.only:
        source = xw.sources.get(args.only)
        if source is None:
            print(f"unknown source {args.only!r}", file=sys.stderr)
            return 1
        if not source.archives:
            print(
                f"{args.only} has no archive copy to check; `pin archive` adds one", file=sys.stderr
            )
            return 1
        targets = [source]
    else:
        # Live, superseded or merged away alike: a capture's bytes don't depend on its pin's
        # liveness, and a superseded pin's capture is still what its ledger entry cites.
        targets = sorted((s for s in xw.sources.values() if s.archives), key=lambda s: s.xr_id)

    try:
        entries = _acknowledged_entries(args, xw)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    from . import acknowledged

    today = _today()
    # With --json, stdout carries the JSON and nothing else, so `archives.yml` can keep it for the
    # status page; the lines a reader follows go to stderr instead, each as soon as it is final, and
    # the run's log reads the same either way.
    log = sys.stderr if args.json else sys.stdout

    def show(report: ArchiveReport) -> None:
        [report], _ = acknowledged.apply_archives([report], entries, today)
        print(_archive_line(report), file=log, flush=True)

    ended: list[str] = []  # with --stop-on-429, the 429 that ended the run, if one did
    reports = check_archives(
        targets,
        # Looked up here, at call time, so a test's stand-in for either is the one used.
        capture_fn=functools.partial(
            _fetch_capture, timeout=(_ARCHIVE_CONNECT_TIMEOUT, _ARCHIVE_CAPTURE_TIMEOUT)
        ),
        json_fn=functools.partial(
            _json_call, timeout=(_ARCHIVE_CONNECT_TIMEOUT, _ARCHIVE_LISTING_TIMEOUT)
        ),
        sleep_fn=sleep_fn,
        now=datetime.now(tz=UTC),
        on_final=show,
        on_429=ended.append if args.stop_on_429 else None,
    )
    reports, unused = acknowledged.apply_archives(reports, entries, today)
    checkable = [r for r in reports if r.status != "not_checkable"]
    unreachable = bool(checkable) and all(
        s.status == "unreachable" for r in checkable for s in r.samples
    )
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in reports], indent=2))
    for entry in unused:
        print(entry.unused_line(), file=log)
    counts = ", ".join(
        f"{sum(r.status == status for r in reports)} {label}"
        for status, label in _ARCHIVE_LABELS.items()
    )
    print(f"{len(reports)} attached capture(s): {counts}", file=log)
    counted = [r for r in reports if r.acknowledged is None]
    code = max(
        (_ARCHIVE_EXIT_CODES[r.status] for r in counted), default=0, key=_ARCHIVE_EXIT_RANK.get
    )
    if unreachable:
        # No answer about any capture: the run checked nothing, which exit 7 says.
        print("WAYBACK UNREACHABLE", file=log)
        code = EXIT_ARCHIVE_UNCHECKED
    elif code == EXIT_ARCHIVE_UNCHECKED:
        # UNCHECKED and nothing worse, with Wayback answering about at least one capture: a run
        # that couldn't settle some captures, which says nothing against them. It ends green and
        # names them in one warning, which GitHub shows as an annotation and a local log keeps as
        # a line.
        print(_unchecked_warning([r for r in counted if r.status == "unchecked"]), file=log)
        code = 0
    if ended:
        print(f"ENDED: {ended[0]}", file=log)
    return code


def _unchecked_warning(reports: Sequence[ArchiveReport]) -> str:
    """One GitHub workflow command naming each UNCHECKED capture and why, on one line."""
    named = ", ".join(
        f"{r.xr_id} ({r.detail.replace('; its answers so far: ', '; ')})" for r in reports
    )
    message = f"{len(reports)} capture(s) UNCHECKED: {named}"
    # A workflow command's message escapes these three, or the runner cuts the line at them.
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning title=Archive check::{message}"


def _cmd_check(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    del archive_fn  # check never archives
    if args.stop_on_429 and not args.archives:
        # Refused, not ignored: ignored, it would let the drift check re-fetch every document
        # under a flag that reads as a stop.
        print(
            "--stop-on-429 goes with --archives; the drift check has no such stop", file=sys.stderr
        )
        return 1
    if args.archives:
        return _cmd_check_archives(args, sleep_fn)
    xw = Crosswalk(args.data_dir)
    if args.only:
        source = xw.sources.get(args.only)
        if source is None:
            print(f"unknown source {args.only!r}", file=sys.stderr)
            return 1
        targets: Iterable[Source] = [source]
    elif args.all:
        # Literally every record on disk, superseded pins and `merged_into` losers alike: --all is
        # for asking whether the documents behind the whole history are still there, which is a
        # different question from whether what we stand behind today still matches.
        targets = sorted(xw.sources.values(), key=lambda s: s.xr_id)
    else:
        targets = _default_targets(xw)

    try:
        entries = _acknowledged_entries(args, xw)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    from . import acknowledged

    reports = check_all(list(targets), fetch=fetch, sleep_fn=sleep_fn)
    reports, unused = acknowledged.apply_drift(reports, entries, _today())
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in reports], indent=2))
    else:
        for r in reports:
            label = r.status.upper()
            if r.status == "drift" and not r.archived:
                label = "DRIFT unrecoverable (no archive)"
            if r.acknowledged is not None:
                label += " KNOWN"
            line = f"{label:<11} {r.xr_id}  {r.citation}"
            if r.detail:
                line += f"\n            {r.detail}"
            elif r.status == "drift":
                line += f"\n            expected {r.expected}, got {r.actual}"
            if r.acknowledged is not None:
                line += f"\n            {_known_line(r.acknowledged)}"
            print(line)
    # With --json, stdout carries the JSON and nothing else.
    for entry in unused:
        print(entry.unused_line(), file=sys.stderr if args.json else sys.stdout)
    counted = [r for r in reports if r.acknowledged is None]
    return max((_EXIT_CODES[r.status] for r in counted), default=0, key=_EXIT_RANK.get)


def _today() -> date:
    """The run's UTC date, which an acknowledged finding's `expires` is compared with."""
    return datetime.now(tz=UTC).date()


def _known_line(known: KnownFinding) -> str:
    return f"known since {known.since.isoformat()}, until {known.until.isoformat()}: {known.note}"


def _acknowledged_entries(args: argparse.Namespace, xw: Crosswalk) -> list:
    """The entries of `--acknowledged`, by default data/acknowledged.json beside `--data-dir`'s
    sources. No file means none. A file that fails its checks ends the run before any request."""
    from . import acknowledged

    path = args.acknowledged or Path(args.data_dir) / acknowledged.FILE_NAME
    return acknowledged.load(path, xw.sources)


def _cmd_search(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    """Look a document up and print the `add` that would pin it. Reads; never writes.

    Deliberately does NOT touch `data/`: search answers "what is this document called and what is
    its id", which is a question about the publisher's index, not about what this repo holds.
    """
    del archive_fn, sleep_fn  # search never archives, and a search is not retried
    from . import fetchers

    doc_type = args.doc_type or fetchers.search_types(args.fetcher)[0]
    try:
        hits = fetchers.search(
            args.fetcher, args.query, doc_type=doc_type, fetch=fetch, env=os.environ
        )
    except MissingKey as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except CredentialFailure as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CREDENTIAL_FAILURE

    if args.json:
        print(json.dumps([asdict(h) for h in hits], indent=2))
    else:
        for hit in hits:
            print(
                "  ".join(
                    (
                        hit.identifier or "-",
                        hit.date or "-",
                        hit.label or "-",
                        hit.docket_or_number or "-",
                        hit.citation or "-",
                    )
                )
            )
    if not hits:
        print(f"no {doc_type} matched {args.query!r}", file=sys.stderr)
        return 1
    # The round trip, and the reason this subcommand exists: the last line is the command that
    # pins the first hit, ready to paste. A hit with no pinnable identifier says so instead of
    # printing a command that would pin the wrong document.
    command = fetchers.add_command(args.fetcher, hits[0], doc_type)
    print()
    print(command or f"{len(hits)} hit(s); a {doc_type} hit is not pinnable directly")
    return 0


def _cmd_blobs(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    """Write verified copies of the pinned documents to a consuming project's directory."""
    del archive_fn  # blobs never archives, and a mismatch is not retried
    xw = Crosswalk(args.data_dir)
    everything = sorted(xw.sources.values(), key=lambda s: s.xr_id)
    if args.only:
        unknown = [x for x in args.only if x not in xw.sources]
        if unknown:
            print(f"unknown source(s): {', '.join(unknown)}", file=sys.stderr)
            return 1
        targets = [xw.sources[x] for x in sorted(set(args.only))]
    else:
        targets = everything
    try:
        # sleep_fn paces the reads of capture pins from Wayback, and nothing else.
        reports = save_blobs(targets, args.out, fetch=fetch, sleep_fn=sleep_fn)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for r in reports:
        line = f"{r.status.upper():<12} {r.xr_id}  {r.name}"
        if r.detail:
            line += f"\n             {r.detail}"
        print(line)
    listed, dropped = write_blob_manifest(everything, args.out)
    if dropped:
        print(
            f"{'CONFLICT':<12} {MANIFEST_FILE}  left as it is; it lists lines this run can't keep:"
        )
        for line in dropped:
            print(f"             {line}")
        manifest_state = f"{MANIFEST_FILE} left as it is"
    else:
        manifest_state = f"{MANIFEST_FILE} lists {len(listed)} file(s)"
    written = sum(r.status == "written" for r in reports)
    present = sum(r.status == "present" for r in reports)
    print(
        f"{written} written, {present} already present, {len(reports) - written - present} not "
        f"written; {manifest_state}"
    )
    failed = [r for r in reports if r.status not in ("written", "present") and not r.expected]
    return 1 if failed or dropped else 0


def _cmd_ledger(
    args: argparse.Namespace, fetch: FetchFn, archive_fn: ArchiveFn, sleep_fn: SleepFn
) -> int:
    del fetch, archive_fn, sleep_fn  # offline command; it only reads what is already pinned
    xw = Crosswalk(args.data_dir)
    sources = sorted(xw.sources.values(), key=lambda s: s.xr_id)
    if args.since is not None:
        sources = [s for s in sources if s.artifact.fetched_at.date() >= args.since]
    if args.format in ("manifest", "record"):
        # "\n" on every platform: redirected on Windows, print() writes "\r\n", and `sha256sum -c`
        # reads the "\r" as part of each filename (it failed exactly so on 2026-09-24).
        try:
            sys.stdout.reconfigure(newline="\n")
        except (AttributeError, ValueError):
            pass  # a replaced stdout that cannot be reconfigured already writes what it is given
    if args.format == "manifest":
        # Only pins whose bytes can be re-obtained and checked, so `sha256sum -c` passes over the
        # manifest wherever those bytes are kept. The rest are named on stderr, never dropped
        # silently; `--format record` lists them.
        for source in sources:
            if not bytes_vary(source):
                print(to_manifest_line(source))
            else:
                print(
                    f"left out of the manifest: {source.xr_id} ({source.citation}): its drift key "
                    f"is {source.artifact.drift_key}, so its bytes cannot be re-obtained to check; "
                    "`--format record` lists it",
                    file=sys.stderr,
                )
        return 0
    for source in sources:
        print(to_record_line(source) if args.format == "record" else to_ledger_markdown(source))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    from . import fetchers

    parser = argparse.ArgumentParser(prog="registers_crosswalk.pin", description=__doc__)
    parser.add_argument(
        "--data-dir", type=Path, default=DATA_DIR, help="crosswalk data/ dir (default: this repo's)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="pin a document and mint its xr_src node")
    add.set_defaults(handler=_cmd_add)
    add_sub = add.add_subparsers(dest="fetcher", required=True)
    for name in fetchers.NAMES:
        module = fetchers.get(name)
        fetcher_parser = add_sub.add_parser(name, help=module.HELP)
        module.add_arguments(fetcher_parser)
        fetcher_parser.add_argument(
            "--blob-dir",
            type=Path,
            default=None,
            help="write the bytes to <dir>/<sha256><ext>; must be OUTSIDE this repo",
        )
        fetcher_parser.add_argument(
            "--archive", action="store_true", help="also request a Wayback capture"
        )
        fetcher_parser.add_argument(
            "--supersedes", type=_src_id_arg, default=None, metavar="xr_src_NNNN"
        )
        fetcher_parser.add_argument(
            "--notes",
            default=None,
            metavar="TEXT",
            help="a plain-language label; the status page prints it ahead of the title",
        )
        fetcher_parser.add_argument(
            "--cited-in",
            type=_cited_in_arg,
            action="append",
            default=[],
            metavar="register:local_id",
            help="a register record that cites this document (repeatable)",
        )

    archive_parser = sub.add_parser(
        "archive", help="add an archive copy to a pin that has none (does not re-fetch)"
    )
    archive_parser.set_defaults(handler=_cmd_archive)
    archive_parser.add_argument("xr_id", type=_src_id_arg, metavar="xr_src_NNNN")
    archive_parser.add_argument(
        "--repair",
        action="store_true",
        help="re-verify the attached capture at its exact timestamp; replace it only if it fails",
    )

    note_parser = sub.add_parser(
        "note", help="set a pin's notes label (offline; nothing else moves)"
    )
    note_parser.set_defaults(handler=_cmd_note)
    note_parser.add_argument("xr_id", type=_src_id_arg, metavar="xr_src_NNNN")
    note_parser.add_argument("text", help="the plain-language label; replaces any existing one")

    rekey_parser = sub.add_parser(
        "rekey",
        help="re-key a manual HTML pin to text_and_links from its pinned file (offline; only the "
        "drift key and value move)",
    )
    rekey_parser.set_defaults(handler=_cmd_rekey)
    rekey_parser.add_argument("xr_id", type=_src_id_arg, metavar="xr_src_NNNN")
    rekey_parser.add_argument(
        "--blob-dir",
        type=Path,
        required=True,
        help="where the pin's file is kept, under its manifest or sha256 name; must be OUTSIDE "
        "this repo",
    )

    check_parser = sub.add_parser("check", help="re-fetch pinned documents and report drift")
    check_parser.set_defaults(handler=_cmd_check)
    check_parser.add_argument("--only", default=None, metavar="xr_src_NNNN")
    check_parser.add_argument(
        "--all",
        action="store_true",
        help="check every record on disk: also the superseded pins the default skips, and "
        "merged_into losers",
    )
    check_parser.add_argument(
        "--archives",
        action="store_true",
        help="re-verify every attached Wayback capture at its exact timestamp instead of "
        "re-fetching documents: 0 ok, or unchecked with a warning; 5 lost, 6 missing, 7 Wayback "
        "unreachable; never writes, needs no key",
    )
    check_parser.add_argument(
        "--stop-on-429",
        action="store_true",
        help="with --archives: Wayback's first 429 ends the run instead of being waited out; the "
        'entries still pending are UNCHECKED, and the last line is "ENDED: 429 at xr_src_NNNN"',
    )
    check_parser.add_argument("--json", action="store_true")
    check_parser.add_argument(
        "--acknowledged",
        type=Path,
        default=None,
        metavar="PATH",
        help="known findings, which print as KNOWN and leave the exit code out (default: "
        "acknowledged.json in --data-dir)",
    )

    search_parser = sub.add_parser("search", help="find a document's identifier by name or number")
    search_parser.set_defaults(handler=_cmd_search)
    search_parser.add_argument("fetcher", choices=fetchers.SEARCHABLE)
    search_parser.add_argument("query", help="case name, docket number, respondent or matter name")
    search_parser.add_argument(
        "--type",
        dest="doc_type",
        default=None,
        metavar="KIND",
        help="; ".join(f"{n}: {'|'.join(fetchers.search_types(n))}" for n in fetchers.SEARCHABLE),
    )
    search_parser.add_argument("--json", action="store_true")

    blobs = sub.add_parser(
        "blobs",
        help="write each pinned document, verified against its sha256, to a consuming project",
    )
    blobs.set_defaults(handler=_cmd_blobs)
    blobs.add_argument(
        "--out",
        type=Path,
        required=True,
        metavar="DIR",
        help="the consuming project's pins directory; must be OUTSIDE this repo",
    )
    blobs.add_argument(
        "--only", nargs="+", type=_src_id_arg, metavar="XR_ID", help="default: every pin"
    )

    ledger = sub.add_parser("ledger", help="emit entries for the New Gray ledgers")
    ledger.set_defaults(handler=_cmd_ledger)
    ledger.add_argument(
        "--format",
        choices=("md", "manifest", "record"),
        default="md",
        help="md: ledger entries; manifest: sha256sum lines for the pins whose bytes can be "
        "checked; record: every pin's sha256, id, fetch time and drift key",
    )
    ledger.add_argument(
        "--since",
        type=date.fromisoformat,
        default=None,
        help="only pins fetched on/after YYYY-MM-DD",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    fetch: FetchFn = default_fetch,
    archive_fn: ArchiveFn = archive,
    sleep_fn: SleepFn = time.sleep,
) -> int:
    args = _build_parser().parse_args(argv)
    return args.handler(args, fetch, archive_fn, sleep_fn)


if __name__ == "__main__":
    # `python -m registers_crosswalk.pin` runs this file as `__main__`, a second copy of the module
    # beside the `registers_crosswalk.pin` that every fetcher imports MissingKey from. An `except
    # MissingKey` in this copy names a different class and never matches, so under -m a missing key
    # was a traceback and exit 1 that ended the run at the first keyed pin, where `main()` reports
    # it: one line and exit 2 from `search` and `add`, a KEY_MISSING row from `check` (exit 2) and
    # from `blobs` (exit 1). Hand off to the imported module, so the CLI runs what the tests run.
    from registers_crosswalk.pin import main as _main

    sys.exit(_main())

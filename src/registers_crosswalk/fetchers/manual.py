"""Manual — a document with no API behind it: an fec.gov statement, a case page, an NCSL table.

The caller supplies everything, including the grade, because nothing here can infer it: a press
statement on an agency's own site is not the same kind of evidence as a third-party table, and only
the person pinning it knows which they have.

HTML pinned this way is NOISY. Its drift key is the raw hash, so a nav change, a cookie banner or a
rotating build id reads as drift. That is the honest answer for a page with no version axis — but
if the document also exists as a PDF, or in eCFR/GovInfo/the Federal Register, pin it there instead
and get a stable hash. A page whose bytes change on every request cannot hold this pin at all;
`wayback` pins one capture of it instead.

A pinned HTML page whose markup churns while its text holds can be rekeyed, offline, to
`text_and_links` (`pin rekey`): the sha256 of its visible text and the targets of its links, read
from the pinned file. Its artifact keeps the byte hash, so the pin stays in the manifest and in
`pin blobs`. Observed on the archives.gov and Ethics Committee pages, whose bytes changed every
week from 2026-11-30 to 2026-12-28 while a read on 2026-12-29 gave the pinned text and links.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Mapping
from datetime import date
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from ..models import Credibility, Grade, Reliability
from ..pin import FetchFn, PinSpec, default_fetch, sha256_hex

NAME = "manual"
HELP = "any other document; the caller supplies the metadata and the grade"
DRIFT_KEY = "sha256"
# True by a different route than the API fetchers: there is no field mapping here to get wrong.
# A human typed every field, so no silent parse error can be hiding in the record, which is
# exactly what `fetcher_verified` is asking about. Marking it False would file every hand-entered
# record under "unverified fetcher" and bury the one case that matters (courtlistener). Note this
# says nothing about whether the human typed the RIGHT thing — no flag can carry that.
VERIFIED = True
VERIFIED_AT = date(2026, 9, 17)


def spec(
    *,
    url: str,
    citation: str,
    title: str,
    publisher: str | None = None,
    point_in_time: date | None = None,
    published_at: date | None = None,
    reliability: Reliability = "B",
    credibility: Credibility = 2,
) -> PinSpec:
    return PinSpec(
        fetcher=NAME,
        canonical_url=url,
        citation=citation,
        title=title,
        publisher=publisher,
        point_in_time=point_in_time,
        published_at=published_at,
        grade=Grade(reliability=reliability, credibility=credibility),
        drift_key=DRIFT_KEY,
        fetcher_verified=VERIFIED,
        verified_at=VERIFIED_AT,
        drift_value=sha256_hex,
    )


def drift_value(body: bytes) -> str:
    return sha256_hex(body)


# ------------------------------------------------------------------ the text-and-links drift key

# Elements whose contents are not visible text. Comments are dropped too, by the parser.
_HIDDEN = frozenset({"script", "style", "noscript", "template", "svg"})
# Elements that start or end a line of text.
_BLOCKS = frozenset(
    {
        "address", "article", "aside", "blockquote", "body", "br", "caption", "dd", "details",
        "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
        "h4", "h5", "h6", "head", "header", "hr", "html", "li", "main", "nav", "ol", "option",
        "p", "pre", "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead",
        "title", "tr", "ul",
    }
)  # fmt: skip
_WS = re.compile(r"\s+")
_CHARSET = re.compile(rb'(?i)charset=["\']?([A-Za-z0-9_-]+)')
# A query string that only carries an asset version: every parameter v, ver or version, each
# with a plain token for its value. The theme's stylesheet on the Ethics Committee's pages moved
# from ?ver=db15ae06fc to ?ver=6ec1e1a6e6 between 2026-11-30 and 2026-12-29 with nothing else on
# the page changed.
_VERSION_KEYS = frozenset({"v", "ver", "version"})
_TOKEN = re.compile(r"[A-Za-z0-9._-]+")


class _TextAndLinks(HTMLParser):
    """One pass over a page: its visible lines, and the href of every <a>, in document order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.links: list[str] = []
        self._buf: list[str] = []
        self._hidden = 0

    def _flush(self) -> None:
        line = _WS.sub(" ", "".join(self._buf)).strip()
        if line:
            self.lines.append(line)
        self._buf = []

    def _link(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        for name, value in attrs:
            if name == "href" and value is not None:
                self.links.append(_without_version(value.strip()))
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._link(tag, attrs)
        if tag in _HIDDEN:
            self._hidden += 1
        elif tag in _BLOCKS:
            self._flush()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._link(tag, attrs)
        if tag in _BLOCKS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BLOCKS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self._buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _version_only(query: str) -> bool:
    pairs = parse_qsl(query, keep_blank_values=True)
    return bool(pairs) and all(
        k.lower() in _VERSION_KEYS and _TOKEN.fullmatch(v) is not None for k, v in pairs
    )


def _without_version(href: str) -> str:
    """`href` with a query that only carries an asset version left out; any other query stays."""
    p = urlsplit(href)
    if p.query and _version_only(p.query):
        return urlunsplit((p.scheme, p.netloc, p.path, "", p.fragment))
    return href


def _charset(body: bytes) -> str:
    """The charset the page's first 4 KB declares, else UTF-8."""
    m = _CHARSET.search(body[:4096])
    name = m.group(1).decode("ascii").lower() if m else "utf-8"
    try:
        b"".decode(name)
    except LookupError:
        name = "utf-8"
    return name


def text_and_links_of(body: bytes) -> tuple[list[str], list[str]]:
    """A page's visible lines and its links' targets, as `text_and_links` hashes them.

    Visible text: the contents of script, style, noscript, template and svg dropped, and comments;
    character references decoded; a line break at every block-level boundary; whitespace inside a
    line collapsed to one space; empty lines dropped. Links: the href of every <a>, in document
    order, outer whitespace stripped, a query that only carries an asset version left out. The
    page is decoded in the charset its first 4 KB declares, else UTF-8, with replacement.
    """
    parser = _TextAndLinks()
    parser.feed(body.decode(_charset(body), "replace"))
    parser.close()
    return parser.lines, parser.links


def text_and_links(body: bytes) -> str:
    """The `text_and_links` drift value: the sha256 of the page's visible lines and its links'
    targets, as one JSON object `{"text": [...], "links": [...]}` with no spaces, UTF-8."""
    lines, links = text_and_links_of(body)
    blob = json.dumps({"text": lines, "links": links}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# The drift keys a record of this fetcher may carry besides DRIFT_KEY, and how each is read.
DRIFT_VALUES = {"text_and_links": text_and_links}


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", required=True)
    parser.add_argument("--citation", required=True, help="as the document cites itself")
    parser.add_argument("--title", required=True)
    parser.add_argument("--publisher", default=None)
    parser.add_argument("--point-in-time", type=date.fromisoformat, default=None)
    parser.add_argument("--published-at", type=date.fromisoformat, default=None)
    parser.add_argument("--reliability", default="B", choices=tuple("ABCDEF"))
    parser.add_argument("--credibility", type=int, default=2, choices=(1, 2, 3, 4, 5, 6))


def spec_from_args(
    args: argparse.Namespace,
    *,
    fetch: FetchFn = default_fetch,
    env: Mapping[str, str] | None = None,
) -> PinSpec:
    del fetch  # nothing to look up; the caller already knows everything
    return spec(
        url=args.url,
        citation=args.citation,
        title=args.title,
        publisher=args.publisher,
        point_in_time=args.point_in_time,
        published_at=args.published_at,
        reliability=args.reliability,
        credibility=args.credibility,
    )

"""U.S. Code (OLRC prelim) — a section as currently published at uscode.house.gov.

The section page carries two dates, and they answer different questions.

"Text contains those laws in effect on {Month D, YYYY}" is the document's own claim about itself,
so it is `point_in_time` and part of the title. It is NOT the drift signal. Observed 2026-09-18,
that date is site-wide rather than per-section: 52 U.S.C. § 30116 and 1 U.S.C. § 1 both stated
"laws in effect on September 17, 2026", while the latest OLRC release point affecting title 52 was
Public Law 119-73 (2026-01-23) and the latest affecting title 1 was Public Law 119-103
(2026-09-02). It follows OLRC's publishing schedule, so keying drift to it reported a change for
sections nobody had touched — the exact failure the key was chosen to avoid.

`drift_key = "last_amended"` is the latest date in the section's SOURCE CREDIT: the parenthetical
after the text listing the enacting law and every law that has amended the section. That date moves
only when a law amends this section. Markup churn is ignored, and the hash is still recorded in the
artifact — it just isn't the signal.

Scoped to the credit element on purpose. Notes below the text cite later laws that did NOT amend
the section (effective-date notes, termination provisions); on 2026-09-18 the 1 U.S.C. § 1 page
carried 35 dates later than its credit's own latest. A date-shaped token whose month form this
parser does not know is an ERROR, not a dropped date: dropping one would lower the latest date and
hide the amendment it belongs to. Markup observed that day, on both pages:
exactly one `<p class="source-credit">` per section page, with `<a>` and `<statuteAtLarge>` nested
inside and no nested `<p>`. Pre-1957 laws are cited as chapters ("July 30, 1947, ch. 388") and carry
no Pub. L. number, so the parser keys on dates, in the Bluebook month forms the credit uses.

What this key misses: an editorial change to the text or the notes that adds no law to the source
credit. The archive copy is what holds the pinned text, which is why REQUIRES_ARCHIVE is set.

Verification status: verified live 2026-09-19 (UTC). A scratch
`add uscode --title 52 --section 30116 --archive` outside the repo minted a record through this
code path: `point_in_time` 2026-09-18 from the page's own currency sentence, `drift_value`
2014-12-16 from the source credit's latest date, archived through the Wayback Machine's keyed SPN2
job interface. Every field spec() maps was checked against the capture the run read. Any further
edit to spec() or its parsing resets this to False — see the convention in docs/operations.md.

The fallback to the OLRC's temporary address reset it. A live `check` read § 30111 through it on
2026-10-19 (UTC), after its pinned address served "Page Not Found - US Code" as a 200. Reading the
fallback on an HTTP 5xx as well was a further edit, and a live `check` on 2026-10-20 (UTC) read
§§ 30116, 30118 and 30106 through it after their pinned addresses answered 500. All four read their
pins' values. spec() and the mint path were not changed and could not be re-run while the pinned
addresses were down.

From 2026-10-26 every pinned address answered HTTP 404, which `check` took as the answer, so the
temporary address went unread for nine weeks. The fallback moved to the undated address
(`FALLBACK`), and `check` reads it after a 404 or a 410 as well. That edit reset VERIFIED again.
A live `check` on 2026-12-30 (UTC) read §§ 30116, 30118, 30111 and 30106 through it after each
pinned address answered 404, and all four read their pins' values. spec() and the mint path were
not changed.

For a citation that must be byte-stable, pin the signed annual edition through the `govinfo`
fetcher instead (`USCODE-{year}-title{t}`).
"""

from __future__ import annotations

import argparse
import html
import re
from collections.abc import Mapping
from datetime import date, datetime

from ..models import Grade
from ..pin import FetchFn, PinSpec, default_fetch

NAME = "uscode"
HELP = "a U.S. Code section (OLRC prelim, uscode.house.gov)"
DRIFT_KEY = "last_amended"
# Exercised against the live page on 2026-09-19 (UTC) through the current code path: a scratch
# `add uscode --title 52 --section 30116 --archive` outside the repo, which read the currency
# sentence "laws in effect on September 18, 2026" and the § 30116 source credit ending
# Dec. 16, 2014. The committed xr_src_0005 carries the same drift_value. Any further edit to spec()
# or its parsing resets this to False — see the convention in docs/operations.md. The fallback to
# the OLRC's temporary address was such an edit, and reading it on a 5xx another; a live `check`
# through it on 2026-10-20 (UTC) verified it again. Moving the fallback to the undated address
# below, and reading it on a 404 or a 410, was a third edit; the live `check` of the four pins
# through it on 2026-12-30 (UTC) is the run dated here.
VERIFIED = True
VERIFIED_AT = date(2026, 12, 30)
# The canonical URL has no version axis: it serves whatever OLRC currently publishes. Once the
# section is amended, nothing can reproduce the pinned text except the archive copy, so a pin
# without one is refused rather than written and regretted.
REQUIRES_ARCHIVE = True
PUBLISHER = "Office of the Law Revision Counsel"
VIEW = "https://uscode.house.gov/view.xhtml"

_CURRENCY = re.compile(rb"laws in effect on\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})")
# The source credit is one <p class="source-credit"> holding the whole parenthetical. Observed
# 2026-09-18 on 52 U.S.C. 30116 and 1 U.S.C. 1: exactly one such element per section page, with
# <a> and <statuteAtLarge> nested inside it but no nested <p>, so a non-greedy match to </p> takes
# the element whole.
_SOURCE_CREDIT = re.compile(rb'<p[^>]*class="source-credit"[^>]*>(.*?)</p>', re.S)
_TAG = re.compile(rb"<[^>]+>")
# Bluebook month forms, as the credit writes them. "May", "June" and "July" are never abbreviated.
_MONTHS = {
    "Jan.": 1, "Feb.": 2, "Mar.": 3, "Apr.": 4, "May": 5, "June": 6,
    "July": 7, "Aug.": 8, "Sept.": 9, "Sep.": 9, "Oct.": 10, "Nov.": 11, "Dec.": 12,
}  # fmt: skip
# "Sept." is the Bluebook form and what the credits observed on 2026-09-18 use; "Sep." is accepted
# because it costs nothing and an unrecognised month is now an error rather than a silent skip.
# Sept. must precede Sep. only for readability — the alternation backtracks correctly either way.
_CREDIT_DATE = re.compile(
    r"\b(Jan\.|Feb\.|Mar\.|Apr\.|May|June|July|Aug\.|Sept\.|Sep\.|Oct\.|Nov\.|Dec\.)"
    r"\s+(\d{1,2}),\s+(\d{4})"
)
# Anything SHAPED like a credit date, whatever the month form. What _CREDIT_DATE parses must
# account for every one of these; a leftover is a month spelling this parser does not know, and
# silently dropping it would lower the maximum and hide an amendment.
_DATE_SHAPED = re.compile(r"\b([A-Z][a-zA-Z]{1,4}\.?)\s+(\d{1,2}),\s+(\d{4})")
# A section page heads its text with one <h3 class="section-head">, as both pages read on
# 2026-09-18 do. Since 2026-10-04 the pinned addresses have answered 200 with House's "Under
# Maintenance" page (14,617 bytes against § 30116's 195,752), which has none.
_SECTION_HEAD = re.compile(rb'<h3[^>]*\bclass="section-head"')
# Where a pinned section is read while its own address is down. Observed 2026-10-19 (UTC): the
# site's browse page said it "is currently operating in a temporary format" and served each
# section at /us/usc/119-118/t{title}/s{section}/, a path dated by its release point. By
# 2026-12-28 the site was current through Pub. L. 119-162, and the undated form of the same path,
# read that day for § 30116, served the section with its latest credit date 2014-12-16, the pin's
# own value. So the fallback is the undated address, which doesn't go stale at the next release
# point. A 404 there is FETCH_FAILED like any other.
FALLBACK = "https://uscode.house.gov/us/usc/t{title}/s{section}/"
_GRANULE = re.compile(r"[?&]req=granuleid:USC-prelim-title(\w+)-section([^&]+)")
# The page's claim about its own currency: "laws in effect on September 17, 2026" on a pinned
# page, "laws in effect through Public Law 119-120 (October 7, 2026)" on a temporary one.
_STATED = re.compile(rb"laws in effect (?:on|through)\s[^<]*")


def section_url(title: int | str, section: str) -> str:
    return f"{VIEW}?req=granuleid:USC-prelim-title{title}-section{section}&num=0&edition=prelim"


def currency_date(body: bytes) -> datetime:
    """The "laws in effect on" date the page states. Raises if the page doesn't state one."""
    m = _CURRENCY.search(body)
    if m is None:
        raise ValueError("no 'laws in effect on' currency date found in the page")
    text = re.sub(rb"\s+", b" ", m.group(1)).decode("utf-8")
    return datetime.strptime(text, "%B %d, %Y")


def source_credit(body: bytes) -> str:
    """The section's source credit as plain text. Raises if the page doesn't carry one."""
    m = _SOURCE_CREDIT.search(body)
    if m is None:
        raise ValueError("no source-credit element found in the page")
    text = html.unescape(_TAG.sub(b" ", m.group(1)).decode("utf-8"))
    return re.sub(r"\s+", " ", text).strip()


def last_amended(body: bytes) -> date:
    """The latest date in the section's source credit.

    Scoped to that element on purpose. Notes below the text cite later laws that did NOT amend the
    section — effective-date notes, termination provisions — and 1 U.S.C. 1 carried 35 such dates
    on 2026-09-18, every one of them later than its credit's own latest.
    """
    credit = source_credit(body)
    parsed = list(_CREDIT_DATE.finditer(credit))
    shaped = list(_DATE_SHAPED.finditer(credit))
    if len(shaped) > len(parsed):
        spans = {m.span() for m in parsed}
        token = next(m.group(0) for m in shaped if m.span() not in spans)
        raise ValueError(
            f"unreadable date in the source credit: {token!r}. Its month form is not one this "
            "parser knows, and dropping it would lower the latest date and hide an amendment."
        )
    dates = [date(int(m[3]), _MONTHS[m[1]], int(m[2])) for m in parsed]
    if not dates:
        raise ValueError(f"no dates found in the source credit: {credit[:120]!r}")
    return max(dates)


def drift_value(body: bytes) -> str:
    return last_amended(body).isoformat()


def not_the_document(body: bytes) -> str | None:
    """Why `body` is not a section page at all, or None when it is one.

    Asked by `check` before the parse, so a page that never loaded is not reported as a section
    that lost its source credit. Neither `spec()` nor the drift parse calls it.
    """
    if _SECTION_HEAD.search(body) is None:
        return "no section heading"
    return None


def fallback_url(url: str) -> str | None:
    """The undated address of a pinned section, which `check` reads when the pinned address
    answers HTTP 5xx, 404 or 410, or serves something that is not the section. None for any URL
    that is not one."""
    m = _GRANULE.search(url)
    return None if m is None else FALLBACK.format(title=m.group(1), section=m.group(2))


def stated_currency(body: bytes) -> str | None:
    """The page's own currency sentence, for a report line, or None when it states none."""
    m = _STATED.search(body)
    if m is None:
        return None
    return " ".join(html.unescape(m.group(0).decode("utf-8")).split()).rstrip(".")


def spec(*, title: int | str, section: str, fetch: FetchFn = default_fetch) -> PinSpec:
    url = section_url(title, section)
    # The currency date is only knowable from the page itself, so spec() reads it. pin() fetches
    # again for the bytes it hashes; two reads of a public HTML page is the cheap way to keep the
    # metadata call on the same injectable fetch as everything else.
    body, _ = fetch(url, None)
    as_of = currency_date(body).date()
    citation = f"{title} U.S.C. § {section}"
    return PinSpec(
        fetcher=NAME,
        canonical_url=url,
        citation=citation,
        title=f"{citation} (prelim, laws in effect on {as_of.isoformat()})",
        publisher=PUBLISHER,
        point_in_time=as_of,
        grade=Grade(reliability="A", credibility=1),
        drift_key=DRIFT_KEY,
        fetcher_verified=VERIFIED,
        verified_at=VERIFIED_AT,
        drift_value=drift_value,
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--title", required=True, help="U.S.C. title number, e.g. 52")
    parser.add_argument("--section", required=True, help="section number, e.g. 30116")


def spec_from_args(
    args: argparse.Namespace,
    *,
    fetch: FetchFn = default_fetch,
    env: Mapping[str, str] | None = None,
) -> PinSpec:
    return spec(title=args.title, section=args.section, fetch=fetch)

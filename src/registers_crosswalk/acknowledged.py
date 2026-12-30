"""Known findings: data/acknowledged.json, the findings a reader has seen and accepted for a while.

A check's finding that an entry matches still prints, keeps its status and stays in `--json`, with
`acknowledged: {since, until, note}` beside it, and the run's exit code leaves it out. So a pin that
has answered 401 for weeks keeps showing on the status page, and the run goes red only on a new
finding, a changed one or an expired entry.

An entry matches a report on four things: the pin, the check (`drift` or `archives`), the status
as that check names it, and `value_seen`, the value the check got, each computed by one function
here. A changed value is a new finding. So is any finding on the day after its entry's `expires`.
An entry that matched nothing prints `ACK UNUSED`, and leaves the exit code alone.

The file is a JSON list at the top of data/, which no loader of nodes or sources reads. Each entry
lands as its own commit, so every silenced finding has a diff and a person's OK behind it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import ValidationError, model_validator

from .models import KnownFinding, XrModel
from .pin import ArchiveReport, DriftReport

FILE_NAME = "acknowledged.json"
# Each entry runs at most this long, so nothing is silenced for good by an entry forgotten.
MAX_DAYS = 90

Check = Literal["drift", "archives"]
# The statuses each check can report as a finding, in its own names.
STATUSES: dict[str, tuple[str, ...]] = {
    "drift": ("drift", "amended", "error", "key_missing", "fetch_failed"),
    "archives": ("lost", "missing", "unchecked"),
}


class Acknowledgement(XrModel):
    xr_id: str
    check: Check
    status: str
    value_seen: str
    acknowledged: date
    expires: date
    note: str

    @model_validator(mode="after")
    def _check(self) -> Acknowledgement:
        if self.status not in STATUSES[self.check]:
            raise ValueError(
                f"{self.xr_id}: {self.check} reports no status {self.status!r} "
                f"(it reports {', '.join(STATUSES[self.check])})"
            )
        if self.expires < self.acknowledged:
            raise ValueError(
                f"{self.xr_id}: expires {self.expires} is before acknowledged {self.acknowledged}"
            )
        if (self.expires - self.acknowledged).days > MAX_DAYS:
            raise ValueError(
                f"{self.xr_id}: expires {self.expires} is more than {MAX_DAYS} days after "
                f"acknowledged {self.acknowledged}"
            )
        if not self.value_seen.strip() or not self.note.strip():
            raise ValueError(f"{self.xr_id}: value_seen and note must not be empty")
        return self

    def known(self) -> KnownFinding:
        return KnownFinding(since=self.acknowledged, until=self.expires, note=self.note)

    def unused_line(self) -> str:
        return f"ACK UNUSED {self.xr_id} ({self.status} {self.value_seen})"


def load(path: Path, known_ids: Iterable[str]) -> list[Acknowledgement]:
    """The entries in `path`, every one checked. No file means no entries. Raises ValueError on an
    unknown pin, an unknown check or status, an expiry before its date or more than MAX_DAYS
    after it, and two entries for the same pin, check and status."""
    if not path.is_file():
        return []
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: not JSON ({exc})") from None
    if not isinstance(items, list):
        raise ValueError(f"{path}: must hold a JSON list")
    ids = set(known_ids)
    entries, seen = [], set()
    for n, item in enumerate(items, 1):
        try:
            entry = Acknowledgement.model_validate(item)
        except ValidationError as exc:
            raise ValueError(f"{path}: entry {n}: {exc}") from None
        if entry.xr_id not in ids:
            raise ValueError(f"{path}: entry {n}: unknown source {entry.xr_id!r}")
        key = (entry.xr_id, entry.check, entry.status)
        if key in seen:
            raise ValueError(
                f"{path}: entry {n}: a second entry for {entry.xr_id} {entry.check} {entry.status}"
            )
        seen.add(key)
        entries.append(entry)
    return entries


_HTTP = re.compile(r"HTTP Error (\d{3})")
# A request that never got an answer in time. WinError 10060 is Windows' failed connect, "the
# connected party did not properly respond after a period of time", which Oregon's host gave this
# machine on 2026-12-29 while GitHub's runners read `<urlopen error timed out>`.
_TIMED_OUT = ("timed out", "WinError 10060", "TimeoutError")
_AMENDED = re.compile(r"latest substantive amendment (\d{4}-\d{2}-\d{2})")


def drift_value_seen(report: DriftReport) -> str:
    """What the drift check got, in the short form an entry names.

    DRIFT: the value it read. AMENDED: the latest amendment's date, so a later amendment is a new
    finding. FETCH_FAILED: `HTTP <code>` (the last answer, after a fallback), `timed out`, `not
    the document`, or the exception's class name. ERROR: the exception's class name. KEY_MISSING:
    its detail, which names the variable.
    """
    detail = report.detail or ""
    if report.status == "drift":
        return report.actual or ""
    if report.status == "amended":
        m = _AMENDED.search(detail)
        return m.group(1) if m else report.actual or ""
    if report.status == "fetch_failed":
        codes = _HTTP.findall(detail)
        if codes:
            return f"HTTP {codes[-1]}"
        if any(mark in detail for mark in _TIMED_OUT):
            return "timed out"
        if "not the document" in detail:
            return "not the document"
        return detail.split(":", 1)[0].strip()
    if report.status == "error":
        return detail.split(":", 1)[0].strip()
    return detail


def archive_value_seen(report: ArchiveReport) -> str:
    """The reason class of an archive verdict: `mismatch` (LOST), `not_served` (MISSING), and for
    UNCHECKED `budget`, `429`, `unreachable`, `listing`, `unreadable` or `not_served`."""
    if report.status == "lost":
        return "mismatch"
    if report.status == "missing":
        return "not_served"
    detail = report.detail
    if "budget" in detail:
        return "budget"
    if "429 at" in detail:
        return "429"
    if not report.samples or all(s.status == "unreachable" for s in report.samples):
        return "unreachable"
    if "CDX listing" in detail:
        return "listing"
    if any(s.status == "unreadable" for s in report.samples):
        return "unreadable"
    return "not_served"


def match(
    entries: Sequence[Acknowledgement],
    check: Check,
    xr_id: str,
    status: str,
    value_seen: str,
    today: date,
) -> Acknowledgement | None:
    """The entry that names this finding and has not expired on `today`, or None."""
    for entry in entries:
        if (entry.check, entry.xr_id, entry.status, entry.value_seen) == (
            check,
            xr_id,
            status,
            value_seen,
        ) and today <= entry.expires:
            return entry
    return None


def apply_drift(
    reports: Sequence[DriftReport], entries: Sequence[Acknowledgement], today: date
) -> tuple[list[DriftReport], list[Acknowledgement]]:
    """The reports, a matched finding carrying its `acknowledged`, and the drift entries for the
    run's pins that matched nothing."""
    out, used = [], set()
    for report in reports:
        entry = None
        if report.status in STATUSES["drift"]:
            seen = drift_value_seen(report)
            entry = match(entries, "drift", report.xr_id, report.status, seen, today)
        if entry is not None:
            used.add(id(entry))
            report = report.model_copy(update={"acknowledged": entry.known()})
        out.append(report)
    ran = {r.xr_id for r in reports}
    unused = [e for e in entries if e.check == "drift" and e.xr_id in ran and id(e) not in used]
    return out, unused


def apply_archives(
    reports: Sequence[ArchiveReport], entries: Sequence[Acknowledgement], today: date
) -> tuple[list[ArchiveReport], list[Acknowledgement]]:
    """As `apply_drift`, for the archive check's reports."""
    out, used = [], set()
    for report in reports:
        entry = None
        if report.status in STATUSES["archives"]:
            seen = archive_value_seen(report)
            entry = match(entries, "archives", report.xr_id, report.status, seen, today)
        if entry is not None:
            used.add(id(entry))
            report = report.model_copy(update={"acknowledged": entry.known()})
        out.append(report)
    ran = {r.xr_id for r in reports}
    unused = [e for e in entries if e.check == "archives" and e.xr_id in ran and id(e) not in used]
    return out, unused


def unused_against(
    entries: Sequence[Acknowledgement],
    check: Check,
    reports: Iterable[DriftReport | ArchiveReport],
) -> list[Acknowledgement]:
    """The `check` entries no report carries as known, for the pins the reports cover: what a page
    built from a run's JSON shows as ACK UNUSED."""
    reports = list(reports)
    ran = {r.xr_id for r in reports}
    held = {(r.xr_id, r.status) for r in reports if r.acknowledged is not None}
    return [
        e
        for e in entries
        if e.check == check and e.xr_id in ran and (e.xr_id, e.status) not in held
    ]

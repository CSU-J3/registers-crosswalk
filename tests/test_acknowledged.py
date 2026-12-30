"""Known findings: data/acknowledged.json, matched on pin, check, status and value seen, with an
expiry; a matched finding still prints, as KNOWN, and leaves the exit code out."""

import json
import re
import urllib.error
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from registers_crosswalk import acknowledged, registry, validate
from registers_crosswalk import pin as pinmod
from registers_crosswalk.acknowledged import (
    Acknowledgement,
    archive_value_seen,
    drift_value_seen,
    load,
    match,
)
from registers_crosswalk.models import ArchiveCopy
from registers_crosswalk.pin import ArchiveReport, ArchiveSample, DriftReport, main, sha256_hex
from registers_crosswalk.registry import Crosswalk
from registers_crosswalk.status import ACK_UNUSED, render_html

TODAY = date(2026, 12, 29)
BODY = b"%PDF-1.4 a document"
URL = "https://www.fec.gov/files/legal/aos/2023-01/2023-01.pdf"


def _entry(**over):
    base = {
        "xr_id": "xr_src_0001",
        "check": "drift",
        "status": "fetch_failed",
        "value_seen": "HTTP 401",
        "acknowledged": "2026-12-29",
        "expires": "2027-03-29",
        "note": "the results API answers 401",
    }
    base.update(over)
    return base


def _write(path: Path, entries) -> Path:
    path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return path


# ------------------------------------------------------------------------------------ the file


def test_no_file_means_no_entries(tmp_path):
    assert load(tmp_path / "acknowledged.json", []) == []


def test_an_entry_loads_with_its_dates(tmp_path):
    [entry] = load(_write(tmp_path / "a.json", [_entry()]), ["xr_src_0001"])
    assert (entry.acknowledged, entry.expires) == (date(2026, 12, 29), date(2027, 3, 29))
    assert entry.unused_line() == "ACK UNUSED xr_src_0001 (fetch_failed HTTP 401)"


@pytest.mark.parametrize(
    ("over", "says"),
    [
        ({"xr_id": "xr_src_0009"}, "unknown source 'xr_src_0009'"),
        ({"check": "weekly"}, "check"),
        ({"status": "lost"}, "drift reports no status 'lost'"),
        ({"check": "archives", "status": "drift"}, "archives reports no status 'drift'"),
        ({"expires": "2026-12-28"}, "is before acknowledged"),
        ({"expires": "2027-03-30"}, "more than 90 days after"),
        ({"note": " "}, "must not be empty"),
        ({"extra": 1}, "extra"),
    ],
)
def test_validate_refuses_an_entry(tmp_path, over, says):
    with pytest.raises(ValueError, match=re.escape(says)):
        load(_write(tmp_path / "a.json", [_entry(**over)]), ["xr_src_0001"])


def test_ninety_days_is_the_longest_an_entry_runs(tmp_path):
    # 2026-12-29 to 2027-03-29 is 90 days to the day.
    assert load(_write(tmp_path / "a.json", [_entry()]), ["xr_src_0001"])


def test_validate_refuses_two_entries_for_one_pin_check_and_status(tmp_path):
    path = _write(tmp_path / "a.json", [_entry(), _entry(value_seen="HTTP 403")])
    with pytest.raises(ValueError, match="a second entry for xr_src_0001 drift fetch_failed"):
        load(path, ["xr_src_0001"])


@pytest.mark.parametrize(("text", "says"), [("{}", "must hold a JSON list"), ("[", "not JSON")])
def test_validate_refuses_a_file_that_is_not_a_list(tmp_path, text, says):
    (tmp_path / "a.json").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=says):
        load(tmp_path / "a.json", [])


def test_the_real_file_validates():
    xw = Crosswalk(registry.DATA_DIR)
    entries = load(registry.DATA_DIR / acknowledged.FILE_NAME, xw.sources)
    for entry in entries:
        assert (entry.expires - entry.acknowledged).days <= acknowledged.MAX_DAYS


def test_validate_main_refuses_a_bad_file(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    _pin(data)
    _write(data / "acknowledged.json", [_entry(expires="2027-06-01")])
    monkeypatch.setattr(registry, "DATA_DIR", data)
    monkeypatch.setattr(validate, "DATA_DIR", data)
    capsys.readouterr()
    assert validate.main() == 1
    assert "refused:" in capsys.readouterr().err
    _write(data / "acknowledged.json", [_entry()])
    assert validate.main() == 0
    assert "ok: 1 acknowledged finding(s)" in capsys.readouterr().out


# ------------------------------------------------------------------------------- value seen


def _drift(status, detail=None, actual=None):
    return DriftReport(
        xr_id="xr_src_0001",
        citation="X",
        status=status,
        drift_key="sha256",
        expected="a" * 64,
        actual=actual,
        detail=detail,
    )


@pytest.mark.parametrize(
    ("status", "detail", "actual", "seen"),
    [
        ("drift", None, "b" * 64, "b" * 64),
        ("amended", "amended since pin: latest substantive amendment 2026-11-02", "a" * 64,
         "2026-11-02"),
        ("fetch_failed", "HTTPError: HTTP Error 401: Unauthorized (retried once after 30s)", None,
         "HTTP 401"),
        ("fetch_failed", "the pinned address: HTTPError: HTTP Error 404: Not Found; the fallback "
         "address https://uscode.house.gov/us/usc/t52/s30116/: HTTPError: HTTP Error 503: x",
         None, "HTTP 503"),
        ("fetch_failed", "URLError: <urlopen error timed out> (retried once after 30s)", None,
         "timed out"),
        ("fetch_failed", "URLError: <urlopen error [WinError 10060] A connection attempt failed "
         "because the connected party did not properly respond after a period of time>", None,
         "timed out"),
        ("fetch_failed", "TimeoutError: read timed out", None, "timed out"),
        ("fetch_failed", 'served text/html "Under Maintenance" (14,617 bytes), not the document: '
         "no section heading", None, "not the document"),
        ("fetch_failed", "URLError: <urlopen error [Errno 11001] getaddrinfo failed>", None,
         "URLError"),
        ("error", "ValueError: no source-credit element found in the page", None, "ValueError"),
    ],
)  # fmt: skip
def test_drift_value_seen(status, detail, actual, seen):
    assert drift_value_seen(_drift(status, detail, actual)) == seen


def _archive(status, detail, samples=("not_served",)):
    return ArchiveReport(
        xr_id="xr_src_0001",
        citation="X",
        fetcher="manual",
        drift_key="sha256",
        expected="a" * 64,
        archive_url="https://web.archive.org/web/20260920190851/x",
        timestamp="20260920190851",
        status=status,
        detail=detail,
        samples=[ArchiveSample(status=s, detail=s) for s in samples],
    )


@pytest.mark.parametrize(
    ("status", "detail", "samples", "seen"),
    [
        ("lost", "the capture does not reproduce", ("mismatch",), "mismatch"),
        ("missing", "not served at ...", ("not_served", "not_served"), "not_served"),
        ("unchecked", "budget spent before round 2; its answers so far: not_served",
         ("not_served",), "budget"),
        ("unchecked", "429 at xr_src_0002; its answers so far: none", (), "429"),
        ("unchecked", "no answer in 4 sample(s); the last: timed out", ("unreachable",) * 4,
         "unreachable"),
        ("unchecked", "not served ..., and the CDX listing could not be read (HTTP 503)",
         ("not_served", "not_served"), "listing"),
        ("unchecked", "x, so whether it still holds the pin's text can't be told",
         ("unreadable",), "unreadable"),
        ("unchecked", "one answer in 4 sample(s) (not served); one is too few",
         ("not_served", "unreachable"), "not_served"),
    ],
)  # fmt: skip
def test_archive_value_seen(status, detail, samples, seen):
    assert archive_value_seen(_archive(status, detail, samples)) == seen


def _entries(**over):
    return [Acknowledgement.model_validate(_entry(**over))]


@pytest.mark.parametrize(
    ("field", "value"),
    [("xr_id", "xr_src_0002"), ("check", "archives"), ("status", "error"), ("seen", "HTTP 403")],
)
def test_a_miss_on_any_field_matches_nothing(field, value):
    args = {"check": "drift", "xr_id": "xr_src_0001", "status": "fetch_failed", "seen": "HTTP 401"}
    args[field] = value
    got = match(_entries(), args["check"], args["xr_id"], args["status"], args["seen"], TODAY)
    assert got is None
    assert match(_entries(), "drift", "xr_src_0001", "fetch_failed", "HTTP 401", TODAY)


def test_an_entry_matches_on_its_expiry_day_and_not_the_day_after():
    expires = date(2027, 3, 29)
    on_the_day = match(_entries(), "drift", "xr_src_0001", "fetch_failed", "HTTP 401", expires)
    assert on_the_day is not None
    after = expires + timedelta(days=1)
    assert match(_entries(), "drift", "xr_src_0001", "fetch_failed", "HTTP 401", after) is None


# ----------------------------------------------------------------------------- `pin check`


def _pin(data: Path, n=1):
    url = URL.replace("2023-01", f"2023-0{n}")
    argv = ["--data-dir", str(data), "add", "manual", "--url", url, "--citation", f"AO 2023-0{n}"]
    argv += ["--title", "Final Opinion"]
    assert main(argv, fetch=lambda u, h=None: (BODY, "application/pdf")) == 0


def _answers(by_n):
    """A fetch answering pin n's URL with `by_n[n]`: bytes, or an exception to raise."""

    def fetch(url, headers=None):
        n = int(re.search(r"2023-0(\d)\.pdf", url).group(1))
        answer = by_n[n]
        if isinstance(answer, BaseException):
            raise answer
        return answer, "application/pdf"

    return fetch


def _http(code, reason):
    return urllib.error.HTTPError(URL, code, reason, {}, None)


def _check(data, fetch, *extra, today=TODAY, monkeypatch):
    monkeypatch.setattr(pinmod, "_today", lambda: today)
    argv = ["--data-dir", str(data), "check", *extra]
    return main(argv, fetch=fetch, archive_fn=lambda *a, **k: None, sleep_fn=lambda _s: None)


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "data"
    _pin(d, 1)
    _pin(d, 2)
    return d


def test_a_known_fetch_failed_prints_known_and_counts_for_nothing(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry()])
    capsys.readouterr()
    fetch = _answers({1: _http(401, "Unauthorized"), 2: BODY})
    assert _check(data, fetch, monkeypatch=monkeypatch) == 0
    out = capsys.readouterr().out
    assert "FETCH_FAILED KNOWN xr_src_0001  AO 2023-01" in out
    assert "known since 2026-12-29, until 2027-03-29: the results API answers 401" in out
    assert "ACK UNUSED" not in out


def test_a_known_drift_beside_a_new_fetch_failed_exits_3(data, monkeypatch, capsys):
    seen = sha256_hex(b"%PDF-1.4 another")
    _write(data / "acknowledged.json", [_entry(status="drift", value_seen=seen)])
    fetch = _answers({1: b"%PDF-1.4 another", 2: _http(500, "Internal Server Error")})
    capsys.readouterr()
    assert _check(data, fetch, monkeypatch=monkeypatch) == 3
    out = capsys.readouterr().out
    assert "DRIFT unrecoverable (no archive) KNOWN xr_src_0001" in out
    assert "FETCH_FAILED xr_src_0002" in out


def test_a_known_fetch_failed_beside_a_new_drift_exits_1(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry()])
    fetch = _answers({1: _http(401, "Unauthorized"), 2: b"%PDF-1.4 another"})
    assert _check(data, fetch, monkeypatch=monkeypatch) == 1


def test_a_changed_value_is_a_new_finding_and_the_entry_is_unused(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry()])
    fetch = _answers({1: _http(403, "Forbidden"), 2: BODY})
    capsys.readouterr()
    assert _check(data, fetch, monkeypatch=monkeypatch) == 3
    out = capsys.readouterr().out
    assert "KNOWN" not in out
    assert out.splitlines()[-1] == "ACK UNUSED xr_src_0001 (fetch_failed HTTP 401)"


def test_an_expired_entry_matches_nothing(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry()])
    fetch = _answers({1: _http(401, "Unauthorized"), 2: BODY})
    capsys.readouterr()
    assert _check(data, fetch, today=date(2027, 3, 30), monkeypatch=monkeypatch) == 3
    assert "ACK UNUSED xr_src_0001 (fetch_failed HTTP 401)" in capsys.readouterr().out
    assert _check(data, fetch, today=date(2027, 3, 29), monkeypatch=monkeypatch) == 0


def test_a_known_failed_connect_on_windows_is_timed_out(data, monkeypatch, capsys):
    # As Oregon's host answered this machine on 2026-12-29, where GitHub's runners read
    # `<urlopen error timed out>`: the same finding, so one entry covers both.
    _write(data / "acknowledged.json", [_entry(value_seen="timed out")])
    failed = urllib.error.URLError(
        "[WinError 10060] A connection attempt failed because the connected party did not "
        "properly respond after a period of time"
    )
    assert _check(data, _answers({1: failed, 2: BODY}), monkeypatch=monkeypatch) == 0


def test_json_carries_the_known_finding_and_stdout_stays_json(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry(), _entry(xr_id="xr_src_0002", status="error",
                                                         value_seen="ValueError")])  # fmt: skip
    fetch = _answers({1: _http(401, "Unauthorized"), 2: BODY})
    capsys.readouterr()
    assert _check(data, fetch, "--json", monkeypatch=monkeypatch) == 0
    captured = capsys.readouterr()
    reports = json.loads(captured.out)
    assert reports[0]["acknowledged"] == {
        "since": "2026-12-29",
        "until": "2027-03-29",
        "note": "the results API answers 401",
    }
    assert reports[1]["acknowledged"] is None
    assert captured.err.strip() == "ACK UNUSED xr_src_0002 (error ValueError)"


def test_an_entry_for_a_pin_the_run_did_not_check_is_not_unused(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry()])
    capsys.readouterr()
    assert _check(data, _answers({2: BODY}), "--only", "xr_src_0002", monkeypatch=monkeypatch) == 0
    assert "ACK UNUSED" not in capsys.readouterr().out


def test_a_bad_file_ends_the_run_before_any_request(data, monkeypatch, capsys):
    _write(data / "acknowledged.json", [_entry(xr_id="xr_src_0009")])

    def never(url, headers=None):
        raise AssertionError("fetched with a bad acknowledged.json")

    capsys.readouterr()
    assert _check(data, never, monkeypatch=monkeypatch) == 1
    assert "unknown source 'xr_src_0009'" in capsys.readouterr().err


def test_acknowledged_reads_another_file(data, tmp_path, monkeypatch, capsys):
    other = _write(tmp_path / "elsewhere.json", [_entry()])
    fetch = _answers({1: _http(401, "Unauthorized"), 2: BODY})
    assert _check(data, fetch, monkeypatch=monkeypatch) == 3  # none in --data-dir
    assert _check(data, fetch, "--acknowledged", str(other), monkeypatch=monkeypatch) == 0


# ------------------------------------------------------------------- `pin check --archives`


def _archived_pins(data, timestamps):
    for n, ts in enumerate(timestamps, 1):
        url = URL.replace("2023-01", f"2023-0{n}")

        def attach(u, ts=ts, **_):
            return ArchiveCopy(service="wayback", url=f"https://web.archive.org/web/{ts}/{u}")

        argv = ["--data-dir", str(data), "add", "manual", "--url", url, "--citation"]
        argv += [f"AO 2023-0{n}", "--title", "Final Opinion", "--archive"]
        assert main(argv, fetch=lambda u, h=None: (BODY, "application/pdf"), archive_fn=attach) == 0


def _wayback(monkeypatch, answers):
    """Each timestamp answers "other" (served there with other bytes: a mismatch) or "ok"."""

    def fetch_capture(url, *, timeout=90):
        ts = re.search(r"/web/(\d{14})id_/", url).group(1)
        when = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        body = BODY if answers[ts] == "ok" else b"other bytes"
        return body, url, {"memento-datetime": when.strftime("%a, %d %b %Y %H:%M:%S GMT")}

    monkeypatch.setattr(pinmod, "_fetch_capture", fetch_capture)
    monkeypatch.setattr(pinmod, "_json_call", lambda *a, **k: [])


def test_a_known_lost_capture_prints_known_and_exits_0(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    _archived_pins(data, ["20260920190851", "20260921101010"])
    _write(data / "acknowledged.json",
           [_entry(check="archives", status="lost", value_seen="mismatch")])  # fmt: skip
    _wayback(monkeypatch, {"20260920190851": "other", "20260921101010": "ok"})
    capsys.readouterr()
    assert _check(data, None, "--archives", monkeypatch=monkeypatch) == 0
    out = capsys.readouterr().out
    assert "ARCHIVE-LOST KNOWN xr_src_0001" in out
    assert "known since 2026-12-29, until 2027-03-29" in out
    _write(data / "acknowledged.json", [])
    assert _check(data, None, "--archives", monkeypatch=monkeypatch) == 5


# --------------------------------------------------------------------------- the status page


def _page(data, reports, entries=()):
    return render_html(
        Crosswalk(data),
        reports,
        commit=None,
        generated_at=datetime(2026, 12, 29, 18, 0, tzinfo=UTC),
        acknowledged=list(entries),
    )


def _reports(data, **by_id):
    xw = Crosswalk(data)
    out = []
    for xr_id, source in sorted(xw.sources.items()):
        status, known = by_id.get(xr_id, ("ok", None))
        out.append(
            DriftReport(
                xr_id=xr_id,
                citation=source.citation,
                status=status,
                drift_key="sha256",
                expected=source.artifact.drift_value,
                archived=False,
                acknowledged=known,
            )
        )
    return out


def test_a_known_finding_keeps_its_pill_and_says_since_and_until_when(data):
    known = Acknowledgement.model_validate(_entry()).known()
    page = _page(data, _reports(data, xr_src_0001=("fetch_failed", known)))
    assert (
        '<span class="pill pill-grey">FETCH FAILED</span><br><span class="sub">known since '
        "2026-12-29, until 2027-03-29: the results API answers 401</span>"
    ) in page


def test_the_band_counts_known_findings_apart(data):
    known = Acknowledgement.model_validate(_entry()).known()
    page = _page(data, _reports(data, xr_src_0001=("fetch_failed", known)))
    assert (
        '<span class="dot dot-ok"></span>All pinned documents = 1:1, apart from 1 known finding'
    ) in page
    page = _page(
        data,
        _reports(data, xr_src_0001=("fetch_failed", known), xr_src_0002=("drift", None)),
    )
    assert (
        '<span class="dot dot-drift"></span>0 of 1 pinned documents = 1:1, apart from 1 known '
        "finding"
    ) in page


def test_an_unused_entry_shows_under_the_band(data):
    entries = [Acknowledgement.model_validate(_entry())]
    page = _page(data, _reports(data), entries)
    line = ACK_UNUSED.format(xr_id="xr_src_0001", status="fetch_failed", value_seen="HTTP 401")
    assert f'<section class="ack-unused"><p class="mono">{line}</p></section>' in page
    body = page.split("</style>", 1)[1]
    assert body.index('class="band"') < body.index('class="ack-unused"') < body.index("<table")
    # A build with no check's JSON has no reports to match, so it names no entry unused.
    assert '<section class="ack-unused">' not in _page(data, None, entries)

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import pytest

from registers_crosswalk import fetchers
from registers_crosswalk import pin as pinmod
from registers_crosswalk.models import ArchiveCopy, Source
from registers_crosswalk.pin import (
    ArchiveFailure,
    ExpectedDrift,
    main,
    save_blobs,
    sha256_hex,
    to_manifest_line,
    write_blob_manifest,
)
from registers_crosswalk.registry import Crosswalk

DATA = Path(__file__).resolve().parents[1] / "data"

ARCHIVED = ArchiveCopy(service="wayback", url="https://web.archive.org/web/1/x")


def _ok_archive(url, **_):
    return ARCHIVED


def _failing_archive(url, **_):
    return None  # archive() never raises; it returns None on any failure


BODY = b"%PDF-1.4 a document"
URL = "https://www.fec.gov/files/legal/aos/2023-01/2023-01.pdf"


def _fetch(body=BODY, media_type="application/pdf"):
    def fetch(url, headers=None):
        return body, media_type

    return fetch


def _add(
    tmp_path,
    url=URL,
    citation="FEC Advisory Opinion 2023-01",
    extra=(),
    fetch=None,
    archive_fn=_ok_archive,
):
    argv = [
        "--data-dir",
        str(tmp_path),
        "add",
        "manual",
        "--url",
        url,
        "--citation",
        citation,
        "--title",
        "Final Opinion",
        "--publisher",
        "Federal Election Commission",
        "--published-at",
        "2023-05-11",
        *extra,
    ]
    return main(argv, fetch=fetch or _fetch(), archive_fn=archive_fn)


def _sources(tmp_path):
    return sorted(p.name for p in (tmp_path / "sources").glob("*.json"))


def test_add_mints_sequential_ids(tmp_path, capsys):
    assert _add(tmp_path) == 0
    assert _add(tmp_path, url=URL.replace("2023-01", "2023-02"), citation="AO 2023-02") == 0
    assert _sources(tmp_path) == ["xr_src_0001.json", "xr_src_0002.json"]

    written = json.loads((tmp_path / "sources/xr_src_0001.json").read_text(encoding="utf-8"))
    assert written["xr_id"] == "xr_src_0001"
    assert written["kind"] == "source"
    assert written["canonical_url"] == URL
    assert written["artifact"]["sha256"] == sha256_hex(BODY)
    assert written["grade"] == {"reliability": "B", "credibility": 2}
    assert "xr_src_0001" in capsys.readouterr().out


def test_add_prints_the_ledger_entry(tmp_path, capsys):
    _add(tmp_path)
    out = capsys.readouterr().out
    # "Final Opinion" names no document on its own, so the citation is appended — the same
    # branch the Federal Register and courtlistener entries take.
    assert (
        "- **Federal Election Commission, 2023-05-11 (B2)** — "
        "Final Opinion, FEC Advisory Opinion 2023-01." in out
    )
    assert URL in out
    assert "Archive: pending" in out


def test_add_refuses_a_duplicate_url_at_the_same_point_in_time(tmp_path, capsys):
    assert _add(tmp_path) == 0
    assert _add(tmp_path) == 1
    assert "is already pinned as xr_src_0001" in capsys.readouterr().err
    assert _sources(tmp_path) == ["xr_src_0001.json"]


def test_add_records_citations_and_supersession(tmp_path):
    _add(tmp_path)
    assert (
        _add(
            tmp_path,
            url=URL.replace("2023-01", "2023-02"),
            citation="AO 2023-02",
            extra=[
                "--archive",
                "--cited-in",
                "vi:vi_conflict_0001",
                "--cited-in",
                "sovereign:SC-007",
                "--supersedes",
                "xr_src_0001",
            ],
        )
        == 0
    )
    written = json.loads((tmp_path / "sources/xr_src_0002.json").read_text(encoding="utf-8"))
    assert written["supersedes"] == "xr_src_0001"
    assert [c["local_id"] for c in written["cited_in"]] == ["vi_conflict_0001", "SC-007"]
    assert {c["ref_type"] for c in written["cited_in"]} == {"record_mention"}
    assert written["archives"][0]["url"] == ARCHIVED.url


def test_add_rejects_a_malformed_citation_ref(tmp_path):
    with pytest.raises(SystemExit):
        _add(tmp_path, extra=["--cited-in", "vi:not_a_conflict_id"])


def test_add_rejects_a_non_source_supersedes(tmp_path):
    with pytest.raises(SystemExit):
        _add(tmp_path, extra=["--supersedes", "xr_holder_0001"])


def test_add_refuses_a_blob_dir_inside_the_repo(tmp_path):
    with pytest.raises(ValueError, match="never stores document bytes"):
        _add(tmp_path, extra=["--blob-dir", "data"])


def test_check_exits_0_when_nothing_drifted(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch()) == 0
    assert "OK" in capsys.readouterr().out


def test_check_exits_1_on_drift(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch(body=b"%PDF-1.4 changed")) == 1
    out = capsys.readouterr().out
    assert "DRIFT" in out
    assert sha256_hex(b"%PDF-1.4 changed") in out


def _move_govinfo_pin_to_the_api_host(tmp_path, xr_id="xr_src_0001"):
    """govinfo stores its key-free content URL, which `check` re-fetches without a key. A URL on
    the API host is the one place a key is still needed, so these tests put the pin there to
    reach the KEY_MISSING path."""
    path = tmp_path / "sources" / f"{xr_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["canonical_url"] = "https://api.govinfo.gov/packages/P/granules/P/pdf"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def test_check_exits_2_when_a_key_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GOVINFO_API_KEY", raising=False)
    argv = [
        "--data-dir",
        str(tmp_path),
        "add",
        "govinfo",
        "--package",
        "USCODE-2023-title52",
    ]
    monkeypatch.setenv("GOVINFO_API_KEY", "SECRET")
    summary = {
        "title": "United States Code, 2023 Edition, Title 52",
        "dateIssued": "2024-01-08",
        "download": {"pdfLink": "https://www.govinfo.gov/content/pkg/X/pdf/x.pdf"},
    }

    def fetch(url, headers=None):
        if "api.govinfo.gov" in url:
            return json.dumps(summary).encode(), "application/json"
        return BODY, "application/pdf"

    assert main(argv, fetch=fetch) == 0
    capsys.readouterr()
    _move_govinfo_pin_to_the_api_host(tmp_path)
    monkeypatch.delenv("GOVINFO_API_KEY")
    assert main(["--data-dir", str(tmp_path), "check"], fetch=fetch) == 2
    assert "KEY_MISSING" in capsys.readouterr().out


# `python -m registers_crosswalk.pin` is how every workflow and the README run the CLI. It ran
# pin.py as `__main__`, a second copy of the module whose `except MissingKey` named a different
# class from the one every fetcher raises, so all three catch sites missed: a traceback and exit 1
# where `main()` exits 2 (search, check) or reports KEY_MISSING (blobs). In-process tests are why
# it hid, so these run a real child process. MissingKey is raised before any request is made, so
# nothing here touches the network.


def _dash_m(*argv, drop):
    env = {k: v for k, v in os.environ.items() if k not in drop}
    return subprocess.run(
        [sys.executable, "-m", "registers_crosswalk.pin", *argv],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _pin_on_the_api_host(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GOVINFO_API_KEY", "SECRET")
    summary = {
        "title": "United States Code, 2023 Edition, Title 52",
        "dateIssued": "2024-01-08",
        "download": {"pdfLink": "https://www.govinfo.gov/content/pkg/X/pdf/x.pdf"},
    }

    def fetch(url, headers=None):
        if "api.govinfo.gov" in url:
            return json.dumps(summary).encode(), "application/json"
        return BODY, "application/pdf"

    argv = ["--data-dir", str(tmp_path), "add", "govinfo", "--package", "USCODE-2023-title52"]
    assert main(argv, fetch=fetch) == 0
    capsys.readouterr()
    _move_govinfo_pin_to_the_api_host(tmp_path)


def test_python_m_search_with_no_key_exits_2_without_a_traceback():
    done = _dash_m("search", "openfec", "x", drop=("OPENFEC_API_KEY",))
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == "openfec: environment variable OPENFEC_API_KEY is not set\n"


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_python_m_check_reports_key_missing_and_exits_2(as_json, tmp_path, monkeypatch, capsys):
    _pin_on_the_api_host(tmp_path, monkeypatch, capsys)
    argv = ["--data-dir", str(tmp_path), "check", *(["--json"] if as_json else [])]
    done = _dash_m(*argv, drop=("GOVINFO_API_KEY",))
    assert done.returncode == 2, done.stderr
    assert "Traceback" not in done.stderr
    if as_json:
        # What status-page.yml redirects into build/drift.json: a report, not an empty file.
        [report] = json.loads(done.stdout)
        assert report["status"] == "key_missing"
    else:
        assert "KEY_MISSING" in done.stdout


def test_python_m_blobs_reports_key_missing_without_a_traceback(tmp_path, monkeypatch, capsys):
    _pin_on_the_api_host(tmp_path, monkeypatch, capsys)
    out = tmp_path / "blobs"
    done = _dash_m(
        "--data-dir", str(tmp_path), "blobs", "--out", str(out), drop=("GOVINFO_API_KEY",)
    )
    assert done.returncode == 1, done.stderr
    assert "Traceback" not in done.stderr
    assert "KEY_MISSING" in done.stdout


def test_check_only_one_pin(tmp_path, capsys):
    _add(tmp_path)
    _add(tmp_path, url=URL.replace("2023-01", "2023-02"), citation="AO 2023-02")
    capsys.readouterr()  # drop what `add` printed
    assert (
        main(["--data-dir", str(tmp_path), "check", "--only", "xr_src_0002"], fetch=_fetch()) == 0
    )
    out = capsys.readouterr().out
    assert "xr_src_0002" in out and "xr_src_0001" not in out


def test_check_unknown_id(tmp_path, capsys):
    assert (
        main(["--data-dir", str(tmp_path), "check", "--only", "xr_src_9999"], fetch=_fetch()) == 1
    )
    assert "unknown source" in capsys.readouterr().err


def test_check_defaults_to_every_live_pin_sharing_a_citation(tmp_path, capsys):
    # Three documents of ONE citation, the shape an FEC MUR has: a certification, a General
    # Counsel's report and a closing notification are not versions of each other, so none of them
    # may be dropped from a drift run in favour of whichever one sorts latest.
    for n, body in (
        (1, b"%PDF-1.4 certification"),
        (2, b"%PDF-1.4 gc report"),
        (3, b"%PDF-1.4 notification"),
    ):
        assert (
            _add(
                tmp_path,
                url=URL.replace("2023-01.pdf", f"mur-8098-{n}.pdf"),
                citation="FEC MUR 8098",
                fetch=_fetch(body=body),
                extra=["--published-at", f"2024-0{n}-01"],
            )
            == 0
        )
    capsys.readouterr()  # drop what `add` printed

    assert (
        main(["--data-dir", str(tmp_path), "check"], fetch=_fetch(body=b"%PDF-1.4 certification"))
        == 1
    )
    default_run = capsys.readouterr().out
    assert all(x in default_run for x in ("xr_src_0001", "xr_src_0002", "xr_src_0003"))


def test_check_skips_a_superseded_pin_by_default_and_all_includes_it(tmp_path, capsys):
    _add(tmp_path, extra=["--point-in-time", "2023-05-11"])
    _add(
        tmp_path,
        url=URL.replace("2023-01", "2023-01-revised"),
        extra=["--point-in-time", "2024-05-11", "--supersedes", "xr_src_0001"],
    )
    capsys.readouterr()  # drop what `add` printed
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch()) == 0
    default_run = capsys.readouterr().out
    assert "xr_src_0002" in default_run and "xr_src_0001" not in default_run

    assert main(["--data-dir", str(tmp_path), "check", "--all"], fetch=_fetch()) == 0
    all_run = capsys.readouterr().out
    assert "xr_src_0001" in all_run and "xr_src_0002" in all_run


def test_check_json_is_machine_readable(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    main(["--data-dir", str(tmp_path), "check", "--json"], fetch=_fetch())
    reports = json.loads(capsys.readouterr().out)
    assert reports[0]["xr_id"] == "xr_src_0001"
    assert reports[0]["status"] == "ok"
    assert reports[0]["expected"] == sha256_hex(BODY)


def test_ledger_formats(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    main(["--data-dir", str(tmp_path), "ledger"], fetch=_fetch())
    assert "- **Federal Election Commission, 2023-05-11 (B2)**" in capsys.readouterr().out

    main(["--data-dir", str(tmp_path), "ledger", "--format", "manifest"], fetch=_fetch())
    line = capsys.readouterr().out.strip()
    assert line == f"{sha256_hex(BODY)}  xr_src_0001-fec-advisory-opinion-2023-01.pdf"


def test_ledger_says_its_retrieval_date_is_utc(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    main(["--data-dir", str(tmp_path), "ledger"], fetch=_fetch())
    assert re.search(r"Retrieved \d{4}-\d{2}-\d{2} UTC;", capsys.readouterr().out)


def test_every_manifest_filename_in_the_real_data_dir_is_unique():
    names = [to_manifest_line(s).split("  ", 1)[1] for s in Crosswalk(DATA).sources.values()]
    assert names and len(names) == len(set(names))


def test_two_pins_sharing_a_citation_get_two_manifest_filenames(tmp_path, capsys):
    # The six MUR pins' shape: one citation, several documents.
    _add(tmp_path, citation="FEC MUR 8098", fetch=_fetch(b"certification"))
    _add(tmp_path, url=URL + "?2", citation="FEC MUR 8098", fetch=_fetch(b"factual and legal"))
    capsys.readouterr()
    main(["--data-dir", str(tmp_path), "ledger", "--format", "manifest"], fetch=_fetch())
    names = [line.split("  ", 1)[1] for line in capsys.readouterr().out.splitlines()]
    assert names == ["xr_src_0001-fec-mur-8098.pdf", "xr_src_0002-fec-mur-8098.pdf"]


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs coreutils sha256sum")
def test_the_manifest_verifies_with_real_sha256sum(tmp_path, capsys):
    data, pins = tmp_path / "data", tmp_path / "pins"
    pins.mkdir()
    bodies = {b"one document": URL, b"another": URL + "?2", b"a third": URL + "?3"}
    for body, url in bodies.items():
        # two of the three share a citation, the case the id in the filename exists for
        citation = "FEC MUR 8098" if url != URL else "FEC Advisory Opinion 2023-01"
        assert _add(data, url=url, citation=citation, fetch=_fetch(body)) == 0
    capsys.readouterr()
    main(["--data-dir", str(data), "ledger", "--format", "manifest"], fetch=_fetch())
    manifest = capsys.readouterr().out
    by_hash = {sha256_hex(body): body for body in bodies}
    for line in manifest.splitlines():
        digest, name = line.split("  ", 1)
        (pins / name).write_bytes(by_hash[digest])
    (tmp_path / "SHA256SUMS").write_text(manifest, encoding="utf-8", newline="\n")

    def verify():
        return subprocess.run(
            ["sha256sum", "-c", "--strict", str(tmp_path / "SHA256SUMS")],
            cwd=pins,
            capture_output=True,
        ).returncode

    assert verify() == 0
    victim = next(pins.iterdir())
    victim.write_bytes(b"X" + victim.read_bytes()[1:])  # one byte changed
    assert verify() == 1


# ------------------------------------------------------------------------- blobs


def _by_url(bodies):
    """A fetch answering each url with its own bytes, recording every call."""
    calls = []

    def fetch(url, headers=None):
        calls.append(url)
        return bodies[url], "application/pdf"

    fetch.calls = calls
    return fetch


def _blobs(data, out, fetch, *extra):
    return main(["--data-dir", str(data), "blobs", "--out", str(out), *extra], fetch=fetch)


def _name(data, xr_id):
    return to_manifest_line(Crosswalk(data).sources[xr_id]).split("  ", 1)[1]


def _snapshot(directory):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(directory.iterdir())}


def test_blobs_writes_a_matching_document_under_its_manifest_name(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    _add(data)
    capsys.readouterr()
    assert _blobs(data, out, _fetch()) == 0
    assert (out / _name(data, "xr_src_0001")).read_bytes() == BODY
    assert "WRITTEN" in capsys.readouterr().out


def test_blobs_writes_nothing_for_a_mismatch_and_reports_it(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    _add(data)
    capsys.readouterr()
    assert _blobs(data, out, _fetch(body=b"changed")) == 1
    report = capsys.readouterr().out
    assert "MISMATCH" in report and "xr_src_0001" in report
    assert list(out.iterdir()) == []  # no blob, and no manifest listing nothing


def test_blobs_manifest_lists_only_what_was_written(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    other = URL.replace("2023-01", "2023-02")
    _add(data)
    _add(data, url=other, citation="AO 2023-02", fetch=_fetch(body=b"the other"))
    capsys.readouterr()
    assert _blobs(data, out, _by_url({URL: BODY, other: b"not what was pinned"})) == 1
    first = Crosswalk(data).sources["xr_src_0001"]
    manifest = (out / "MANIFEST.sha256").read_bytes()
    assert manifest == (to_manifest_line(first) + "\n").encode()
    assert sorted(p.name for p in out.iterdir()) == sorted(
        [_name(data, "xr_src_0001"), "MANIFEST.sha256"]
    )


def test_blobs_second_run_changes_nothing(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    other = URL.replace("2023-01", "2023-02")
    _add(data)
    _add(data, url=other, citation="AO 2023-02", fetch=_fetch(body=b"the other"))
    assert _blobs(data, out, _by_url({URL: BODY, other: b"the other"})) == 0
    before = _snapshot(out)
    capsys.readouterr()

    again = _by_url({})  # any request at all would raise KeyError
    assert _blobs(data, out, again) == 0
    assert again.calls == []  # a verified file is not fetched again
    assert _snapshot(out) == before  # same files, same bytes, not even rewritten
    assert capsys.readouterr().out.count("PRESENT") == 2


def test_blobs_never_overwrites_a_file_whose_bytes_differ(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    _add(data)
    out.mkdir()
    squatter = out / _name(data, "xr_src_0001")
    squatter.write_bytes(b"somebody else's bytes")
    capsys.readouterr()
    assert _blobs(data, out, _fetch()) == 1
    assert "CONFLICT" in capsys.readouterr().out
    assert squatter.read_bytes() == b"somebody else's bytes"
    assert not (out / "MANIFEST.sha256").exists()


def test_blobs_a_prelim_mismatch_is_expected_and_fails_nothing(tmp_path, capsys):
    # uscode's prelim pages vary per request, so their bytes never hash to the pin: the drift key
    # is the last-amended date, and the Wayback copy is the preservation copy.
    data, out = tmp_path / "data", tmp_path / "pins"
    _add(data)
    path = data / "sources" / "xr_src_0001.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["fetcher"] = "uscode"
    record["artifact"].update(drift_key="last_amended", drift_value="2002-10-29")
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    capsys.readouterr()
    assert _blobs(data, out, _fetch(body=b"this request's session tokens")) == 0
    report = capsys.readouterr().out
    assert "MISMATCH" in report and "preservation copy" in report
    assert list(out.iterdir()) == []


def test_blobs_only_adds_to_the_manifest_instead_of_shrinking_it(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    other = URL.replace("2023-01", "2023-02")
    _add(data)
    _add(data, url=other, citation="AO 2023-02", fetch=_fetch(body=b"the other"))
    fetch = _by_url({URL: BODY, other: b"the other"})
    assert _blobs(data, out, fetch, "--only", "xr_src_0001") == 0
    assert fetch.calls == [URL]  # --only fetches its target and nothing else
    assert not (out / _name(data, "xr_src_0002")).exists()
    assert _blobs(data, out, fetch, "--only", "xr_src_0002") == 0
    assert fetch.calls == [URL, other]
    assert len((out / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()) == 2
    assert _blobs(data, out, fetch, "--only", "xr_src_9999") == 1  # unknown id


def test_blobs_never_drops_a_manifest_line_it_cannot_keep(tmp_path, capsys):
    # Someone else's line, or the line of a copy that has since changed: either way the manifest
    # is left exactly as it is and the run fails, so `sha256sum -c` keeps flagging the damage.
    data, out = tmp_path / "data", tmp_path / "pins"
    _add(data)
    out.mkdir()
    foreign = b"0" * 64 + b"  somebody-elses-file.pdf\n"
    (out / "MANIFEST.sha256").write_bytes(foreign)
    capsys.readouterr()
    assert _blobs(data, out, _fetch()) == 1
    assert "somebody-elses-file.pdf" in capsys.readouterr().out
    assert (out / "MANIFEST.sha256").read_bytes() == foreign

    (out / "MANIFEST.sha256").unlink()
    assert _blobs(data, out, _fetch()) == 0  # a clean manifest this time
    listed = (out / "MANIFEST.sha256").read_bytes()
    blob = out / _name(data, "xr_src_0001")
    blob.write_bytes(b"X" + blob.read_bytes()[1:])  # the copy is damaged afterwards
    capsys.readouterr()
    assert _blobs(data, out, _fetch()) == 1
    assert "CONFLICT" in capsys.readouterr().out
    assert (out / "MANIFEST.sha256").read_bytes() == listed  # its line is still there


def test_blobs_fetch_through_the_fetchers_own_request_path(tmp_path):
    # govinfo re-attaches its key to a URL on the API host; `blobs` must ask the fetcher, as
    # `check` does, rather than fetch the stored canonical URL as it stands.
    source = Source.model_validate(
        {
            "xr_id": "xr_src_0001",
            "kind": "source",
            "citation": "60 FR 7862",
            "title": "Notice",
            "canonical_url": "https://api.govinfo.gov/packages/X/granules/X/pdf",
            "fetcher": "govinfo",
            "published_at": "1995-02-09",
            "artifact": {
                "sha256": sha256_hex(BODY),
                "byte_length": len(BODY),
                "media_type": "application/pdf",
                "fetched_at": "2026-09-17T12:00:00Z",
                "drift_key": "sha256",
                "drift_value": sha256_hex(BODY),
            },
            "grade": {"reliability": "A", "credibility": 1},
        }
    )
    fetch = _by_url({"https://api.govinfo.gov/packages/X/granules/X/pdf?api_key=SECRET": BODY})
    [missing] = save_blobs([source], tmp_path / "a", fetch=fetch, env={})
    assert missing.status == "key_missing" and fetch.calls == []
    [written] = save_blobs([source], tmp_path / "b", fetch=fetch, env={"GOVINFO_API_KEY": "SECRET"})
    assert written.status == "written"
    assert fetch.calls == ["https://api.govinfo.gov/packages/X/granules/X/pdf?api_key=SECRET"]


def test_blobs_refuses_a_directory_inside_this_repo(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    inside = DATA.parent / "blobs-must-never-land-here"

    def boom(url, headers=None):
        raise AssertionError("fetched although the directory was refused")

    assert _blobs(tmp_path, inside, boom) == 1
    assert "never stores document bytes" in capsys.readouterr().err
    assert not inside.exists()


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs coreutils sha256sum")
def test_blobs_output_verifies_with_real_sha256sum(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    bodies = {URL: b"one document", URL + "?2": b"another", URL + "?3": b"a third"}
    for url, body in bodies.items():
        # two of the three share a citation, the case the id in the filename exists for
        citation = "FEC MUR 8098" if url != URL else "FEC Advisory Opinion 2023-01"
        assert _add(data, url=url, citation=citation, fetch=_fetch(body)) == 0
    capsys.readouterr()
    assert _blobs(data, out, _by_url(bodies)) == 0

    def verify():
        return subprocess.run(
            ["sha256sum", "-c", "--strict", "MANIFEST.sha256"], cwd=out, capture_output=True
        ).returncode

    assert verify() == 0
    victim = out / _name(data, "xr_src_0002")
    victim.write_bytes(b"X" + victim.read_bytes()[1:])  # one byte changed
    assert verify() == 1


# ------------------------------------------------------------------ archive --repair

TS_ATTACHED = "20260922175016"
TS_OLDER = "20260711041727"


def _add_archived(tmp_path, timestamp=TS_ATTACHED):
    capture = ArchiveCopy(
        service="wayback",
        url=f"https://web.archive.org/web/{timestamp}/{URL}",
        captured_at=datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC),
    )
    assert _add(tmp_path, extra=["--archive"], archive_fn=lambda url, **_: capture) == 0


def _wayback(monkeypatch, bodies, *, redirect=None, cdx=(), calls=None):
    """Fake the two Wayback seams `repair_archive` uses: the CDX listing and the `id_` fetch.

    `bodies` maps a timestamp to the bytes held there; `redirect` maps a timestamp Wayback does not
    hold to the one it serves instead. A timestamp in neither is unreachable.
    """

    def json_call(url, headers=None, data=None, *, timeout=90):
        if calls is not None:
            calls.append(url)
        assert url.startswith("https://web.archive.org/cdx/"), url
        rows = [[ts, "200", f"D{ts}"] for ts in cdx]
        return [["timestamp", "statuscode", "digest"], *rows] if rows else []

    def fetch_capture(url, *, timeout=90):
        if calls is not None:
            calls.append(url)
        asked = re.search(r"/web/(\d{14})id_/", url).group(1)
        served = (redirect or {}).get(asked, asked)
        if served not in bodies:
            raise ConnectionResetError("wayback went away")
        when = datetime.strptime(served, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        final = url.replace(f"/web/{asked}id_/", f"/web/{served}id_/")
        return bodies[served], final, {"memento-datetime": format_datetime(when, usegmt=True)}

    monkeypatch.setattr("registers_crosswalk.pin._json_call", json_call)
    monkeypatch.setattr("registers_crosswalk.pin._fetch_capture", fetch_capture)


def _record_bytes(tmp_path):
    return (tmp_path / "sources" / "xr_src_0001.json").read_bytes()


def _repair(tmp_path, sleep_fn=lambda _s: None):
    return main(
        ["--data-dir", str(tmp_path), "archive", "--repair", "xr_src_0001"], sleep_fn=sleep_fn
    )


def test_repair_changes_nothing_when_the_attached_capture_verifies(tmp_path, monkeypatch, capsys):
    _add_archived(tmp_path)
    before = _record_bytes(tmp_path)
    calls = []
    _wayback(monkeypatch, {TS_ATTACHED: BODY}, calls=calls)
    capsys.readouterr()
    assert _repair(tmp_path) == 0
    assert "nothing changed" in capsys.readouterr().out
    assert _record_bytes(tmp_path) == before
    assert not any("/cdx/" in c for c in calls)  # nothing looked for, nothing needed


def test_repair_replaces_a_capture_wayback_serves_as_another(tmp_path, monkeypatch, capsys):
    """The xr_src_0012 case, and only the `archives` field of the record is rewritten."""
    _add_archived(tmp_path)
    before = json.loads(_record_bytes(tmp_path))
    _wayback(
        monkeypatch,
        {TS_OLDER: BODY},
        redirect={TS_ATTACHED: TS_OLDER},
        cdx=(TS_OLDER, TS_ATTACHED),
    )
    capsys.readouterr()
    assert _repair(tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("repaired xr_src_0001: ")
    after = json.loads(_record_bytes(tmp_path))
    assert [a["url"] for a in after["archives"]] == [
        f"https://web.archive.org/web/{TS_OLDER}/{URL}"
    ]
    assert list(after) == list(before)  # same keys, same order
    assert {k: v for k, v in after.items() if k != "archives"} == {
        k: v for k, v in before.items() if k != "archives"
    }


def test_repair_replaces_a_served_capture_whose_bytes_do_not_reproduce(
    tmp_path, monkeypatch, capsys
):
    _add_archived(tmp_path)
    calls = []
    _wayback(
        monkeypatch,
        {TS_ATTACHED: b"not the pinned bytes", TS_OLDER: BODY},
        cdx=(TS_OLDER, TS_ATTACHED),
        calls=calls,
    )
    capsys.readouterr()
    assert _repair(tmp_path) == 0
    assert capsys.readouterr().out.startswith("repaired xr_src_0001: ")
    assert any("/cdx/" in c for c in calls)
    after = json.loads(_record_bytes(tmp_path))
    assert [a["url"] for a in after["archives"]] == [
        f"https://web.archive.org/web/{TS_OLDER}/{URL}"
    ]


def test_repair_replaces_a_served_prelim_the_parser_cannot_read(tmp_path, monkeypatch, capsys):
    """`unreadable` takes the path `mismatch` takes: the search runs, and a capture the uscode
    parser can read, with the pin's last amendment, replaces the one it cannot."""

    def attach(url, **_):
        return ArchiveCopy(
            service="wayback",
            url=f"https://web.archive.org/web/{TS_ATTACHED}/{url}",
            captured_at=datetime.strptime(TS_ATTACHED, "%Y%m%d%H%M%S").replace(tzinfo=UTC),
        )

    assert _add_uscode(tmp_path, USCODE_PAGE, archive_fn=attach) == 0
    unreadable = USCODE_PAGE.replace(b'class="source-credit"', b'class="gone"', 1)
    _wayback(
        monkeypatch,
        {TS_ATTACHED: unreadable, TS_OLDER: USCODE_PAGE},
        cdx=(TS_OLDER, TS_ATTACHED),
    )
    capsys.readouterr()
    assert _repair(tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("repaired xr_src_0001: ")
    assert "could not read the capture" in out
    after = json.loads(_record_bytes(tmp_path))
    assert [a["url"].split("/")[4] for a in after["archives"]] == [TS_OLDER]


def test_repair_treats_a_404_at_the_attached_timestamp_as_not_served(tmp_path, monkeypatch, capsys):
    _add_archived(tmp_path)
    _wayback(monkeypatch, {TS_OLDER: BODY}, cdx=(TS_OLDER,))
    real = pinmod._fetch_capture  # the fake just installed

    def fetch_capture(url, *, timeout=90):
        if f"/web/{TS_ATTACHED}id_/" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return real(url, timeout=timeout)

    monkeypatch.setattr("registers_crosswalk.pin._fetch_capture", fetch_capture)
    capsys.readouterr()
    assert _repair(tmp_path) == 0
    assert "(HTTP 404)" in capsys.readouterr().out
    after = json.loads(_record_bytes(tmp_path))
    assert [a["url"] for a in after["archives"]] == [
        f"https://web.archive.org/web/{TS_OLDER}/{URL}"
    ]


def test_repair_re_verifies_the_url_the_record_holds(tmp_path, monkeypatch, capsys):
    # The attached capture is the record's own URL at its own timestamp, even where Save Page Now
    # spelled the original differently from the pin's canonical URL (here, http for https).
    held = URL.replace("https://", "http://")
    capture = ArchiveCopy(
        service="wayback", url=f"https://web.archive.org/web/{TS_ATTACHED}/{held}"
    )
    assert _add(tmp_path, extra=["--archive"], archive_fn=lambda url, **_: capture) == 0
    calls = []
    _wayback(monkeypatch, {TS_ATTACHED: BODY}, calls=calls)
    capsys.readouterr()
    assert _repair(tmp_path) == 0
    assert calls == [f"https://web.archive.org/web/{TS_ATTACHED}id_/{held}"]


@pytest.mark.parametrize(
    "url",
    [
        "https://perma.cc/ABCD-1234",
        # the service decides, not the URL's shape: this one would otherwise pass for Wayback's
        f"https://web.archive.org/web/{TS_ATTACHED}/{URL}",
    ],
)
def test_repair_never_touches_a_copy_that_is_not_a_wayback_capture(
    tmp_path, monkeypatch, capsys, url
):
    # A Perma.cc copy is valid and unchecked; repair must not swap it for a Wayback capture.
    perma = ArchiveCopy(service="perma", url=url)
    assert _add(tmp_path, extra=["--archive"], archive_fn=lambda url, **_: perma) == 0
    before = _record_bytes(tmp_path)
    # Were it checked, its timestamp would not verify and the older capture would replace it.
    _wayback(
        monkeypatch,
        {TS_ATTACHED: b"not the pinned bytes", TS_OLDER: BODY},
        cdx=(TS_OLDER, TS_ATTACHED),
    )
    capsys.readouterr()
    assert _repair(tmp_path) == 1
    assert "nothing changed" in capsys.readouterr().err
    assert _record_bytes(tmp_path) == before


def test_repair_changes_nothing_when_no_capture_reproduces_the_pin(tmp_path, monkeypatch, capsys):
    _add_archived(tmp_path)
    before = _record_bytes(tmp_path)
    _wayback(
        monkeypatch,
        {TS_ATTACHED: b"not the pinned bytes", TS_OLDER: b"nor these"},
        cdx=(TS_OLDER, TS_ATTACHED),
    )
    capsys.readouterr()
    assert _repair(tmp_path) == 1
    err = capsys.readouterr().err
    assert "none of the 2 capture(s)" in err and "2 did not match" in err
    assert err.rstrip().endswith("nothing changed")
    assert _record_bytes(tmp_path) == before


def test_repair_retries_a_cdx_503_and_says_so_when_it_persists(tmp_path, monkeypatch, capsys):
    # 2026-09-24: the CDX API answered 503 twice, then served the listing.
    _add_archived(tmp_path)
    _wayback(monkeypatch, {TS_OLDER: BODY}, redirect={TS_ATTACHED: TS_OLDER}, cdx=(TS_OLDER,))
    listing = pinmod._json_call  # the fake just installed
    answers = [503, 503]

    def flaky(url, headers=None, data=None, *, timeout=90):
        if answers:
            raise urllib.error.HTTPError(url, answers.pop(), "Service Unavailable", {}, None)
        return listing(url, headers, data)

    monkeypatch.setattr("registers_crosswalk.pin._json_call", flaky)
    slept = []
    capsys.readouterr()
    assert _repair(tmp_path, sleep_fn=slept.append) == 0  # retried through the blip, repaired
    assert slept == [10.0, 20.0]

    def down(url, headers=None, data=None, *, timeout=90):
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)

    second = tmp_path / "second"
    _add_archived(second)
    monkeypatch.setattr("registers_crosswalk.pin._json_call", down)
    before = _record_bytes(second)
    capsys.readouterr()
    assert _repair(second, sleep_fn=lambda _s: None) == 1
    err = capsys.readouterr().err
    assert "the CDX listing of" in err and "could not be read (HTTP 503)" in err
    assert _record_bytes(second) == before


def test_repair_changes_nothing_when_the_attached_capture_is_unreachable(
    tmp_path, monkeypatch, capsys
):
    # Unreachable is not the same as wrong: an outage must not swap a good capture for another.
    _add_archived(tmp_path)
    before = _record_bytes(tmp_path)
    calls = []
    _wayback(monkeypatch, {TS_OLDER: BODY}, cdx=(TS_OLDER,), calls=calls)
    capsys.readouterr()
    assert _repair(tmp_path) == 1
    assert "could not reach" in capsys.readouterr().err
    assert _record_bytes(tmp_path) == before
    assert not any("/cdx/" in c for c in calls)


def test_repair_refuses_a_pin_with_no_archive(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    assert _repair(tmp_path) == 1
    assert "no archive copy to repair" in capsys.readouterr().err


# ------------------------------------------- a capture not served yet: say how to ask again

NOT_YET = "capture not served at returned timestamp: x; nothing attached. Wayback can take days"


def _not_served_yet(url, **_):
    return ArchiveFailure(NOT_YET, not_served_yet=True)


def test_pin_archive_refused_as_not_served_yet_says_to_run_it_again(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    argv = ["--data-dir", str(tmp_path), "archive", "xr_src_0001"]
    assert main(argv, archive_fn=_not_served_yet) == 1
    assert capsys.readouterr().err.rstrip() == (
        f"archive step failed: {NOT_YET}: run `pin archive xr_src_0001` again later, and it "
        "reuses this capture once it is served, if it still matches"
    )
    # Any other failure says nothing about asking again: nothing says it would help.
    assert main(argv, archive_fn=lambda url, **_: ArchiveFailure("HTTP 503 from Wayback")) == 1
    assert "again later" not in capsys.readouterr().err


def test_pin_add_refused_as_not_served_yet_says_to_run_the_same_add_again(tmp_path, capsys):
    assert _add(tmp_path, extra=["--archive"], archive_fn=_not_served_yet) == 1
    assert capsys.readouterr().err.rstrip() == (
        f"archive step failed: {NOT_YET}: nothing was written, so run the same `pin add` again "
        "later, and it reuses this capture once it is served, if it still matches"
    )
    assert not (tmp_path / "sources").exists() or _sources(tmp_path) == []


# ------------------------------------------------------------------ check --archives

AT_1, AT_2, AT_3 = "20260920190851", "20260921101010", "20260923013800"


def _add_archived_at(tmp_path, timestamp, n=1, extra=()):
    """Pin number `n` (its own URL and citation), with one Wayback capture at `timestamp`."""
    url = URL.replace("2023-01", f"2023-0{n}")

    def attach(url, **_):
        return ArchiveCopy(
            service="wayback",
            url=f"https://web.archive.org/web/{timestamp}/{url}",
            captured_at=datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC),
        )

    code = _add(
        tmp_path,
        url=url,
        citation=f"FEC AO 2023-0{n}",
        extra=["--archive", *extra],
        archive_fn=attach,
    )
    assert code == 0


def _weekly(monkeypatch, answers, *, listing=(), calls=None):
    """Wayback for `check --archives`. `answers` maps a timestamp to each sample's answer, in
    order, the last repeated: "ok" (the pinned bytes, served there), "other" (other bytes, served
    there), an HTTP status, "timeout", or "refused" (a connection refused). `listing` is the CDX
    rows for every URL."""
    queues = {ts: list(seq) for ts, seq in answers.items()}

    def fetch_capture(url, *, timeout=90):
        if calls is not None:
            calls.append(("capture", url, timeout))
        asked = re.search(r"/web/(\d{14})id_/", url).group(1)
        seq = queues[asked]
        answer = seq.pop(0) if len(seq) > 1 else seq[0]
        if answer == "timeout":
            raise TimeoutError("timed out")
        if answer == "refused":
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "refused", {}, None)
        when = datetime.strptime(asked, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        body = BODY if answer == "ok" else b"other bytes"
        return body, url, {"memento-datetime": format_datetime(when, usegmt=True)}

    def json_call(url, headers=None, data=None, *, timeout=90):
        if calls is not None:
            calls.append(("cdx", url, timeout))
        assert url.startswith("https://web.archive.org/cdx/search/cdx?"), url  # never /save
        rows = [list(r) for r in listing]
        return [["timestamp", "statuscode", "digest"], *rows] if rows else []

    monkeypatch.setattr("registers_crosswalk.pin._fetch_capture", fetch_capture)
    monkeypatch.setattr("registers_crosswalk.pin._json_call", json_call)


def _never_fetch(url, headers=None):
    raise AssertionError(f"a document was re-fetched: {url}")


def _never_archive(url, **_):
    raise AssertionError(f"something was archived: {url}")


def _check_archives(tmp_path, *extra, sleep_fn=None):
    argv = ["--data-dir", str(tmp_path), "check", "--archives", *extra]
    sleep_fn = sleep_fn or (lambda _seconds: None)  # the waits are asserted in test_pin.py
    return main(argv, fetch=_never_fetch, archive_fn=_never_archive, sleep_fn=sleep_fn)


def test_check_archives_reads_wayback_and_nothing_else(tmp_path, monkeypatch, capsys):
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    calls = []
    _weekly(monkeypatch, {AT_1: ["ok"], AT_2: ["ok"]}, calls=calls)
    capsys.readouterr()
    assert _check_archives(tmp_path) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("OK              xr_src_0001  FEC AO 2023-01")
    assert out[2].startswith("OK              xr_src_0002  FEC AO 2023-02")
    assert out[-1] == (
        "2 attached capture(s): 2 OK, 0 ARCHIVE-LOST, 0 ARCHIVE-MISSING, 0 UNCHECKED, "
        "0 NOT CHECKABLE"
    )
    assert [c[2] for c in calls] == [(10.0, 60.0), (10.0, 60.0)]  # 10 s to connect, 60 to answer


def test_check_archives_gives_wayback_ten_seconds_to_connect_apart_from_answering(
    tmp_path, monkeypatch, capsys
):
    _add_archived_at(tmp_path, AT_1, 1)
    calls = []
    _weekly(monkeypatch, {AT_1: [404]}, calls=calls)
    capsys.readouterr()
    assert _check_archives(tmp_path) == 6  # four answers, none serving it, and an empty listing
    assert sorted({(kind, timeout) for kind, _, timeout in calls}) == [
        ("capture", (10.0, 60.0)),
        ("cdx", (10.0, 90.0)),
    ]


@pytest.mark.parametrize(
    "first, second, code",
    [
        (["other"], [404], 5),  # LOST beside MISSING
        ([404], [403], 6),  # MISSING beside UNCHECKED
        (["ok"], [403], 0),  # UNCHECKED alone, with Wayback answering: green, with a warning
        (["ok"], [404], 6),
        (["ok"], ["other"], 5),
    ],
)
def test_check_archives_exits_with_the_strongest_finding(
    tmp_path, monkeypatch, capsys, first, second, code
):
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_1: first, AT_2: second})
    capsys.readouterr()
    assert _check_archives(tmp_path) == code


def test_check_archives_prints_wayback_unreachable_last_when_nothing_answered(
    tmp_path, monkeypatch, capsys
):
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_1: ["timeout"], AT_2: ["timeout"]})
    capsys.readouterr()
    assert _check_archives(tmp_path) == 7
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "WAYBACK UNREACHABLE"
    assert sum(line.startswith("UNCHECKED") for line in out) == 2


def test_check_archives_with_only_copies_it_cannot_check_is_clean_and_asks_nothing(
    tmp_path, monkeypatch, capsys
):
    """Wayback wasn't asked about anything, so it can't have failed to answer."""
    perma = ArchiveCopy(service="perma", url="https://perma.cc/ABCD-1234")
    assert _add(tmp_path, extra=["--archive"], archive_fn=lambda url, **_: perma) == 0
    calls = []
    _weekly(monkeypatch, {}, calls=calls)
    capsys.readouterr()
    assert _check_archives(tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("NOT CHECKABLE   xr_src_0001")
    assert "WAYBACK UNREACHABLE" not in out
    assert calls == []


def test_check_archives_one_answer_is_not_wayback_unreachable(tmp_path, monkeypatch, capsys):
    """One answer about one capture: the UNCHECKED pair is a run that couldn't settle them, not a
    run that checked nothing, so it is green and says so in its warning."""
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_1: [404, "timeout"], AT_2: ["timeout"]})
    capsys.readouterr()
    assert _check_archives(tmp_path) == 0
    out = capsys.readouterr().out
    assert "WAYBACK UNREACHABLE" not in out
    assert out.splitlines()[-1].startswith(
        "::warning title=Archive check::2 capture(s) UNCHECKED: xr_src_0001 (one answer in 4 "
    )


def test_an_unchecked_only_run_warns_once_naming_each_capture_and_why(
    tmp_path, monkeypatch, capsys
):
    """The run of 2026-12-28, as it would end now: OK beside UNCHECKED, Wayback answering."""
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _add_archived_at(tmp_path, AT_3, 3)
    _weekly(monkeypatch, {AT_1: ["ok"], AT_2: [403], AT_3: ["refused"]})
    capsys.readouterr()
    assert _check_archives(tmp_path) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-2] == (
        "3 attached capture(s): 1 OK, 0 ARCHIVE-LOST, 0 ARCHIVE-MISSING, 2 UNCHECKED, "
        "0 NOT CHECKABLE"
    )
    warning = out[-1]
    assert warning.startswith(
        "::warning title=Archive check::2 capture(s) UNCHECKED: xr_src_0002 ("
    )
    assert "), xr_src_0003 (no answer in 4 sample(s); the last: " in warning
    assert sum(line.startswith("::warning") for line in out) == 1


def test_the_warning_escapes_what_would_cut_its_line():
    report = pinmod.ArchiveReport(
        xr_id="xr_src_0001",
        citation="X",
        fetcher="manual",
        drift_key="sha256",
        expected="a" * 64,
        archive_url="https://web.archive.org/web/20260920190851/x",
        timestamp="20260920190851",
        status="unchecked",
        detail="100% of\nit; its answers so far: not_served",
        samples=[],
    )
    assert pinmod._unchecked_warning([report]) == (  # noqa: SLF001
        "::warning title=Archive check::1 capture(s) UNCHECKED: xr_src_0001 "
        "(100%25 of%0Ait; not_served)"
    )


def test_check_archives_json_is_the_reports_and_nothing_else(tmp_path, monkeypatch, capsys):
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_3, 2)
    _weekly(monkeypatch, {AT_1: ["timeout"], AT_3: ["timeout"]})
    capsys.readouterr()
    assert _check_archives(tmp_path, "--json") == 7
    captured = capsys.readouterr()
    reports = json.loads(captured.out)  # stdout is the JSON alone
    assert "WAYBACK UNREACHABLE" in captured.err
    assert set(reports[0]) == {
        "xr_id",
        "citation",
        "fetcher",
        "drift_key",
        "expected",
        "archive_url",
        "timestamp",
        "status",
        "detail",
        "samples",
        "acknowledged",
    }
    assert reports[0]["acknowledged"] is None
    assert reports[0]["timestamp"] == AT_1
    assert reports[0]["expected"] == sha256_hex(BODY)
    assert [s["status"] for s in reports[0]["samples"]] == ["unreachable"] * 4


def test_check_archives_json_keeps_the_lines_a_reader_follows_on_stderr(
    tmp_path, monkeypatch, capsys
):
    # archives.yml keeps stdout as the status page's artifact; its log keeps these, as they come.
    _add_archived_at(tmp_path, AT_1, 1)
    _weekly(monkeypatch, {AT_1: ["ok"]})
    capsys.readouterr()
    assert _check_archives(tmp_path, "--json") == 0
    captured = capsys.readouterr()
    assert [r["status"] for r in json.loads(captured.out)] == ["ok"]
    err = captured.err.splitlines()
    assert err[0].startswith("OK              xr_src_0001  FEC AO 2023-01")
    assert err[-1] == (
        "1 attached capture(s): 1 OK, 0 ARCHIVE-LOST, 0 ARCHIVE-MISSING, 0 UNCHECKED, "
        "0 NOT CHECKABLE"
    )


def test_check_archives_json_carries_each_samples_answer(tmp_path, monkeypatch, capsys):
    _add_archived_at(tmp_path, AT_3, 1)
    _weekly(monkeypatch, {AT_3: [404, 404, "ok"]})
    capsys.readouterr()
    assert _check_archives(tmp_path, "--json") == 0
    [report] = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"
    assert [s["status"] for s in report["samples"]] == ["not_served", "not_served", "ok"]


def test_check_archives_refuses_all_before_asking_anything(tmp_path, monkeypatch, capsys):
    _add_archived_at(tmp_path, AT_1, 1)
    calls = []
    _weekly(monkeypatch, {AT_1: ["ok"]}, calls=calls)
    capsys.readouterr()
    assert _check_archives(tmp_path, "--all") == 1
    assert "--all adds nothing" in capsys.readouterr().err
    assert calls == []


def test_check_archives_only_narrows_to_one_record(tmp_path, monkeypatch, capsys):
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    calls = []
    _weekly(monkeypatch, {AT_1: ["ok"], AT_2: ["ok"]}, calls=calls)
    capsys.readouterr()
    assert _check_archives(tmp_path, "--only", "xr_src_0002") == 0
    assert "xr_src_0001" not in capsys.readouterr().out
    assert [c[1] for c in calls] == [
        f"https://web.archive.org/web/{AT_2}id_/{URL.replace('2023-01', '2023-02')}"
    ]


def test_check_archives_refuses_only_for_a_record_with_no_archive(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    assert _check_archives(tmp_path, "--only", "xr_src_0001") == 1
    assert "has no archive copy to check" in capsys.readouterr().err
    assert _check_archives(tmp_path, "--only", "xr_src_0009") == 1
    assert "unknown source" in capsys.readouterr().err


def test_check_archives_checks_superseded_and_merged_pins_too(tmp_path, monkeypatch, capsys):
    """`manual` declares no CHECK_SUPERSEDED, so the drift check's own targets would skip both."""
    _add_archived_at(tmp_path, AT_1, 1, extra=["--point-in-time", "2023-05-11"])
    _add_archived_at(
        tmp_path, AT_2, 2, extra=["--point-in-time", "2024-05-11", "--supersedes", "xr_src_0001"]
    )
    _add_archived_at(tmp_path, AT_3, 3)
    path = tmp_path / "sources" / "xr_src_0003.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["merged_into"] = "xr_src_0002"
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    _weekly(monkeypatch, {AT_1: ["ok"], AT_2: ["ok"], AT_3: ["ok"]})
    capsys.readouterr()
    assert _check_archives(tmp_path) == 0
    out = capsys.readouterr().out
    assert all(f"OK              {x}" in out for x in ("xr_src_0001", "xr_src_0002", "xr_src_0003"))


def test_check_archives_checks_every_entry_of_a_record(tmp_path, monkeypatch, capsys):
    _add_archived_at(tmp_path, AT_1, 1)
    path = tmp_path / "sources" / "xr_src_0001.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    second = dict(record["archives"][0])
    second["url"] = second["url"].replace(AT_1, AT_2)
    record["archives"].append(second)
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    _weekly(monkeypatch, {AT_1: ["ok"], AT_2: ["other"]})
    capsys.readouterr()
    assert _check_archives(tmp_path) == 5
    out = capsys.readouterr().out
    assert "OK              xr_src_0001" in out and "ARCHIVE-LOST    xr_src_0001" in out


def test_check_archives_prints_a_line_as_soon_as_it_is_final(tmp_path, monkeypatch, capsys):
    """The first pass's OK is on stdout before the first five-minute wait begins, so a run the
    job's timeout cuts off has already said what it reached."""
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_3, 2)
    _weekly(monkeypatch, {AT_1: ["ok"], AT_3: [404]})
    capsys.readouterr()
    printed_by_first_wait = []

    def sleep(seconds):
        if seconds == 300.0 and not printed_by_first_wait:
            printed_by_first_wait.append(capsys.readouterr().out)

    assert _check_archives(tmp_path, sleep_fn=sleep) == 6
    assert printed_by_first_wait[0].startswith("OK              xr_src_0001")
    assert "xr_src_0002" not in printed_by_first_wait[0]
    later = capsys.readouterr().out
    assert later.startswith("ARCHIVE-MISSING xr_src_0002")


def test_check_archives_ends_on_its_own_verdicts_when_the_budget_runs_out(
    tmp_path, monkeypatch, capsys
):
    """Through the CLI, on the clock the run reads: a CDX 429 asking for an hour ends the run
    with UNCHECKED lines, the counts line and the warning, exit 0 since Wayback answered, and no
    wait passes the resamples' 20 minutes from the first pass's end at 5 s."""
    _add_archived_at(tmp_path, AT_3, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_3: [404], AT_2: [404]})
    listing = pinmod._json_call  # the fake just installed
    refusal = [urllib.error.HTTPError("cdx", 429, "slow", {"Retry-After": "3600"}, None)]

    def json_call(url, headers=None, data=None, *, timeout=90):
        if refusal:
            raise refusal.pop()
        return listing(url, headers, data)

    monkeypatch.setattr("registers_crosswalk.pin._json_call", json_call)
    clock, slept = [0.0], []
    monkeypatch.setattr(pinmod.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        slept.append((clock[0], seconds))
        clock[0] += seconds

    capsys.readouterr()
    assert _check_archives(tmp_path, sleep_fn=sleep) == 0
    out = capsys.readouterr().out
    assert out.count("the CDX listing's Retry-After 3600 s exceeds the run's budget") == 4
    assert out.splitlines()[-2] == (
        "2 attached capture(s): 0 OK, 0 ARCHIVE-LOST, 0 ARCHIVE-MISSING, 2 UNCHECKED, "
        "0 NOT CHECKABLE"
    )
    assert out.splitlines()[-1].startswith("::warning title=Archive check::2 capture(s) UNCHECKED")
    assert slept and all(start + seconds <= 5 + 20 * 60 for start, seconds in slept)


def test_check_archives_reads_the_budget_off_a_clock_that_moves(tmp_path, monkeypatch, capsys):
    """Rounds 600 s apart, as a 429 asks, from a first pass that ends at 0: the third wait would
    end at 30 minutes, past the resamples' 20. Only a clock that moves with the waits refuses it,
    so this holds the CLI to the real one. Every answer a 429, so Wayback answered nothing: 7."""
    _add_archived_at(tmp_path, AT_3, 1)
    _weekly(monkeypatch, {AT_3: [429]})
    real = pinmod._fetch_capture  # the fake just installed

    def fetch_capture(url, *, timeout=90):
        try:
            return real(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise urllib.error.HTTPError(url, 429, "slow", {"Retry-After": "600"}, None) from exc

    monkeypatch.setattr("registers_crosswalk.pin._fetch_capture", fetch_capture)
    clock = [0.0]
    monkeypatch.setattr(pinmod.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        clock[0] += seconds

    capsys.readouterr()
    assert _check_archives(tmp_path, sleep_fn=sleep) == 7
    assert "Retry-After 600 s exceeds the run's budget before round 4" in capsys.readouterr().out
    assert clock[0] == 1200.0


def test_check_archives_missing_detail_gives_the_age_and_the_next_step(
    tmp_path, monkeypatch, capsys
):
    _add_archived_at(tmp_path, AT_3, 1)
    _weekly(monkeypatch, {AT_3: [404]}, listing=[(AT_1, "200", "D1")])
    capsys.readouterr()
    assert _check_archives(tmp_path) == 6
    out = capsys.readouterr().out
    assert re.search(r"the capture is \d+ day\(s\) old", out)
    assert "run `pin archive --repair xr_src_0001`" in out


def _three_with_a_429_at_the_second(tmp_path, monkeypatch, calls=None):
    for n, at in enumerate((AT_1, AT_2, AT_3), 1):
        _add_archived_at(tmp_path, at, n)
    _weekly(monkeypatch, {AT_1: ["ok"], AT_2: [429, "ok"], AT_3: ["ok"]}, calls=calls)


@pytest.mark.parametrize("as_json", [False, True])
def test_check_archives_stop_on_429_ends_the_run_at_the_first_429_and_says_so_last(
    tmp_path, monkeypatch, capsys, as_json
):
    calls, slept = [], []
    _three_with_a_429_at_the_second(tmp_path, monkeypatch, calls)
    capsys.readouterr()
    extra = ["--stop-on-429", "--json"] if as_json else ["--stop-on-429"]
    # UNCHECKED alone, after Wayback answered about xr_src_0001: green, with the warning, and the
    # ENDED line still last.
    assert _check_archives(tmp_path, *extra, sleep_fn=slept.append) == 0
    captured = capsys.readouterr()
    lines = (captured.err if as_json else captured.out).splitlines()
    assert lines[2:] == [
        "UNCHECKED       xr_src_0002  FEC AO 2023-02",
        "                429 at xr_src_0002; its answers so far: unreachable",
        "UNCHECKED       xr_src_0003  FEC AO 2023-03",
        "                429 at xr_src_0002; its answers so far: none",
        "3 attached capture(s): 1 OK, 0 ARCHIVE-LOST, 0 ARCHIVE-MISSING, 2 UNCHECKED, "
        "0 NOT CHECKABLE",
        "::warning title=Archive check::2 capture(s) UNCHECKED: xr_src_0002 (429 at xr_src_0002; "
        "unreachable), xr_src_0003 (429 at xr_src_0002; none)",
        "ENDED: 429 at xr_src_0002",
    ]
    assert [re.search(r"/web/(\d{14})id_/", url).group(1) for _, url, _ in calls] == [AT_1, AT_2]
    assert slept == [5.0]  # the gap before the second request; the 429 isn't waited out
    if as_json:
        reports = json.loads(captured.out)  # still the JSON alone
        assert [r["status"] for r in reports] == ["ok", "unchecked", "unchecked"]


def test_check_archives_without_stop_on_429_waits_the_same_429_out(tmp_path, monkeypatch, capsys):
    """As archives.yml runs it: the next round is the 429's retry, and the run goes on."""
    _three_with_a_429_at_the_second(tmp_path, monkeypatch)
    capsys.readouterr()
    slept = []
    assert _check_archives(tmp_path, sleep_fn=slept.append) == 0
    out = capsys.readouterr().out
    assert out.count("OK              xr_src_000") == 3
    assert "ENDED" not in out
    assert slept == [5.0, 5.0, 300.0]


def test_check_archives_stop_on_429_keeps_a_lost_already_in_hand(tmp_path, monkeypatch, capsys):
    """Exit 5: the mismatch answered before the 429 outranks the UNCHECKED it leaves."""
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_1: ["other"], AT_2: [429]})
    capsys.readouterr()
    assert _check_archives(tmp_path, "--stop-on-429") == 5
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "ARCHIVE-LOST    xr_src_0001  FEC AO 2023-01"
    assert out[2] == "UNCHECKED       xr_src_0002  FEC AO 2023-02"
    assert out[-1] == "ENDED: 429 at xr_src_0002"


def test_check_archives_stop_on_429_ends_at_a_cdx_429_and_keeps_the_missing_before_it(
    tmp_path, monkeypatch, capsys
):
    """Exit 6: the first listing reads `[]`, MISSING; the second answers 429, which ends the run
    there, unretried."""
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_1: [404], AT_2: [404]})
    listing = pinmod._json_call  # the fake just installed
    reads = []

    def json_call(url, headers=None, data=None, *, timeout=90):
        reads.append(url)
        if len(reads) == 2:
            raise urllib.error.HTTPError(url, 429, "slow", {}, None)
        return listing(url, headers, data, timeout=timeout)

    monkeypatch.setattr("registers_crosswalk.pin._json_call", json_call)
    capsys.readouterr()
    assert _check_archives(tmp_path, "--stop-on-429") == 6
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "ARCHIVE-MISSING xr_src_0001  FEC AO 2023-01"
    assert out[2:4] == [
        "UNCHECKED       xr_src_0002  FEC AO 2023-02",
        "                429 at xr_src_0002; its answers so far: not_served, not_served, "
        "not_served, not_served",
    ]
    assert out[-1] == "ENDED: 429 at xr_src_0002"
    assert len(reads) == 2


def test_check_archives_stop_on_429_goes_on_past_a_refused_connection(
    tmp_path, monkeypatch, capsys
):
    """A refused connection is no 429: its entry is UNCHECKED once its rounds are done, the entry
    after it is still asked, and nothing says the run ended."""
    _add_archived_at(tmp_path, AT_1, 1)
    _add_archived_at(tmp_path, AT_2, 2)
    _weekly(monkeypatch, {AT_1: ["refused"], AT_2: ["ok"]})
    capsys.readouterr()
    assert _check_archives(tmp_path, "--stop-on-429") == 0  # UNCHECKED alone: the warning
    out = capsys.readouterr().out
    assert "UNCHECKED       xr_src_0001" in out and "OK              xr_src_0002" in out
    assert "Connection refused" in out
    assert "ENDED" not in out


def test_check_refuses_stop_on_429_without_archives_and_fetches_nothing(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    argv = ["--data-dir", str(tmp_path), "check", "--stop-on-429"]
    assert main(argv, fetch=_never_fetch, archive_fn=_never_archive, sleep_fn=lambda _s: None) == 1
    assert "--stop-on-429 goes with --archives" in capsys.readouterr().err


# --------------------------------------------------- the manifest verifies; the record lists all


def _manifest_and_blobs(data, tmp_path, monkeypatch, capsys):
    """What `ledger --format manifest` prints for `data`, and the MANIFEST.sha256 `blobs` writes.

    The bytes are not here (this repo never holds them), so the simulation stands each document in
    with its own sha256 and hashes by reading it back: every pin whose bytes can be re-obtained
    verifies, and a U.S. Code prelim, whose page varies per request, does not. A capture pin is
    read from its capture, at its own timestamp, never from its live URL, so the stand-in answers
    there too.
    """
    xw = Crosswalk(data)
    # A document pin is one set of bytes per URL. A capture pin is one per URL and timestamp: two
    # captures of one page on different UTC days are two pins, both live (xr_src_0104 and 0114).
    by_url, by_capture = {}, {}
    for s in xw.sources.values():
        if fetchers.fixed_bytes(s.fetcher):
            ts = re.search(r"/web/(\d{14})/", s.archives[0].url).group(1)
            by_capture.setdefault((s.canonical_url, ts), set()).add(s.artifact.sha256)
        else:
            by_url.setdefault(s.canonical_url, set()).add(s.artifact.sha256)
    assert all(len(v) == 1 for v in by_url.values())
    assert all(len(v) == 1 for v in by_capture.values())

    def fetch(url, headers=None):
        (sha,) = by_url[url]
        varies = any(s.canonical_url == url and s.fetcher == "uscode" for s in xw.sources.values())
        return (b"this request's session tokens" if varies else sha.encode()), "application/pdf"

    def capture(url, *, timeout=90):
        ts, original = re.fullmatch(r"https://web\.archive\.org/web/(\d{14})id_/(.+)", url).groups()
        (sha,) = by_capture[(original, ts)]
        when = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return sha.encode(), url, {"memento-datetime": format_datetime(when, usegmt=True)}

    monkeypatch.setattr(pinmod, "sha256_hex", lambda body: body.decode("utf-8", "replace"))
    out = tmp_path / "pins"
    targets = sorted(xw.sources.values(), key=lambda s: s.xr_id)
    save_blobs(targets, out, fetch=fetch, env={}, capture_fn=capture)
    write_blob_manifest(xw.sources.values(), out)
    monkeypatch.undo()

    main(["--data-dir", str(data), "ledger", "--format", "manifest"], fetch=_fetch())
    return capsys.readouterr(), (out / "MANIFEST.sha256").read_bytes()


def test_the_ledger_manifest_is_what_pin_blobs_would_write(tmp_path, monkeypatch, capsys):
    """Over the real data dir: the manifest lists exactly the pins `pin blobs` can write."""
    printed, written = _manifest_and_blobs(DATA, tmp_path, monkeypatch, capsys)
    assert printed.out.encode() == written
    xw = Crosswalk(DATA)
    prelims = sorted(s.xr_id for s in xw.sources.values() if pinmod.bytes_vary(s))
    assert prelims and all(x in printed.err for x in prelims)
    assert not any(x in printed.out for x in prelims)
    # A pin re-keyed to its text and links keeps its bytes, and so its manifest line.
    rekeyed = sorted(
        s.xr_id for s in xw.sources.values() if s.artifact.drift_key == "text_and_links"
    )
    assert rekeyed and all(x in printed.out for x in rekeyed)


def test_the_ledger_manifest_is_what_pin_blobs_would_write_with_a_capture_pin(
    tmp_path, monkeypatch, capsys
):
    """The same, over a register holding a capture pin, which data/ need not: `blobs` reads that
    pin from its capture. It is minted by `add`, answered as Wayback answered on 2026-10-04."""
    data = tmp_path / "data"
    assert _add(data) == 0
    observed = json.loads(
        (FIXTURES / "wayback_id_dscc_served_2026-10-04.json").read_text(encoding="utf-8")
    )

    def as_observed(url, *, timeout=90):
        assert url == observed["requested_url"]
        return WB_BODY, observed["final_url"], dict(observed["headers"])

    monkeypatch.setattr("registers_crosswalk.pin._fetch_capture", as_observed)
    assert _add_capture(data) == 0
    monkeypatch.undo()
    capsys.readouterr()

    printed, written = _manifest_and_blobs(data, tmp_path, monkeypatch, capsys)
    assert printed.out.encode() == written
    names = [line.split("  ", 1)[1] for line in printed.out.splitlines()]
    assert [name.split("-", 1)[0] for name in names] == ["xr_src_0001", "xr_src_0002"]


@pytest.mark.parametrize("fmt", ["manifest", "record"])
def test_the_ledger_writes_lf_line_endings_even_when_redirected(fmt):
    # Redirected on Windows, print() wrote "\r\n" and `sha256sum -c` read the "\r" as part of each
    # filename. A real subprocess, because only a real redirected stdout translates newlines.
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "registers_crosswalk.pin",
            "--data-dir",
            str(DATA),
            "ledger",
            "--format",
            fmt,
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert out.count(b"\n") >= 54
    assert b"\r" not in out


def test_the_ledger_record_lists_every_pin_and_marks_the_prelims(capsys):
    xw = Crosswalk(DATA)
    main(["--data-dir", str(DATA), "ledger", "--format", "record"], fetch=_fetch())
    lines = capsys.readouterr().out.splitlines()
    # From the register, not a count: a constant here failed on the first run that added a pin.
    assert len(lines) == len(xw.sources)
    assert sorted(line.split("  ")[1] for line in lines) == sorted(xw.sources)
    for line in lines:
        sha, xr_id, fetched, drift_key, kind, citation = line.split("  ", 5)
        source = xw.sources[xr_id]
        assert sha == source.artifact.sha256 and drift_key == source.artifact.drift_key
        assert citation == source.citation and fetched.endswith("Z")
        assert kind == ("record-only" if drift_key == "last_amended" else "manifest")
    record_only = sorted(line.split("  ")[1] for line in lines if "  record-only  " in line)
    # The emitter's own predicate: the manifest leaves out every pin whose bytes vary per request.
    left_out = sorted(s.xr_id for s in xw.sources.values() if pinmod.bytes_vary(s))
    assert record_only == left_out


def test_ledger_since_filters_on_the_fetch_date(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    main(["--data-dir", str(tmp_path), "ledger", "--since", "2099-01-01"], fetch=_fetch())
    assert capsys.readouterr().out == ""


# ------------------------------------------------------------------- the four exit codes


def _no_wait(_seconds):
    """The retry's 30s wait, skipped: these tests are about the exit code, not the wait."""


@pytest.mark.parametrize(
    ("fetcher", "targeted"), [("fecfiling", True), ("ecfr", False), ("uscode", False)]
)
def test_check_default_takes_a_superseded_pin_only_where_its_fetcher_declares_it(
    tmp_path, capsys, fetcher, targeted
):
    # fecfiling: an amended report's original is a fixed document at its own URL, still checkable.
    # ecfr: a superseded part would read AMENDED forever. uscode: the URL serves only today's text.
    _add(tmp_path, extra=["--point-in-time", "2023-05-11"])
    _add(
        tmp_path,
        url=URL.replace("2023-01", "2023-01-revised"),
        extra=["--point-in-time", "2024-05-11", "--supersedes", "xr_src_0001"],
    )
    for path in (tmp_path / "sources").glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        record["fetcher"] = fetcher
        path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    capsys.readouterr()  # drop what `add` printed

    main(["--data-dir", str(tmp_path), "check"], fetch=_fetch(), sleep_fn=_no_wait)
    out = capsys.readouterr().out
    assert "xr_src_0002" in out  # the live pin, whatever its fetcher
    assert ("xr_src_0001" in out) is targeted


def test_check_default_skips_a_merged_loser_even_where_superseded_pins_are_checked(
    tmp_path, capsys
):
    # A merged_into loser was wrong, not old: CHECK_SUPERSEDED must not bring it back.
    _add(tmp_path)
    _add(tmp_path, url=URL.replace("2023-01", "2023-01-dup"), citation="FEC AO 2023-01 dup")
    for path in (tmp_path / "sources").glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        record["fetcher"] = "fecfiling"
        if record["xr_id"] == "xr_src_0002":
            record["merged_into"] = "xr_src_0001"
        path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    capsys.readouterr()  # drop what `add` printed

    main(["--data-dir", str(tmp_path), "check"], fetch=_fetch(), sleep_fn=_no_wait)
    out = capsys.readouterr().out
    assert "xr_src_0001" in out
    assert "xr_src_0002" not in out


def test_exit_3_when_the_transport_fails(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()

    def boom(url, headers=None):
        raise TimeoutError("read timed out")

    assert main(["--data-dir", str(tmp_path), "check"], fetch=boom, sleep_fn=_no_wait) == 3
    assert "FETCH_FAILED" in capsys.readouterr().out


def test_exit_3_when_what_came_back_is_not_the_document(tmp_path, capsys):
    # A 200 that is not the document reads as the document not reached, never as a changed one,
    # and its row names what was served.
    _add(tmp_path)
    capsys.readouterr()
    page = sorted(FIXTURES.glob("uscode_maintenance_title52_section30116_*.html"))[-1].read_bytes()
    served = _fetch(body=page, media_type="text/html")
    assert main(["--data-dir", str(tmp_path), "check"], fetch=served, sleep_fn=_no_wait) == 3
    out = capsys.readouterr().out
    assert "FETCH_FAILED xr_src_0001  FEC Advisory Opinion 2023-01" in out
    assert (
        'served text/html "Under Maintenance" (14,617 bytes), not the document: a PDF starts '
        "%PDF- (retried once after 30s)"
    ) in out


def test_transport_failure_does_not_read_as_drift(tmp_path, capsys):
    # The whole point of splitting 3 from 1: an unreachable endpoint must never be reported as a
    # changed document, because the two demand opposite responses.
    _add(tmp_path)
    capsys.readouterr()

    def boom(url, headers=None):
        raise ConnectionRefusedError("refused")

    assert main(["--data-dir", str(tmp_path), "check"], fetch=boom, sleep_fn=_no_wait) == 3
    out = capsys.readouterr().out
    assert "DRIFT" not in out


def test_key_missing_outranks_a_transport_failure(tmp_path, monkeypatch, capsys):
    # Two pins, two different problems: fix the environment before chasing the network.
    monkeypatch.setenv("GOVINFO_API_KEY", "SECRET")
    summary = {
        "title": "t",
        "dateIssued": "2024-01-08",
        "download": {"pdfLink": "https://www.govinfo.gov/content/pkg/X/pdf/x.pdf"},
    }

    def setup_fetch(url, headers=None):
        if "api.govinfo.gov" in url:
            return json.dumps(summary).encode(), "application/json"
        return BODY, "application/pdf"

    assert (
        main(["--data-dir", str(tmp_path), "add", "govinfo", "--package", "P"], fetch=setup_fetch)
        == 0
    )
    _add(tmp_path)
    capsys.readouterr()
    _move_govinfo_pin_to_the_api_host(tmp_path)
    monkeypatch.delenv("GOVINFO_API_KEY")

    def boom(url, headers=None):
        raise TimeoutError("read timed out")

    assert main(["--data-dir", str(tmp_path), "check", "--all"], fetch=boom, sleep_fn=_no_wait) == 2
    out = capsys.readouterr().out
    assert "KEY_MISSING" in out and "FETCH_FAILED" in out


def test_transport_failure_outranks_drift(tmp_path, capsys):
    _add(tmp_path)
    _add(tmp_path, url=URL.replace("2023-01", "2023-02"), citation="AO 2023-02")
    capsys.readouterr()

    def mixed(url, headers=None):
        if "2023-02" in url:
            raise TimeoutError("read timed out")
        return b"%PDF-1.4 changed", "application/pdf"

    assert (
        main(["--data-dir", str(tmp_path), "check", "--all"], fetch=mixed, sleep_fn=_no_wait) == 3
    )


def test_check_retries_a_transport_failure_once_before_reporting(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    answers = [TimeoutError("read timed out")]

    def flaky(url, headers=None):
        if answers:
            raise answers.pop()
        return BODY, "application/pdf"

    slept = []
    assert main(["--data-dir", str(tmp_path), "check"], fetch=flaky, sleep_fn=slept.append) == 0
    assert slept == [30.0]
    assert "FETCH_FAILED" not in capsys.readouterr().out


def test_clean_run_still_exits_0(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch()) == 0


# ------------------------------------------------- the two drift rows (archived vs not)


def _archive_the_pin(tmp_path, xr_id="xr_src_0001"):
    p = tmp_path / "sources" / f"{xr_id}.json"
    record = json.loads(p.read_text(encoding="utf-8"))
    record["archives"] = [{"service": "wayback", "url": "https://web.archive.org/web/1/x"}]
    p.write_text(json.dumps(record), encoding="utf-8")


def test_drift_row_on_an_unarchived_pin_says_unrecoverable(tmp_path, capsys):
    _add(tmp_path)
    capsys.readouterr()
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch(body=b"%PDF-1.4 changed")) == 1
    out = capsys.readouterr().out
    assert "DRIFT unrecoverable (no archive)" in out


def test_drift_row_on_an_archived_pin_is_plain_drift(tmp_path, capsys):
    _add(tmp_path)
    _archive_the_pin(tmp_path)
    capsys.readouterr()
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch(body=b"%PDF-1.4 changed")) == 1
    out = capsys.readouterr().out
    assert "DRIFT " in out
    assert "unrecoverable" not in out


def test_the_archive_distinction_does_not_move_the_exit_code(tmp_path, capsys):
    # Same severity, different recoverability. Exit 1 either way.
    _add(tmp_path)
    capsys.readouterr()
    unarchived_code = main(
        ["--data-dir", str(tmp_path), "check"], fetch=_fetch(body=b"%PDF-1.4 changed")
    )
    _archive_the_pin(tmp_path)
    capsys.readouterr()
    archived_code = main(
        ["--data-dir", str(tmp_path), "check"], fetch=_fetch(body=b"%PDF-1.4 changed")
    )
    assert unarchived_code == archived_code == 1


# ------------------------------- add must never write a record the read path rejects


def test_add_refuses_cited_in_without_archive(tmp_path, capsys):
    assert _add(tmp_path, extra=["--cited-in", "vi:vi_conflict_0001"]) == 1
    assert "cited sources must carry an archive copy; pass --archive" in capsys.readouterr().err
    assert not (tmp_path / "sources").exists()


def test_add_refuses_cited_in_without_archive_before_fetching(tmp_path):
    # Refused up front: the fetch never happens, because no answer it could give would help.
    def boom(url, headers=None):
        raise AssertionError("must not fetch")

    assert _add(tmp_path, extra=["--cited-in", "vi:vi_conflict_0001"], fetch=boom) == 1


def test_add_refuses_a_uscode_pin_without_archive(tmp_path, capsys):
    # uscode sets REQUIRES_ARCHIVE: its canonical URL serves whatever is current, so once the
    # section moves only the archive copy can reproduce what was pinned.
    def boom(url, headers=None):
        raise AssertionError("must not fetch")

    code = main(
        ["--data-dir", str(tmp_path), "add", "uscode", "--title", "52", "--section", "30116"],
        fetch=boom,
        archive_fn=_ok_archive,
    )
    assert code == 1
    assert "uscode pins must carry an archive copy; pass --archive" in capsys.readouterr().err
    assert not (tmp_path / "sources").exists()


def test_add_writes_a_uscode_pin_when_archive_is_passed(tmp_path):
    page = (Path(__file__).parent / "fixtures").glob("uscode_page_title1_section1_*.html")
    body = sorted(page)[-1].read_bytes()
    code = main(
        [
            "--data-dir",
            str(tmp_path),
            "add",
            "uscode",
            "--title",
            "52",
            "--section",
            "30116",
            "--archive",
        ],  # fmt: skip
        fetch=lambda u, h=None: (body, "text/html"),
        archive_fn=_ok_archive,
    )
    assert code == 0
    record = json.loads((tmp_path / "sources" / "xr_src_0001.json").read_text(encoding="utf-8"))
    assert record["artifact"]["drift_key"] == "last_amended"
    assert record["artifact"]["drift_value"] == "2012-12-28"
    assert record["archives"][0]["url"] == ARCHIVED.url


def test_cited_in_does_not_imply_archive(tmp_path, capsys):
    # The refusal is the point. Silently archiving on the caller's behalf would hide a step that
    # has its own failure mode.
    _add(tmp_path, extra=["--cited-in", "vi:vi_conflict_0001"], archive_fn=_ok_archive)
    assert not (tmp_path / "sources").exists()
    assert "pass --archive" in capsys.readouterr().err


def test_add_writes_nothing_when_the_archive_step_fails(tmp_path, capsys):
    assert _add(tmp_path, extra=["--archive"], archive_fn=_failing_archive) == 1
    err = capsys.readouterr().err
    assert "archive step failed" in err
    assert URL in err  # names what could not be archived
    assert not (tmp_path / "sources").exists()


def test_add_succeeds_when_citing_with_a_working_archive(tmp_path):
    assert _add(tmp_path, extra=["--archive", "--cited-in", "vi:vi_conflict_0001"]) == 0
    written = json.loads((tmp_path / "sources/xr_src_0001.json").read_text(encoding="utf-8"))
    assert written["cited_in"][0]["local_id"] == "vi_conflict_0001"
    assert written["archives"][0]["url"] == ARCHIVED.url


def test_duplicate_costs_no_fetch_and_no_archive(tmp_path, capsys):
    # The early duplicate_of() check earns its keep here: re-pinning a version we already hold
    # must not download the document again, and must not send a Save Page Now request to
    # archive.org for a URL that is already pinned.
    calls = {"fetch": 0, "archive": 0}

    def counting_fetch(url, headers=None):
        calls["fetch"] += 1
        return BODY, "application/pdf"

    def counting_archive(url, **_):
        calls["archive"] += 1
        return ARCHIVED

    assert (
        _add(tmp_path, extra=["--archive"], fetch=counting_fetch, archive_fn=counting_archive) == 0
    )
    assert calls == {"fetch": 1, "archive": 1}
    capsys.readouterr()

    assert (
        _add(tmp_path, extra=["--archive"], fetch=counting_fetch, archive_fn=counting_archive) == 1
    )
    assert calls == {"fetch": 1, "archive": 1}  # unchanged: nothing was requested
    assert "is already pinned as xr_src_0001" in capsys.readouterr().err
    assert _sources(tmp_path) == ["xr_src_0001.json"]


def test_everything_add_writes_can_be_read_back(tmp_path, capsys):
    # The property the pre-write check exists to guarantee, asserted end to end.
    _add(tmp_path, extra=["--archive", "--cited-in", "vi:vi_conflict_0001"])
    _add(tmp_path, url=URL.replace("2023-01", "2023-02"), citation="AO 2023-02")
    capsys.readouterr()
    assert main(["--data-dir", str(tmp_path), "ledger"], fetch=_fetch()) == 0
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_fetch()) == 0


# -------------------------- the second duplicate rule: one live pin per (citation, drift value)

FIXTURES = Path(__file__).parent / "fixtures"
USCODE_PAGE = sorted(FIXTURES.glob("uscode_page_title1_section1_*.html"))[-1].read_bytes()


def _later_currency_date(page: bytes) -> bytes:
    """The capture re-served with OLRC's site-wide date advanced and the credit untouched.

    That is the whole footgun. "Laws in effect on" moves every few days for sections nobody
    amended, so the (canonical_url, point_in_time) rule sees a new version where there is none.
    """
    moved = page.replace(
        b"laws in effect on September 17, 2026", b"laws in effect on December 1, 2026", 1
    )
    assert moved != page
    return moved


def _amended_source_credit(page: bytes) -> bytes:
    """The capture re-served with a law spliced into the source credit: a real amendment.

    Same splice as tests/test_pin.py uses — the credit's text is broken up by <a> and
    <statuteAtLarge> tags, so the entry goes in just before the element closes.
    """
    start = page.index(b'class="source-credit"')
    end = page.index(b"</p>", start)
    return page[:end] + b"; Pub. L. 119-40, Mar. 4, 2026" + page[end:]


def _add_uscode(tmp_path, body, *, extra=(), archive_fn=_ok_archive, fetch=None):
    def serve(url, headers=None):
        return body, "text/html"

    argv = [
        "--data-dir",
        str(tmp_path),
        "add",
        "uscode",
        "--title",
        "1",
        "--section",
        "1",
        "--archive",
        *extra,
    ]
    return main(argv, fetch=fetch or serve, archive_fn=archive_fn)


def test_add_refuses_a_second_live_pin_of_an_unchanged_section(tmp_path, capsys):
    # The footgun end to end: pin the section, wait for OLRC to republish, run the same `add`
    # again. The URL is unchanged and the date moved, so the URL rule waves it through; the
    # section was never amended, so this is one document about to be pinned twice.
    assert _add_uscode(tmp_path, USCODE_PAGE) == 0
    capsys.readouterr()

    def must_not_archive(url, **_):
        raise AssertionError("archive was called")

    code = _add_uscode(tmp_path, _later_currency_date(USCODE_PAGE), archive_fn=must_not_archive)
    assert code == 1
    err = capsys.readouterr().err
    assert "1 U.S.C. § 1 with last_amended 2012-12-28 is already pinned as xr_src_0001" in err
    assert "pass --supersedes xr_src_0001 to chain a new pin anyway" in err
    assert _sources(tmp_path) == ["xr_src_0001.json"]


def test_supersedes_is_how_you_re_pin_an_unchanged_section_on_purpose(tmp_path):
    # The override falls out of the definition rather than being a flag: naming the pin makes it
    # not live, so the collision is gone. No --force, no --allow-duplicate.
    assert _add_uscode(tmp_path, USCODE_PAGE) == 0
    captures = []

    def counting_archive(url, **_):
        captures.append(url)
        return ARCHIVED

    code = _add_uscode(
        tmp_path,
        _later_currency_date(USCODE_PAGE),
        extra=["--supersedes", "xr_src_0001"],
        archive_fn=counting_archive,
    )
    assert code == 0
    written = json.loads((tmp_path / "sources/xr_src_0002.json").read_text(encoding="utf-8"))
    assert written["supersedes"] == "xr_src_0001"
    assert written["point_in_time"] == "2026-12-01"
    assert len(captures) == 1


def test_an_amended_section_needs_no_supersedes(tmp_path):
    # The credit gained a law, so the document really did change: a new version, not a duplicate.
    # The currency date moves with it, because OLRC republishing is what carried the amendment in.
    assert _add_uscode(tmp_path, USCODE_PAGE) == 0
    amended = _amended_source_credit(_later_currency_date(USCODE_PAGE))
    assert _add_uscode(tmp_path, amended) == 0
    written = json.loads((tmp_path / "sources/xr_src_0002.json").read_text(encoding="utf-8"))
    assert written["artifact"]["drift_value"] == "2026-03-04"
    assert written["supersedes"] is None


def test_the_url_rule_still_fires_first_and_before_the_hashing_fetch(tmp_path, capsys):
    # Both rules on the table at once: same URL, same date, same document. The URL rule is the
    # cheaper one and keeps its place — it answers before pin() fetches the bytes to hash, and
    # before anything is archived.
    calls = {"fetch": 0, "archive": 0}

    def counting_fetch(url, headers=None):
        calls["fetch"] += 1
        return USCODE_PAGE, "text/html"

    def counting_archive(url, **_):
        calls["archive"] += 1
        return ARCHIVED

    first = _add_uscode(tmp_path, USCODE_PAGE, fetch=counting_fetch, archive_fn=counting_archive)
    assert first == 0
    # spec() reads the currency date, then pin() fetches the bytes it hashes.
    assert calls == {"fetch": 2, "archive": 1}
    capsys.readouterr()

    code = _add_uscode(tmp_path, USCODE_PAGE, fetch=counting_fetch, archive_fn=counting_archive)
    assert code == 1
    assert "at point_in_time 2026-09-17 is already pinned as xr_src_0001" in capsys.readouterr().err
    # only spec()'s read: no second hashing fetch, no capture requested
    assert calls == {"fetch": 3, "archive": 1}
    assert _sources(tmp_path) == ["xr_src_0001.json"]


# ------------------------------------------------- `pin archive`: the other half of --archive


CAPTURE = ArchiveCopy(
    service="wayback",
    url="https://web.archive.org/web/20260920190851/x",
    captured_at=datetime(2026, 9, 20, 19, 8, 51, tzinfo=UTC),
)


def _record(tmp_path, xr_id="xr_src_0001"):
    return json.loads((tmp_path / "sources" / f"{xr_id}.json").read_text(encoding="utf-8"))


def _archive(tmp_path, xr_id="xr_src_0001", archive_fn=None):
    def capturing(url, **_):
        return CAPTURE

    return main(
        ["--data-dir", str(tmp_path), "archive", xr_id],
        fetch=_fetch(),
        archive_fn=archive_fn or capturing,
    )


def test_archive_adds_a_capture_to_a_pin_that_has_none(tmp_path, capsys):
    assert _add(tmp_path) == 0  # `add` with no --archive: a pin, unarchived
    capsys.readouterr()
    assert _record(tmp_path)["archives"] == []

    assert _archive(tmp_path) == 0
    out = capsys.readouterr().out
    assert "archived xr_src_0001: https://web.archive.org/web/20260920190851/x" in out
    # the ledger is reprinted with the archive on it, which is the point of doing this at all
    assert "Archive: https://web.archive.org/web/20260920190851/x" in out

    archives = _record(tmp_path)["archives"]
    assert archives == [
        {
            "service": "wayback",
            "url": "https://web.archive.org/web/20260920190851/x",
            "captured_at": "2026-09-20T19:08:51Z",
        }
    ]


def test_archive_is_handed_the_artifact_hash_so_a_matching_capture_is_reused(tmp_path, capsys):
    """Same reuse-or-capture path `add` uses: one implementation, not two."""
    assert _add(tmp_path) == 0
    capsys.readouterr()
    seen = {}

    def archive_fn(url, *, expected=None):
        seen["url"] = url
        seen["expected"] = expected
        return CAPTURE

    assert _archive(tmp_path, archive_fn=archive_fn) == 0
    assert seen["url"] == URL
    assert seen["expected"] == ExpectedDrift("manual", "sha256", sha256_hex(BODY))


def test_archive_changes_only_the_archives_field(tmp_path, capsys):
    """An amendment to one fact, not a re-serialisation of the record.

    The record on disk is deliberately perturbed first — its keys are reordered, which is valid
    JSON and loads identically — because a re-serialisation would snap the order back to the
    model's and this test would otherwise pass whether or not the write was surgical. With the
    perturbation it can tell the two apart, which is the whole claim being made.
    """
    assert _add(tmp_path) == 0
    capsys.readouterr()
    path = tmp_path / "sources" / "xr_src_0001.json"

    original = json.loads(path.read_text(encoding="utf-8"))
    shuffled = {k: original[k] for k in reversed(list(original))}
    path.write_text(json.dumps(shuffled, indent=2) + "\n", encoding="utf-8")
    before = json.loads(path.read_text(encoding="utf-8"))
    assert list(before) != list(original)  # the perturbation took

    assert _archive(tmp_path) == 0
    after = json.loads(path.read_text(encoding="utf-8"))

    # same keys in the same (perturbed) order: nothing was re-serialised
    assert list(after) == list(before)
    assert after["archives"] != before["archives"]
    for key in before:
        if key != "archives":
            assert after[key] == before[key], key


def test_archive_refuses_a_pin_that_already_has_one(tmp_path, capsys):
    assert _add(tmp_path, extra=("--archive",)) == 0
    capsys.readouterr()
    before = _record(tmp_path)

    def must_not_archive(url, **_):
        raise AssertionError("archive was called for a pin that already has one")

    assert _archive(tmp_path, archive_fn=must_not_archive) == 1
    err = capsys.readouterr().err
    assert "xr_src_0001 already has an archive copy: https://web.archive.org/web/1/x" in err
    assert _record(tmp_path) == before  # and nothing was written


def test_archive_refuses_an_unknown_id(tmp_path, capsys):
    assert _add(tmp_path) == 0
    capsys.readouterr()
    assert _archive(tmp_path, xr_id="xr_src_0404") == 1
    assert "unknown source 'xr_src_0404'" in capsys.readouterr().err


def test_archive_reports_the_reason_when_the_capture_fails(tmp_path, capsys):
    assert _add(tmp_path) == 0
    capsys.readouterr()
    before = _record(tmp_path)

    def failing(url, **_):
        return ArchiveFailure("HTTP 429 from the Wayback Machine for " + url)

    assert _archive(tmp_path, archive_fn=failing) == 1
    err = capsys.readouterr().err
    assert err.strip() == ("archive step failed: HTTP 429 from the Wayback Machine for " + URL)
    assert _record(tmp_path) == before  # a failed capture writes nothing


def test_archive_keeps_the_old_wording_for_an_archiver_with_no_reason(tmp_path, capsys):
    assert _add(tmp_path) == 0
    capsys.readouterr()
    assert _archive(tmp_path, archive_fn=_failing_archive) == 1
    err = capsys.readouterr().err
    assert f"archive step failed: no capture returned for {URL}" in err


def test_archive_does_not_re_fetch_the_document(tmp_path, capsys):
    """It amends a record; it does not re-pin one. The bytes are not read again."""
    assert _add(tmp_path) == 0
    capsys.readouterr()

    def must_not_fetch(url, headers=None):
        raise AssertionError("the document was re-fetched")

    def capturing(url, **_):
        return CAPTURE

    assert (
        main(
            ["--data-dir", str(tmp_path), "archive", "xr_src_0001"],
            fetch=must_not_fetch,
            archive_fn=capturing,
        )
        == 0
    )


def test_an_archived_record_still_loads(tmp_path, capsys):
    """The file this writes has to be readable by everything downstream of it."""
    assert _add(tmp_path) == 0
    capsys.readouterr()
    assert _archive(tmp_path) == 0
    xw = Crosswalk(tmp_path)
    source = xw.sources["xr_src_0001"]
    assert source.archives[0].url == "https://web.archive.org/web/20260920190851/x"
    assert source.archives[0].captured_at == datetime(2026, 9, 20, 19, 8, 51, tzinfo=UTC)


# ------------------------------------------------- `pin note`: restate a label, offline


def _note(tmp_path, text, xr_id="xr_src_0001"):
    def must_not_fetch(url, headers=None):
        raise AssertionError("pin note fetched something")

    def must_not_archive(url, **_):
        raise AssertionError("pin note asked for a capture")

    return main(
        ["--data-dir", str(tmp_path), "note", xr_id, text],
        fetch=must_not_fetch,
        archive_fn=must_not_archive,
    )


def test_note_sets_the_notes_field_offline(tmp_path, capsys):
    assert _add(tmp_path) == 0
    capsys.readouterr()
    assert _note(tmp_path, "the advisory opinion itself") == 0
    assert "noted xr_src_0001: the advisory opinion itself" in capsys.readouterr().out
    assert _record(tmp_path)["notes"] == "the advisory opinion itself"
    assert Crosswalk(tmp_path).sources["xr_src_0001"].notes == "the advisory opinion itself"


def test_note_replaces_an_existing_note(tmp_path, capsys):
    assert _add(tmp_path, extra=("--notes", "old label")) == 0
    capsys.readouterr()
    assert _record(tmp_path)["notes"] == "old label"
    assert _note(tmp_path, "new label") == 0
    assert _record(tmp_path)["notes"] == "new label"


def test_note_changes_only_the_notes_field(tmp_path, capsys):
    """Same proof as `test_archive_changes_only_the_archives_field`: keys perturbed first, so a
    re-serialisation would snap them back and the test could tell."""
    assert _add(tmp_path, extra=("--notes", "old label")) == 0
    capsys.readouterr()
    path = tmp_path / "sources" / "xr_src_0001.json"

    original = json.loads(path.read_text(encoding="utf-8"))
    shuffled = {k: original[k] for k in reversed(list(original))}
    path.write_text(json.dumps(shuffled, indent=2) + "\n", encoding="utf-8")
    before = json.loads(path.read_text(encoding="utf-8"))
    assert list(before) != list(original)  # the perturbation took

    assert _note(tmp_path, "new label") == 0
    after = json.loads(path.read_text(encoding="utf-8"))

    # same keys in the same (perturbed) order: nothing was re-serialised
    assert list(after) == list(before)
    assert after["notes"] == "new label"
    for key in before:
        if key != "notes":
            assert after[key] == before[key], key


def test_note_leaves_non_ascii_as_written(tmp_path, capsys):
    """`add` writes `§` as itself; a one-key amendment must not re-escape it to `\\u00a7`, or the
    diff of a note carries a citation line that did not change."""
    assert _add(tmp_path) == 0
    capsys.readouterr()
    assert _note(tmp_path, "the companion to 52 U.S.C. § 30118") == 0
    text = (tmp_path / "sources" / "xr_src_0001.json").read_text(encoding="utf-8")
    assert "§ 30118" in text
    assert "\\u00a7" not in text


def test_note_refuses_an_unknown_id(tmp_path, capsys):
    assert _add(tmp_path) == 0
    capsys.readouterr()
    assert _note(tmp_path, "x", xr_id="xr_src_0404") == 1
    assert "unknown source 'xr_src_0404'" in capsys.readouterr().err


def test_note_refuses_an_empty_label(tmp_path, capsys):
    assert _add(tmp_path, extra=("--notes", "keep me")) == 0
    capsys.readouterr()
    before = _record(tmp_path)
    assert _note(tmp_path, "   ") == 1
    assert "a note must not be empty" in capsys.readouterr().err
    assert _record(tmp_path) == before  # nothing written


# --------------------------------------------------------------- capture pins (`add wayback`)

WB_URL = "https://www.dscc.org/article/dscc-statement-on-maine-senate-race-2/"
WB_TS = "20260707001827"
WB_BODY = b"<html>the statement as captured</html>"
WB_CITATION = "DSCC, Statement on Maine Senate Race, 2026-07-06"


def _no_live(url, headers=None):
    raise AssertionError(f"a capture pin fetched its live URL {url}")


def _no_archive(url, **_):
    raise AssertionError(f"asked Wayback to archive {url}")


def _add_capture(data, *extra, url=WB_URL, timestamp=WB_TS, citation=WB_CITATION):
    argv = [
        "--data-dir",
        str(data),
        "add",
        "wayback",
        "--url",
        url,
        "--timestamp",
        timestamp,
        "--citation",
        citation,
        "--title",
        "DSCC Statement on Maine Senate Race",
        "--publisher",
        "Democratic Senatorial Campaign Committee",
        "--published-at",
        "2026-07-06",
        "--credibility",
        "1",
        *extra,
    ]
    return main(argv, fetch=_no_live, archive_fn=_no_archive)


def test_add_wayback_pins_the_capture_and_attaches_it_as_the_archive(tmp_path, monkeypatch, capsys):
    calls = []
    _wayback(monkeypatch, {WB_TS: WB_BODY}, calls=calls)
    assert _add_capture(tmp_path) == 0
    record = json.loads((tmp_path / "sources" / "xr_src_0001.json").read_text(encoding="utf-8"))
    assert record["fetcher"] == "wayback"
    assert record["canonical_url"] == WB_URL
    assert record["artifact"]["sha256"] == sha256_hex(WB_BODY)
    assert record["point_in_time"] == "2026-07-07"
    assert record["grade"] == {"reliability": "B", "credibility": 1}
    assert record["archives"] == [
        {
            "service": "wayback",
            "url": f"https://web.archive.org/web/{WB_TS}/{WB_URL}",
            "captured_at": "2026-07-07T00:18:27Z",
        }
    ]
    assert calls == [f"https://web.archive.org/web/{WB_TS}id_/{WB_URL}"]  # one request
    out = capsys.readouterr().out
    assert "Wayback capture of 2026-07-07 00:18:27 UTC, retrieved " in out
    assert f"  Archive: https://web.archive.org/web/{WB_TS}/{WB_URL}" in out


def test_add_wayback_refuses_archive_before_asking_wayback_anything(tmp_path, monkeypatch, capsys):
    calls = []
    _wayback(monkeypatch, {WB_TS: WB_BODY}, calls=calls)
    assert _add_capture(tmp_path, "--archive") == 1
    assert "a wayback pin is its own archive copy" in capsys.readouterr().err
    assert calls == []
    assert not (tmp_path / "sources").exists() or _sources(tmp_path) == []


def test_add_wayback_refuses_a_timestamp_wayback_serves_as_another(tmp_path, monkeypatch, capsys):
    _wayback(monkeypatch, {"20260708162125": WB_BODY}, redirect={WB_TS: "20260708162125"})
    assert _add_capture(tmp_path) == 1
    err = capsys.readouterr().err
    assert f"{WB_CITATION}: Wayback served 20260708162125 for {WB_TS}; nothing pinned" in err
    assert not (tmp_path / "sources").exists() or _sources(tmp_path) == []


def test_add_wayback_can_be_cited_without_archive(tmp_path, monkeypatch):
    # The capture is the archive copy the load path asks a cited pin for.
    _wayback(monkeypatch, {WB_TS: WB_BODY})
    assert _add_capture(tmp_path, "--cited-in", "vi:vi_conflict_0001") == 0
    record = Crosswalk(tmp_path).sources["xr_src_0001"]
    assert [ref.local_id for ref in record.cited_in] == ["vi_conflict_0001"]
    assert len(record.archives) == 1


def test_check_reports_a_capture_pin_fixed_and_fetches_nothing(tmp_path, monkeypatch, capsys):
    _wayback(monkeypatch, {WB_TS: WB_BODY})
    _add_capture(tmp_path)
    capsys.readouterr()
    calls = []
    _wayback(monkeypatch, {}, calls=calls)  # any read of the capture would now fail
    assert main(["--data-dir", str(tmp_path), "check"], fetch=_no_live) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[:2] == ["FIXED", "xr_src_0001"]
    assert lines[1].strip() == pinmod.FIXED_DETAIL
    assert calls == []
    assert main(["--data-dir", str(tmp_path), "check", "--json"], fetch=_no_live) == 0
    assert [r["status"] for r in json.loads(capsys.readouterr().out)] == ["fixed"]


def test_blobs_reads_a_capture_pin_from_its_capture(tmp_path, monkeypatch, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    _wayback(monkeypatch, {WB_TS: WB_BODY})
    _add_capture(data)
    capsys.readouterr()
    calls = []
    _wayback(monkeypatch, {WB_TS: WB_BODY}, calls=calls)
    argv = ["--data-dir", str(data), "blobs", "--out", str(out)]
    assert main(argv, fetch=_no_live, sleep_fn=lambda _s: None) == 0
    assert calls == [f"https://web.archive.org/web/{WB_TS}id_/{WB_URL}"]
    assert (out / _name(data, "xr_src_0001")).read_bytes() == WB_BODY


def test_blobs_paces_capture_reads_and_asks_nothing_after_a_429(tmp_path, monkeypatch, capsys):
    data, out = tmp_path / "data", tmp_path / "pins"
    pages = [f"https://example.org/statement-{n}/" for n in (1, 2, 3)]
    _wayback(monkeypatch, {WB_TS: WB_BODY})
    for n, page in enumerate(pages, 1):
        assert _add_capture(data, url=page, citation=f"Statement {n}") == 0
    capsys.readouterr()
    calls, sleeps = [], []

    def fetch_capture(url, *, timeout=90):
        calls.append(url)
        if len(calls) == 2:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        when = datetime.strptime(WB_TS, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return WB_BODY, url, {"memento-datetime": format_datetime(when, usegmt=True)}

    monkeypatch.setattr("registers_crosswalk.pin._fetch_capture", fetch_capture)
    argv = ["--data-dir", str(data), "blobs", "--out", str(out)]
    assert main(argv, fetch=_no_live, sleep_fn=sleeps.append) == 1
    assert len(calls) == 2  # the third pin is never asked about
    assert sleeps == [pinmod._ARCHIVE_GAP]  # noqa: SLF001 - one gap, between the two reads
    printed = capsys.readouterr().out
    assert "WRITTEN      xr_src_0001" in printed
    assert "Wayback answered HTTP 429" in printed
    assert "not asked: Wayback answered 429 at xr_src_0002 in this run" in printed


# A real child process, as the CLI runs, with the capture fetch stubbed in the child so nothing
# touches the network. `main()` has no handler for an HTTP error raised during `add`, for any
# fetcher, so the operator sees Python's own report of it: today a traceback whose last line
# names the 429, and exit status 1.
_WAYBACK_ANSWERS_429 = """\
import sys
import urllib.error

import registers_crosswalk.pin as pin


def refuse(url, *, timeout=90):
    print("ASKED", url, file=sys.stderr)
    raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)


pin._fetch_capture = refuse
sys.exit(pin.main(sys.argv[1:]))
"""


def test_add_wayback_on_a_429_writes_nothing_names_the_429_and_asks_once(tmp_path):
    argv = ["--data-dir", str(tmp_path), "add", "wayback", "--url", WB_URL]
    argv += ["--timestamp", WB_TS, "--citation", WB_CITATION, "--title", "T"]
    done = subprocess.run(
        [sys.executable, "-c", _WAYBACK_ANSWERS_429, *argv],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode != 0
    assert "429" in done.stderr.strip().splitlines()[-1]
    assert done.stderr.count("ASKED ") == 1  # one request, no retry
    assert done.stdout == ""
    assert not (tmp_path / "sources").exists()  # no record, not even its directory

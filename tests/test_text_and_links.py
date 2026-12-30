"""The `text_and_links` drift key, and `pin rekey`, which moves a manual HTML pin onto it offline.

The rule is the one checks-1228's textdiff.py and hrefdiff.py applied to the eight pages read on
2026-12-29: visible text by block, and the href of every <a> in document order with a query that
only carries an asset version left out.
"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from registers_crosswalk import fetchers
from registers_crosswalk.fetchers import manual
from registers_crosswalk.models import Source
from registers_crosswalk.pin import (
    ExpectedDrift,
    bytes_vary,
    check,
    main,
    manifest_name,
    sha256_hex,
    to_manifest_line,
    to_record_line,
)
from registers_crosswalk.registry import Crosswalk
from registers_crosswalk.status import TEXT_LINE, render_html

REPO = Path(__file__).resolve().parents[1]
URL = "https://ethics.house.gov/press-releases/statement-regarding-representative-x/"

PAGE = b"""<!doctype html><html><head><meta charset="utf-8"><title>Statement</title>
<link rel="stylesheet" href="/wp-content/themes/ethics/style.css?ver=db15ae06fc">
<style>.x{color:red}</style><script>var nonce = "a1b2";</script></head>
<body><nav><a href="/">Home</a> <a href="/press-releases/">Press</a></nav>
<main><h1>Statement of the Chairman</h1><p>The Committee   voted
  to establish an Investigative Subcommittee.</p>
<!-- build 4411 --><p>Contact: <a href="mailto:press@example.gov">press</a>
<a href="/files/statement.pdf?ver=6dc067a8e4">PDF</a></p></main>
<footer>Ron DeSantis, Governor<br>Cord Byrd, Secretary of State</footer></body></html>"""

LINES = [
    "Statement",
    "Home Press",
    "Statement of the Chairman",
    "The Committee voted to establish an Investigative Subcommittee.",
    "Contact: press PDF",
    "Ron DeSantis, Governor",
    "Cord Byrd, Secretary of State",
]
LINKS = ["/", "/press-releases/", "mailto:press@example.gov", "/files/statement.pdf"]

# The same page as a later request served it: a new nonce, a new theme version, a new build
# comment, other whitespace. Its text and its links' targets are the same.
CHURNED = (
    PAGE.replace(b'"a1b2"', b'"f9e8"')
    .replace(b"?ver=db15ae06fc", b"?ver=6ec1e1a6e6")
    .replace(b"?ver=6dc067a8e4", b"?ver=7f1731156c")
    .replace(b"build 4411", b"build 4502")
    .replace(b"<main><h1>", b"<main>\n\n  <h1>")
)
# The change 0165 and 0166 showed on 2026-12-29, in the footer and nowhere else.
FOOTER = PAGE.replace(
    b"Cord Byrd, Secretary of State", b"Jennifer Kennedy, Interim Secretary of State"
)


# ------------------------------------------------------------------------------------- the rule


def test_a_page_reads_as_its_visible_lines_and_its_links_targets():
    assert manual.text_and_links_of(PAGE) == (LINES, LINKS)


@pytest.mark.parametrize("tag", ["script", "style", "noscript", "template", "svg"])
def test_each_hidden_element_is_dropped(tag):
    page = f"<p>kept</p><{tag}>hidden <b>too</b></{tag}><p>after</p>".encode()
    assert manual.text_and_links_of(page)[0] == ["kept", "after"]


def test_a_comment_is_dropped():
    assert manual.text_and_links_of(b"<p>a<!-- not this -->b</p>")[0] == ["ab"]


def test_character_references_are_decoded():
    page = b"<p>AT&amp;T &sect; 30116 &#8217;s</p>"
    assert manual.text_and_links_of(page)[0] == ["AT&T \u00a7 30116 \u2019s"]


def test_a_line_breaks_at_every_block_boundary_and_nowhere_else():
    page = b"<div>one <span>two</span><br>three<li>four</li><td>five</td></div>"
    assert manual.text_and_links_of(page)[0] == ["one two", "three", "four", "five"]


def test_whitespace_inside_a_line_collapses_and_empty_lines_drop():
    page = b"<p>  a \n\t b  </p><p> </p><p>\n</p><p>c</p>"
    assert manual.text_and_links_of(page)[0] == ["a b", "c"]


def test_the_charset_the_page_declares_is_the_one_it_is_read_in():
    declared = b'<meta charset="windows-1252"><p>Members\x92 votes</p>'
    assert manual.text_and_links_of(declared)[0] == ["Members\u2019 votes"]
    undeclared = b"<p>Members\x92 votes</p>"  # UTF-8, with replacement
    assert manual.text_and_links_of(undeclared)[0] == ["Members\ufffd votes"]


@pytest.mark.parametrize(
    ("href", "read"),
    [
        ("/style.css?ver=db15ae06fc", "/style.css"),
        ("/css/style.css?v=2.19", "/css/style.css"),
        ("/a?version=1.2&v=3", "/a"),
        ("/page?ver=1#top", "/page#top"),
        (" /padded/ ", "/padded/"),
        # Any other query is compared whole, a version beside it included.
        ("BillSearch.aspx?sid=last", "BillSearch.aspx?sid=last"),
        ("/x?v=1&sid=2", "/x?v=1&sid=2"),
        ("//fonts.example/css2?family=Inter&display=swap&ver=a0b", None),
        ("https://ethics.house.gov/?p=5880", None),
        ("/x?ver=not a token", None),
    ],
)
def test_a_query_that_only_carries_an_asset_version_is_left_out(href, read):
    page = f'<p><a href="{href}">x</a></p>'.encode()
    assert manual.text_and_links_of(page)[1] == [read if read is not None else href]


def test_only_a_elements_count_as_links():
    page = b'<link href="/a.css"><a href="/one">1</a><area href="/two"><a>no href</a>'
    assert manual.text_and_links_of(page)[1] == ["/one"]


def test_the_value_is_the_sha256_of_one_json_object():
    blob = json.dumps({"text": LINES, "links": LINKS}, ensure_ascii=False, separators=(",", ":"))
    assert manual.text_and_links(PAGE) == hashlib.sha256(blob.encode("utf-8")).hexdigest()


def test_markup_churn_keeps_the_value_and_a_text_or_link_change_moves_it():
    value = manual.text_and_links(PAGE)
    assert sha256_hex(CHURNED) != sha256_hex(PAGE)
    assert manual.text_and_links(CHURNED) == value
    assert manual.text_and_links(FOOTER) != value
    moved = PAGE.replace(b'href="/press-releases/"', b'href="/news/"')
    assert manual.text_and_links_of(moved)[0] == LINES
    assert manual.text_and_links(moved) != value


def test_drift_value_reads_the_records_own_key():
    assert fetchers.drift_value("manual", PAGE) == sha256_hex(PAGE)
    assert fetchers.drift_value("manual", PAGE, "sha256") == sha256_hex(PAGE)
    assert fetchers.drift_value("manual", PAGE, "text_and_links") == manual.text_and_links(PAGE)
    with pytest.raises(ValueError, match="uscode pins cannot be read for drift key text_and_links"):
        fetchers.drift_value("uscode", PAGE, "text_and_links")


# ---------------------------------------------------------------------------------- the record


def _record(**over) -> Source:
    artifact = {
        "sha256": sha256_hex(PAGE),
        "byte_length": len(PAGE),
        "media_type": "text/html",
        "fetched_at": "2026-11-14T21:38:21Z",
        "drift_key": "text_and_links",
        "drift_value": manual.text_and_links(PAGE),
    }
    artifact.update(over.pop("artifact", {}))
    base = {
        "xr_id": "xr_src_0001",
        "kind": "source",
        "citation": "Statement of the Chairman",
        "title": "Statement of the Chairman",
        "canonical_url": URL,
        "fetcher": "manual",
        "artifact": artifact,
        "grade": {"reliability": "A", "credibility": 1},
        **over,
    }
    return Source.model_validate(base)


def test_the_load_path_refuses_text_and_links_on_a_fetcher_other_than_manual():
    with pytest.raises(ValueError, match="text_and_links on fetcher govinfo; only manual"):
        _record(fetcher="govinfo")


def test_the_load_path_refuses_text_and_links_on_a_page_that_is_not_html():
    with pytest.raises(ValueError, match="text_and_links on media type application/pdf"):
        _record(artifact={"media_type": "application/pdf"})
    assert _record(artifact={"media_type": "text/html; charset=UTF-8"}).fetcher == "manual"


def test_a_text_and_links_pin_is_in_the_manifest_and_a_prelim_is_not():
    assert not bytes_vary(_record())
    assert not bytes_vary(_record(artifact={"drift_key": "sha256", "drift_value": "a" * 64}))
    prelim = _record(
        fetcher="uscode",
        artifact={"drift_key": "last_amended", "drift_value": "2014-12-16"},
    )
    assert bytes_vary(prelim)
    assert to_record_line(_record()).split("  ")[3:5] == ["text_and_links", "manifest"]
    assert to_record_line(prelim).split("  ")[3:5] == ["last_amended", "record-only"]


def _fetching(body):
    calls = []

    def fetch(url, headers=None):
        calls.append(url)
        return body, "text/html"

    fetch.calls = calls
    return fetch


def test_check_is_ok_for_markup_churn_on_a_text_and_links_pin():
    report = check(_record(), fetch=_fetching(CHURNED), env={})
    assert report.status == "ok"
    assert report.drift_key == "text_and_links"
    assert report.actual == report.expected == manual.text_and_links(PAGE)


def test_check_is_drift_for_a_text_change_on_a_text_and_links_pin():
    report = check(_record(), fetch=_fetching(FOOTER), env={})
    assert report.status == "drift"
    assert report.expected == manual.text_and_links(PAGE)
    assert report.actual == manual.text_and_links(FOOTER)


def test_a_capture_reproduces_a_text_and_links_pin_by_its_text_and_links():
    expected = ExpectedDrift.of(_record())
    assert expected.value_of(CHURNED) == expected.drift_value
    assert expected.value_of(FOOTER) != expected.drift_value


def test_the_status_page_says_what_a_text_and_links_pin_compares(tmp_path):
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "xr_src_0001.json").write_text(
        _record().model_dump_json(), encoding="utf-8"
    )
    now = datetime(2026, 12, 29, 18, 0, tzinfo=UTC)
    page = render_html(Crosswalk(tmp_path), None, commit=None, generated_at=now)
    assert TEXT_LINE == "unchanged if the visible text and links still hash the same"
    assert f'<span class="sub">{TEXT_LINE}</span>' in page


# ------------------------------------------------------------------------------- `pin rekey`


def _never_archive(url, **_):
    raise AssertionError("rekey tests never archive")


def _html_pin(tmp_path, body=PAGE, media_type="text/html"):
    """A manual pin of `body`, minted by `add`, and a pins/ folder outside the repo holding its
    bytes under the pin's manifest name. Returns (data dir, pins dir, record path)."""
    data, pins = tmp_path / "data", tmp_path / "pins"
    argv = ["--data-dir", str(data), "add", "manual", "--url", URL, "--citation", "Statement"]
    argv += ["--title", "Statement of the Chairman"]
    served = lambda url, headers=None: (body, media_type)  # noqa: E731
    assert main(argv, fetch=served, archive_fn=_never_archive) == 0
    source = Crosswalk(data).sources["xr_src_0001"]
    pins.mkdir()
    (pins / manifest_name(source)).write_bytes(body)
    return data, pins, data / "sources" / "xr_src_0001.json"


def _rekey(data, pins, xr_id="xr_src_0001"):
    return main(["--data-dir", str(data), "rekey", xr_id, "--blob-dir", str(pins)])


def test_rekey_writes_the_drift_key_and_value_and_nothing_else(tmp_path, capsys):
    data, pins, path = _html_pin(tmp_path)
    before = path.read_text(encoding="utf-8")
    capsys.readouterr()
    assert _rekey(data, pins) == 0
    after = path.read_text(encoding="utf-8")
    value = manual.text_and_links(PAGE)
    assert capsys.readouterr().out.startswith(
        f"rekeyed xr_src_0001: drift key text_and_links, drift value {value}, from "
    )
    old, new = json.loads(before), json.loads(after)
    assert new["artifact"].pop("drift_key") == "text_and_links"
    assert new["artifact"].pop("drift_value") == value
    assert old["artifact"].pop("drift_key") == "sha256"
    assert old["artifact"].pop("drift_value") == sha256_hex(PAGE)
    assert new == old  # sha256, byte_length, fetched_at and every other field as they were
    pairs = zip(before.splitlines(), after.splitlines(), strict=True)
    assert sum(a != b for a, b in pairs) == 2


def test_rekeying_a_pin_leaves_its_manifest_line_byte_identical(tmp_path, capsys):
    data, pins, _ = _html_pin(tmp_path)
    ledger = ["--data-dir", str(data), "ledger", "--format", "manifest"]
    capsys.readouterr()
    assert main(ledger) == 0
    before = capsys.readouterr()
    line_before = to_manifest_line(Crosswalk(data).sources["xr_src_0001"])
    assert _rekey(data, pins) == 0
    capsys.readouterr()
    assert main(ledger) == 0
    after = capsys.readouterr()
    assert after.out.encode() == before.out.encode()
    assert (after.err, before.err) == ("", "")
    assert to_manifest_line(Crosswalk(data).sources["xr_src_0001"]) == line_before
    assert after.out == line_before + "\n"


def test_blobs_still_checks_a_rekeyed_pin_by_its_bytes(tmp_path, capsys):
    data, pins, _ = _html_pin(tmp_path)
    assert _rekey(data, pins) == 0
    out = tmp_path / "out"
    blobs = ["--data-dir", str(data), "blobs", "--out", str(out)]
    capsys.readouterr()
    # The same bytes are kept and listed; churned bytes are a mismatch that fails the run, since
    # a text_and_links pin's bytes were kept and do not vary by design.
    assert main([*blobs], fetch=lambda url, headers=None: (CHURNED, "text/html")) == 1
    assert "MISMATCH" in capsys.readouterr().out
    assert main([*blobs], fetch=lambda url, headers=None: (PAGE, "text/html")) == 0
    assert "WRITTEN" in capsys.readouterr().out
    manifest = (out / "MANIFEST.sha256").read_text(encoding="utf-8")
    assert manifest == to_manifest_line(Crosswalk(data).sources["xr_src_0001"]) + "\n"


def test_rekey_reads_a_file_kept_under_its_sha256_name(tmp_path, capsys):
    data, pins, _ = _html_pin(tmp_path)
    for f in pins.iterdir():
        f.rename(pins / f"{sha256_hex(PAGE)}.html")
    assert _rekey(data, pins) == 0
    assert f"{sha256_hex(PAGE)}.html" in capsys.readouterr().out


def test_rekey_refuses_a_file_whose_bytes_are_not_the_pins(tmp_path, capsys):
    data, pins, path = _html_pin(tmp_path)
    for f in pins.iterdir():
        f.write_bytes(CHURNED)
    before = path.read_bytes()
    capsys.readouterr()
    assert _rekey(data, pins) == 1
    err = capsys.readouterr().err
    assert f"hashes {sha256_hex(CHURNED)}, not the pin's {sha256_hex(PAGE)}; nothing changed" in err
    assert path.read_bytes() == before


@pytest.mark.parametrize("inside", ["data", "data/sources", "."])
def test_rekey_refuses_a_blob_dir_inside_the_repo(tmp_path, capsys, inside):
    data, _, path = _html_pin(tmp_path)
    before = path.read_bytes()
    capsys.readouterr()
    assert _rekey(data, REPO / inside) == 1
    assert "this repo never stores document bytes" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_rekey_refuses_when_the_pins_file_is_not_kept(tmp_path, capsys):
    data, pins, _ = _html_pin(tmp_path)
    for f in pins.iterdir():
        f.unlink()
    capsys.readouterr()
    assert _rekey(data, pins) == 1
    assert "is in" in capsys.readouterr().err


def test_rekey_refuses_a_page_that_is_not_html(tmp_path, capsys):
    data, pins, path = _html_pin(tmp_path, body=b"%PDF-1.4 x", media_type="application/pdf")
    before = path.read_bytes()
    capsys.readouterr()
    assert _rekey(data, pins) == 1
    assert "only text/html pins take it" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_rekey_refuses_a_pin_of_another_fetcher(tmp_path, capsys):
    data, pins, path = _html_pin(tmp_path)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["fetcher"] = "federalregister"
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    capsys.readouterr()
    assert _rekey(data, pins) == 1
    assert "is a federalregister pin; only manual pins take text_and_links" in (
        capsys.readouterr().err
    )


def test_rekey_refuses_an_unknown_pin(tmp_path, capsys):
    data, pins, _ = _html_pin(tmp_path)
    capsys.readouterr()
    assert _rekey(data, pins, "xr_src_0009") == 1
    assert "unknown source 'xr_src_0009'" in capsys.readouterr().err


def test_rekey_twice_changes_nothing_the_second_time(tmp_path, capsys):
    data, pins, path = _html_pin(tmp_path)
    assert _rekey(data, pins) == 0
    once = path.read_bytes()
    capsys.readouterr()
    assert _rekey(data, pins) == 0
    assert "is already keyed text_and_links" in capsys.readouterr().out
    assert path.read_bytes() == once


def test_the_eight_rekeyed_pins_in_data_are_manual_html_in_the_manifest():
    xw = Crosswalk(REPO / "data")
    rekeyed = sorted(x for x, s in xw.sources.items() if s.artifact.drift_key == "text_and_links")
    assert rekeyed == [
        f"xr_src_{n}" for n in ("0157", "0158", "0162", "0165", "0166", "0213", "0223", "0230")
    ]
    for xr_id in rekeyed:
        source = xw.sources[xr_id]
        assert (source.fetcher, source.artifact.media_type) == ("manual", "text/html")
        assert not bytes_vary(source)
        assert source.artifact.drift_value != source.artifact.sha256

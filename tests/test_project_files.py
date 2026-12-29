"""The files uploaded to a project are saved in its `files/`, or named there and reported."""

import json
import logging
import os
import sys
import unicodedata
from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import Timeout

from claude_client import AuthError, ClaudeClient, cli
from claude_client._manifest import MANIFEST_NAME

from .fake_claude import (
    CLOUDFLARE,
    DEAD_TOKEN,
    IMAGE_BYTES,
    MALFORMED,
    ORG,
    PDF_BYTES,
    FakeClaude,
    FakeResponse,
    status,
)

P = "p1"
LISTING = f"/projects/{P}/files"
PDF, PDF_NAME = "pdf-1", "pdf-1-report.pdf"
INDEX = "index.md"
HALF_EMOJI = "\ud83d"
PROXY_403 = FakeResponse("<html>blocked</html>", 403, {"content-type": "text/html"})
HTML_PAGE = FakeResponse("<html>sign in</html>", 200, {"content-type": "text/html; charset=utf-8"})
EMPTY_BODY = FakeResponse(b"", 200, {"content-type": "application/pdf"})


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        fake.add_project(P)
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient("sk-ant-sid01-synthetic")


def _tree(directory: Path) -> dict[str, bytes]:
    """Every file under `directory`, with its content."""
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def _saved(out: Path) -> dict[str, bytes]:
    """The files saved for the project, without the index and the manifest."""
    tree = _tree(out / "files")
    return {name: body for name, body in tree.items() if name not in (INDEX, MANIFEST_NAME)}


def _index(out: Path) -> list[str]:
    return (out / "files" / INDEX).read_text().splitlines()[2:]


def _reported(result) -> list[tuple[str, str, str]]:
    return [(str(n.kind), n.id, str(n.cause)) for n in result.not_saved]


def _left_out(result) -> list[tuple[str, str, str, str]]:
    return [(u.id, u.name, str(u.part), u.type) for u in result.unrendered]


def _requests_of(server, pull) -> list[str]:
    """What `pull` asks the server for."""
    before = len(server.requested)
    pull()
    return server.requested[before:]


# ------------------------------------------------------------------- what is saved


def test_an_uploaded_document_is_saved_byte_for_byte(server, client, tmp_path):
    server.add_file(P, PDF, "Report.pdf")

    result = client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}
    assert _index(tmp_path) == [f"- [Report.pdf]({PDF_NAME})"]
    assert result.files == {PDF_NAME: "created"}
    assert (result.not_saved, result.unrendered) == ([], [])


def test_pull_all_saves_the_files_of_every_project(server, client, tmp_path):
    server.add_project("p2", "Other")
    server.add_file(P, PDF, "report.pdf")
    server.add_file("p2", "pdf-2", "report.pdf")

    results = client.projects.pull_all(tmp_path)

    assert _saved(tmp_path / "project") == {PDF_NAME: PDF_BYTES}
    assert _saved(tmp_path / "other") == {"pdf-2-report.pdf": PDF_BYTES}
    assert results["Other"].files == {"pdf-2-report.pdf": "created"}


def test_a_listing_inside_an_object_is_read_too(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    server.faults[LISTING] = FakeResponse.of({"data": server.files[P], "has_more": False})

    client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}


def test_a_project_without_files_gets_nothing_new_on_disk(server, client, tmp_path):
    server.add_doc(P, "d1", "notes.md", content="text")

    result = client.projects.pull(P, tmp_path)

    assert sorted(_tree(tmp_path)) == [
        f"conversations/{MANIFEST_NAME}",
        f"docs/{MANIFEST_NAME}",
        "docs/notes.md",
        "project.md",
    ]
    assert not (tmp_path / "files").exists()
    assert result.not_saved == []


def test_an_image_is_saved_as_a_converted_copy(server, client, tmp_path):
    server.add_file(P, "img-1", "Diagram.png", kind="image")

    client.projects.pull(P, tmp_path)

    copy = "img-1-diagram.png.converted.webp"
    assert _saved(tmp_path) == {copy: IMAGE_BYTES}
    assert _index(tmp_path) == [f"- [Diagram.png]({copy}) (converted copy, not the original)"]


def test_an_image_with_only_a_preview_url_is_saved(server, client, tmp_path):
    server.add_file(P, "img-1", "a.png", kind="image", preview_asset=None)

    client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {"img-1-a.png.converted.webp": IMAGE_BYTES}


@pytest.mark.parametrize("size", [len(PDF_BYTES) + 1, None])
def test_a_document_of_another_size_is_not_called_the_original(server, client, tmp_path, size):
    server.add_file(P, PDF, "report.pdf", size_bytes=size)

    client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {"pdf-1-report.pdf.converted.pdf": PDF_BYTES}
    assert "converted copy" in _index(tmp_path)[0]


def test_an_upload_named_converted_is_still_an_original(server, client, tmp_path):
    server.add_file(P, PDF, "x.converted")

    client.projects.pull(P, tmp_path)

    assert _index(tmp_path) == ["- [x.converted](pdf-1-x.converted)"]


def test_a_big_file_gets_more_time_than_an_api_call(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")

    client.projects.pull(P, tmp_path)

    (listing,) = (t for url, t in server.timeouts.items() if url.endswith(LISTING))
    (download,) = (t for url, t in server.timeouts.items() if url.endswith("document_pdf"))
    assert download >= 10 * listing


# ------------------------------------------------------------------ incremental


def test_an_unchanged_project_costs_one_extra_request(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    server.add_file(P, "img-1", "a.png", kind="image")
    server.add_file(P, "xls-1", "data.xlsx", kind="blob")
    client.projects.pull(P, tmp_path)
    before = _tree(tmp_path)

    requested = _requests_of(server, lambda: client.projects.pull(P, tmp_path))

    assert [url for url in requested if "/files" in url] == [
        f"https://claude.ai/api/organizations/{ORG}{LISTING}"
    ]
    assert _tree(tmp_path) == before


def test_a_lost_manifest_does_not_download_again(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    manifest = tmp_path / "files" / MANIFEST_NAME
    before = manifest.read_bytes()
    manifest.unlink()

    requested = _requests_of(server, lambda: client.projects.pull(P, tmp_path))

    assert not [url for url in requested if "document_pdf" in url]
    assert manifest.read_bytes() == before  # or prune could never delete the file


def test_a_file_deleted_locally_is_downloaded_again(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    (tmp_path / "files" / PDF_NAME).unlink()

    client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}


def test_force_downloads_again(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    (tmp_path / "files" / PDF_NAME).write_bytes(b"edited")

    result = client.projects.pull(P, tmp_path, force=True)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}
    assert result.files == {PDF_NAME: "updated"}


def test_an_original_takes_the_place_of_a_converted_copy(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf", size_bytes=1)
    client.projects.pull(P, tmp_path)
    server.files[P][0]["size_bytes"] = len(PDF_BYTES)

    client.projects.pull(P, tmp_path, force=True)
    client.projects.pull(P, tmp_path, prune=True)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}


def test_a_converted_copy_never_replaces_an_original(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    server.file_bodies[PDF] = b"%PDF cut"

    result = client.projects.pull(P, tmp_path, force=True)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}
    assert result.files == {PDF_NAME: "unchanged"}


# ------------------------------------------------------------- what can't be had


def test_a_file_without_an_address_is_named_and_reported(server, client, tmp_path):
    server.add_file(P, "xls-1", "Data [1].xlsx", kind="blob")

    for _ in range(2):  # on every run
        result = client.projects.pull(P, tmp_path)

        assert _left_out(result) == [("xls-1", "Data [1].xlsx", "project file", "blob")]
        assert result.not_saved == []
    assert _index(tmp_path) == [r"- [File not downloaded: Data \[1\].xlsx]"]
    assert _saved(tmp_path) == {}
    assert not [url for url in server.requested if "xls-1" in url]


@pytest.mark.parametrize(
    "asset",
    [
        None,
        "/api/x",
        {},
        {"url": None},
        {"url": "https://elsewhere.example/api/x"},
        {"url": "//elsewhere.example/x"},
        {"url": "@elsewhere.example/api/x"},
    ],
)
def test_an_address_outside_claude_is_never_requested(server, client, tmp_path, asset):
    preview = f"/api/{ORG}/files/{PDF}/preview"  # a document's preview isn't the document
    server.add_file(P, PDF, "report.pdf", document_asset=asset, preview_url=preview)

    requested = _requests_of(server, lambda: client.projects.pull(P, tmp_path))

    assert not [url for url in requested if "elsewhere" in url or PDF in url]
    assert _index(tmp_path) == ["- [File not downloaded: report.pdf]"]


def test_a_document_asset_that_is_missing_is_never_guessed(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    del server.files[P][0]["document_asset"]

    result = client.projects.pull(P, tmp_path)

    assert _left_out(result) == [(PDF, "report.pdf", "project file", "document")]


@pytest.mark.parametrize("code", [403, 404, 410])
def test_a_refused_file_is_left_out_and_asked_for_on_every_run(server, client, tmp_path, code):
    server.add_file(P, PDF, "report.pdf")
    server.faults["document_pdf"] = status(code)

    for _ in range(2):
        before = len(server.requested)
        result = client.projects.pull(P, tmp_path)

        assert _left_out(result) == [(PDF, "report.pdf", "project file", "document")]
        assert result.not_saved == []
        assert sum("/files" in url for url in server.requested[before:]) == 2
    assert _index(tmp_path) == ["- [File not downloaded: report.pdf]"]

    server.faults.clear()
    result = client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}
    assert result.unrendered == []


@pytest.mark.parametrize("code", [403, 404])
def test_a_refusal_is_reported_truthfully_and_its_status_logged(
    server, client, tmp_path, caplog, code
):
    server.add_file(P, PDF, "report.pdf")
    server.faults["document_pdf"] = status(code)

    with caplog.at_level(logging.DEBUG, logger="claude_client"):
        (item,) = client.projects.pull(P, tmp_path).unrendered

    assert item.reason == 'file of type "document" that could not be downloaded from claude.ai'
    (debug,) = (r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)
    assert f"({code})" in debug


@pytest.mark.parametrize(
    ("fault", "cause"),
    [
        (Timeout("slow", 28), "network"),
        (status(500), "http"),
        (PROXY_403, "forbidden"),
        (HTML_PAGE, "malformed"),
        (EMPTY_BODY, "malformed"),
    ],
    ids=["timeout", "500", "proxy 403", "html page", "empty body"],
)
def test_a_file_that_may_work_later_is_retried(server, client, tmp_path, fault, cause):
    server.add_file(P, PDF, "report.pdf")
    server.add_file(P, "pdf-2", "good.pdf")
    server.faults[f"/{PDF}/document_pdf"] = fault

    result = client.projects.pull(P, tmp_path)

    assert _reported(result) == [("file", PDF, cause)]
    assert result.unrendered == []
    assert _saved(tmp_path) == {"pdf-2-good.pdf": PDF_BYTES}
    assert _index(tmp_path) == [
        "- [good.pdf](pdf-2-good.pdf)",
        "- [File not downloaded: report.pdf]",
    ]

    server.faults.clear()
    assert client.projects.pull(P, tmp_path).not_saved == []
    assert PDF_NAME in _saved(tmp_path)


def test_an_empty_upload_is_saved(server, client, tmp_path):
    server.add_file(P, PDF, "empty.pdf", body=b"")

    assert client.projects.pull(P, tmp_path).not_saved == []
    assert _saved(tmp_path) == {"pdf-1-empty.pdf": b""}


@pytest.mark.parametrize("fault", [status(404), status(500)])
def test_a_failed_force_keeps_the_copy_and_says_so(server, client, tmp_path, fault):
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    server.faults["document_pdf"] = fault

    result = client.projects.pull(P, tmp_path, force=True, prune=True)

    assert _reported(result) == [("file", PDF, "http")]
    assert result.unrendered == []
    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}
    assert _index(tmp_path) == [f"- [report.pdf]({PDF_NAME})"]


@pytest.mark.parametrize("fault", [DEAD_TOKEN, CLOUDFLARE], ids=["dead token", "cloudflare"])
@pytest.mark.parametrize("where", [LISTING, "document_pdf"])
def test_a_dead_token_or_a_block_stops_the_run(server, client, tmp_path, where, fault):
    server.add_file(P, PDF, "report.pdf")
    server.faults[where] = fault

    with pytest.raises(AuthError):
        client.projects.pull_all(tmp_path)


# ------------------------------------------------------------------------ names


@pytest.mark.parametrize(
    ("name", "saved_as"),
    [
        (".gitignore", "pdf-1-gitignore"),
        (MANIFEST_NAME, "pdf-1-claude-pull-manifest.json"),
        ("../x", "pdf-1-x"),
        ("..", "pdf-1-file"),
        ("a\\..\\b.pdf", "pdf-1-a-b.pdf"),
        (f"half{HALF_EMOJI}.pdf", "pdf-1-half.pdf"),
        (f"x.{HALF_EMOJI}", "pdf-1-x"),
        ("n" * 300 + ".pdf", f"pdf-1-{'n' * 50}.pdf"),
        ("x." + "e" * 300, "pdf-1-x"),
        ("SCAN.PDF", "pdf-1-scan.PDF"),
        ("", "pdf-1-file"),
        (None, "pdf-1-file"),
    ],
)
def test_any_name_is_safe_on_disk(server, client, tmp_path, name, saved_as):
    server.add_file(P, PDF, name)

    result = client.projects.pull(P, tmp_path / "out")

    assert result.not_saved == []
    assert _saved(tmp_path / "out") == {saved_as: PDF_BYTES}
    assert [path.name for path in tmp_path.iterdir()] == ["out"]
    assert len(_index(tmp_path / "out")) == 1


def test_a_name_cannot_make_a_link_of_its_own(server, client, tmp_path):
    server.add_file(P, "xls-1", r"x\](https://elsewhere.example).xlsx", kind="blob")

    client.projects.pull(P, tmp_path)

    assert _index(tmp_path) == [
        r"- [File not downloaded: x\\\](https://elsewhere.example).xlsx]",
    ]


def test_a_name_cannot_send_control_codes_to_the_terminal(server, tmp_path, monkeypatch, capsys):
    server.add_file(P, "xls-1", "a\x1b[2J\u202eb.xlsx", kind="blob")

    assert _run_cli(monkeypatch, "project", "pull", P, str(tmp_path)) == 0

    err = capsys.readouterr().err
    assert r"a\x1b[2J\u202eb.xlsx [xls-1]" in err
    assert "\x1b[2J" not in err


def test_two_files_with_one_name_are_both_saved(server, client, tmp_path):
    server.add_file(P, "pdf-2", "report.pdf", body=b"second")
    server.add_file(P, PDF, "report.pdf", body=b"first")

    client.projects.pull(P, tmp_path)

    assert _saved(tmp_path) == {PDF_NAME: b"first", "pdf-2-report.pdf": b"second"}
    assert _index(tmp_path) == [f"- [report.pdf]({PDF_NAME})", "- [report.pdf](pdf-2-report.pdf)"]


# ------------------------------------------------------------------------ prune


def test_prune_deletes_only_what_is_gone(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    server.add_file(P, "pdf-2", "other.pdf")
    client.projects.pull(P, tmp_path)
    del server.files[P][0]

    client.projects.pull(P, tmp_path)
    assert len(_saved(tmp_path)) == 2  # never without prune

    result = client.projects.pull(P, tmp_path, prune=True)
    assert _saved(tmp_path) == {"pdf-2-other.pdf": PDF_BYTES}
    assert result.files[PDF_NAME] == "deleted"
    assert list(json.loads((tmp_path / "files" / MANIFEST_NAME).read_text())) == ["pdf-2"]


def test_prune_deletes_the_last_file(server, client, tmp_path):
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    server.files[P].clear()

    client.projects.pull(P, tmp_path, prune=True)

    assert _saved(tmp_path) == {}
    assert _index(tmp_path) == []


@pytest.mark.parametrize("fault", [status(500), status(404)])
def test_prune_keeps_the_copy_of_a_file_uploaded_again_that_failed(server, client, tmp_path, fault):
    server.add_file(P, PDF, "Report.pdf")
    client.projects.pull(P, tmp_path)
    server.files[P].clear()
    server.add_file(P, "pdf-2", "report.pdf", body=b"new")
    server.faults["document_pdf"] = fault

    client.projects.pull(P, tmp_path, prune=True)
    assert _saved(tmp_path) == {PDF_NAME: PDF_BYTES}

    server.faults.clear()
    client.projects.pull(P, tmp_path, prune=True)
    assert _saved(tmp_path) == {"pdf-2-report.pdf": b"new"}


def _same_file_as(first: str, second: str, directory: Path) -> bool:
    """Whether this filesystem takes two spellings of a name for one file."""
    probe = directory / first
    probe.write_bytes(b"")
    same = (directory / second).exists()
    probe.unlink()
    return same


def test_prune_keeps_a_file_whose_name_the_disk_spells_another_way(server, client, tmp_path):
    """HFS+ gives back a decomposed name for the composed one that was written."""
    composed, decomposed = (unicodedata.normalize(form, "a\u00f1o.pdf") for form in ("NFC", "NFD"))
    if not _same_file_as(composed, decomposed, tmp_path):
        pytest.skip("this filesystem tells the two spellings apart")
    out = tmp_path / "out"
    server.add_file(P, PDF, composed)
    client.projects.pull(P, out)
    (out / "files" / f"{PDF}-{composed}").rename(out / "files" / f"{PDF}-{decomposed}")

    result = client.projects.pull(P, out, prune=True)

    assert list(_saved(out).values()) == [PDF_BYTES]
    assert "deleted" not in result.files.values()


def test_prune_keeps_a_file_renamed_only_in_case(server, client, tmp_path):
    if not _same_file_as("a", "A", tmp_path):
        pytest.skip("this filesystem tells the two spellings apart")
    out = tmp_path / "out"
    server.add_file(P, PDF, "report.PDF")
    client.projects.pull(P, out)
    server.files[P][0]["file_name"] = "report.pdf"

    result = client.projects.pull(P, out, force=True, prune=True)

    assert list(_saved(out).values()) == [PDF_BYTES]
    assert "deleted" not in result.files.values()


def test_prune_keeps_another_name_of_a_kept_file(server, client, tmp_path):
    """The same two cases on any filesystem: a hard link is a second name for one file."""
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull(P, tmp_path)
    files, other = tmp_path / "files", f"{PDF}-z.pdf"
    os.link(files / PDF_NAME, files / other)
    manifest = files / MANIFEST_NAME
    manifest.write_text(manifest.read_text().replace(PDF_NAME, other))

    result = client.projects.pull(P, tmp_path, prune=True)

    assert (files / other).exists()
    assert result.files == {PDF_NAME: "unchanged"}


# ------------------------------------------------------------ when the listing fails

BAD_LISTINGS = {
    "timeout": (Timeout("slow", 28), "network"),
    "500": (status(500), "http"),
    "403": (status(403), "forbidden"),
    "malformed json": (MALFORMED, "malformed"),
    "null": (FakeResponse.of(None), "malformed"),
    "another object": (FakeResponse.of({"files": []}), "malformed"),
    "null data": (FakeResponse.of({"data": None}), "malformed"),
    "more pages": (FakeResponse.of({"data": [], "has_more": True}), "malformed"),
    "more pages, nested": (
        FakeResponse.of({"data": [], "pagination": {"has_more": True}}),
        "malformed",
    ),
    "entry without an id": (FakeResponse.of([{"file_name": "x.pdf"}]), "malformed"),
    "entry with an unsafe id": (FakeResponse.of([{"file_uuid": "../x"}]), "malformed"),
    "entry that isn't an object": (FakeResponse.of(["x"]), "malformed"),
}


@pytest.mark.parametrize("case", BAD_LISTINGS)
def test_a_bad_listing_costs_only_the_files(server, client, tmp_path, case):
    fault, cause = BAD_LISTINGS[case]
    server.add_doc(P, "d1", "notes.md", content="text")
    server.add_chat("chat-1", project=P)
    server.add_file(P, PDF, "report.pdf")
    client.projects.pull_all(tmp_path)
    before = _tree(tmp_path)
    server.faults[LISTING] = fault

    results = client.projects.pull_all(tmp_path, prune=True)

    assert results["Project"].ok
    assert _reported(results) == [("file", P, cause)]
    assert _tree(tmp_path) == before


def test_a_first_listing_that_fails_creates_no_folder(server, client, tmp_path):
    server.add_doc(P, "d1", "notes.md", content="text")
    server.add_chat("chat-1", project=P)
    server.faults[LISTING] = status(500)

    result = client.projects.pull(P, tmp_path)

    assert _reported(result) == [("file", P, "http")]
    assert (tmp_path / "docs" / "notes.md").exists()
    assert list((tmp_path / "conversations").glob("chat-*.md"))
    assert not (tmp_path / "files").exists()


# -------------------------------------------------------------------------- CLI


def _run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setenv("CLAUDE_SESSION_TOKEN", "sk-ant-sid01-synthetic")
    monkeypatch.setattr(sys, "argv", ["claude-client", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


@pytest.mark.parametrize("command", [["project", "pull", P], ["account", "pull"]])
def test_cli_names_a_file_it_cannot_have_and_exits_zero(
    server, tmp_path, monkeypatch, capsys, command
):
    server.add_file(P, "xls-1", "data.xlsx", kind="blob")

    assert _run_cli(monkeypatch, *command, str(tmp_path)) == 0

    err = capsys.readouterr().err
    assert "Incomplete or out of place (not a failure):" in err
    assert "data.xlsx [xls-1]" in err


def test_cli_exits_one_for_a_file_that_failed(server, tmp_path, monkeypatch, capsys):
    server.add_file(P, PDF, "report.pdf")
    server.add_file(P, "pdf-2", "good.pdf")
    server.faults[f"/{PDF}/document_pdf"] = status(500)

    assert _run_cli(monkeypatch, "project", "pull", P, str(tmp_path)) == 1

    printed = capsys.readouterr()
    assert "[files/created] pdf-2-good.pdf" in printed.out
    assert f"file {PDF_NAME} [{PDF}]: http (500)" in printed.err

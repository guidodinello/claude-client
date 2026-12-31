"""
"I couldn't look" is not "it isn't there".

Since Python 3.14, `Path.exists` answers False for any error, and `Path.glob` has always
answered "nothing here" for a folder it couldn't read. A pull that believed either would
overwrite, forget or skip what is still on disk.
"""

import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from claude_client import ClaudeClient
from claude_client._files import names_in, stat_if_there
from claude_client._manifest import MANIFEST_NAME

from .fake_claude import ORG, PDF_BYTES, FakeClaude, image, status

P = "p1"
# A folder fails when it's opened, or after it has given one name.
OPEN_OR_MIDWAY = pytest.mark.parametrize("midway", [False, True], ids=["at open", "midway"])


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        fake.add_project(P, "Gone")
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient("sk-ant-sid01-synthetic")


def _make_unreachable(path: Path) -> None:
    """
    Replace whatever is at `path` with a link to a name too long for any disk. Looking at
    what it points to fails with ENAMETOOLONG, a real error that even root gets.
    """
    if path.is_dir():
        shutil.rmtree(path)
    path.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to("n" * 300)


def _tracked(directory: Path) -> list[str]:
    """The ids the folder's manifest keeps."""
    return list(json.loads((directory / MANIFEST_NAME).read_text()))


def _raises_name_too_long():
    return pytest.raises(OSError, match=os.strerror(errno.ENAMETOOLONG))


def test_a_manifest_that_cant_be_looked_at_stops_the_pull_and_is_left_alone(
    server, client, tmp_path
):
    server.add_doc(P, "d1", "notes.md", content="words")
    _make_unreachable(tmp_path / MANIFEST_NAME)

    with _raises_name_too_long():
        client.docs.pull(P, tmp_path)

    assert (tmp_path / MANIFEST_NAME).is_symlink()


def test_a_saved_file_that_cant_be_looked_at_is_not_replaced(server, client, tmp_path):
    server.add_doc(P, "d1", "notes.md", content="words")
    _make_unreachable(tmp_path / "notes.md")

    result = client.docs.pull(P, tmp_path)

    assert [item.id for item in result.not_saved] == ["d1"]
    assert (tmp_path / "notes.md").is_symlink()


@pytest.mark.parametrize("unreachable", ["gone-c1.md", "attachments/c1/*"])
def test_a_chat_on_disk_that_cant_be_looked_at_stops_the_pull_before_fetching_it_again(
    server, client, tmp_path, unreachable
):
    server.add_chat("c1", "gone", project=P, files=[image("img-1")])
    client.conversations.pull(P, tmp_path)
    [saved] = tmp_path.glob(unreachable)
    _make_unreachable(saved)

    with _raises_name_too_long():
        client.conversations.pull(P, tmp_path)

    assert server.chat_requests() == ["c1"]


def test_prune_reports_a_chat_whose_images_cant_be_looked_at(server, client, tmp_path):
    server.add_chat("c1", "gone", project=P)
    client.conversations.pull(P, tmp_path)
    _make_unreachable(tmp_path / "attachments" / "c1")
    del server.conversations["c1"]

    result = client.conversations.pull(P, tmp_path, prune=True)

    assert [item.id for item in result.not_saved] == ["c1"]
    assert _tracked(tmp_path) == ["c1"]
    assert (tmp_path / "gone-c1.md").exists()


def test_prune_reports_a_project_whose_folder_cant_be_looked_at(server, client, tmp_path):
    client.projects.pull_all(tmp_path)
    _make_unreachable(tmp_path / "gone")
    del server.projects[P]

    result = client.projects.pull_all(tmp_path, prune=True)

    assert [item.id for item in result.not_saved] == [P]
    assert result.deleted == []
    assert _tracked(tmp_path) == [P]


def test_a_files_folder_that_cant_be_looked_at_is_not_skipped_in_silence(server, client, tmp_path):
    _make_unreachable(tmp_path / "files")

    with _raises_name_too_long():
        client.projects.pull(P, tmp_path, prune=True)


def test_an_old_copy_that_cant_be_looked_at_is_reported(server, client, tmp_path):
    server.add_file(P, "pdf-1", "report.pdf")
    _make_unreachable(tmp_path / "files" / "pdf-1-a.pdf")

    result = client.projects.pull(P, tmp_path, force=True)

    assert [item.id for item in result.not_saved] == ["pdf-1"]


def test_a_memory_file_that_cant_be_looked_at_is_not_read_again(server, client, tmp_path):
    server.memory[ORG] = {"/profile.md": ("v1", "me")}
    client.memory.pull(tmp_path)
    _make_unreachable(tmp_path / ORG / "profile.md")
    server.requested.clear()

    result = client.memory.pull(tmp_path)

    assert [item.id for item in result.not_saved] == [f"{ORG}/profile.md"]
    assert not any("/melange/read" in url for url in server.requested)
    assert (tmp_path / ORG / "profile.md").is_symlink()


def test_a_push_of_a_file_that_cant_be_reached_says_why(server, client, tmp_path):
    path = tmp_path / ("n" * 300 + ".md")

    with _raises_name_too_long():
        client.docs.push(P, path)
    with _raises_name_too_long():  # and stops, instead of recording one more file as failed
        client.docs.push_many(P, [path])

    assert server.docs[P] == []


@pytest.mark.parametrize("name", ["missing.md", "a-file/inside.md"])
def test_a_push_of_a_path_with_nothing_there_still_says_not_found(server, client, tmp_path, name):
    (tmp_path / "a-file").write_text("x")

    with pytest.raises(FileNotFoundError, match="File not found"):
        client.docs.push(P, tmp_path / name)


def _stat_fails_with(patched: pytest.MonkeyPatch, code: int) -> None:
    def fail(*_args, **_kwargs):
        raise OSError(code, "synthetic")

    patched.setattr(os, "stat", fail)


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP])
def test_stat_if_there_takes_these_errors_for_nothing_there(monkeypatch, tmp_path, code):
    with monkeypatch.context() as patched:
        _stat_fails_with(patched, code)

        assert stat_if_there(tmp_path) is None


@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO, errno.ENAMETOOLONG])
def test_stat_if_there_raises_when_it_couldnt_look(monkeypatch, tmp_path, code):
    with monkeypatch.context() as patched:
        _stat_fails_with(patched, code)

        with pytest.raises(OSError, match="synthetic"):
            stat_if_there(tmp_path)


class _CutListing:
    """A listing that gives its first entry and then fails."""

    def __init__(self, listing, error: OSError) -> None:
        self._listing = listing
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self._listing.close()

    def __iter__(self):
        yield next(self._listing)
        raise self._error


def _fail_one_listing(
    patched: pytest.MonkeyPatch,
    folder: Path,
    code: int,
    *,
    midway: bool = False,
    when=lambda: True,
) -> None:
    """The first listing of `folder` made once `when` is true fails. All others are real."""
    real = os.scandir
    failed = []

    def scandir(path="."):
        # An int is a descriptor, which is how `shutil.rmtree` lists.
        if failed or isinstance(path, int) or Path(path) != folder or not when():
            return real(path)
        failed.append(path)
        error = OSError(code, os.strerror(code), str(path))
        if midway:
            return _CutListing(real(path), error)
        raise error

    patched.setattr(os, "scandir", scandir)


def _saved_original(server, client, tmp_path) -> Path:
    """An uploaded file saved as it was, which claude.ai answers with something else now."""
    server.add_file(P, "pdf-1", "report.pdf")
    client.projects.pull(P, tmp_path)
    server.file_bodies["pdf-1"] = b"not what was uploaded"
    return tmp_path / "files" / "pdf-1-report.pdf"


@OPEN_OR_MIDWAY
def test_a_file_whose_folder_cant_be_read_is_not_replaced_or_pruned(
    server, client, tmp_path, monkeypatch, midway
):
    original = _saved_original(server, client, tmp_path)
    manifest = (tmp_path / "files" / MANIFEST_NAME).read_text()

    with monkeypatch.context() as patched:
        _fail_one_listing(patched, original.parent, errno.EACCES, midway=midway)
        result = client.projects.pull(P, tmp_path, prune=True)

    assert original.read_bytes() == PDF_BYTES
    assert (tmp_path / "files" / MANIFEST_NAME).read_text() == manifest
    assert [(item.id, item.reason) for item in result.not_saved] == [
        ("pdf-1", "local file (EACCES)")
    ]


@OPEN_OR_MIDWAY
def test_a_files_folder_on_a_failing_disk_stops_the_pull(
    server, client, tmp_path, monkeypatch, midway
):
    original = _saved_original(server, client, tmp_path)

    with monkeypatch.context() as patched:
        _fail_one_listing(patched, original.parent, errno.EIO, midway=midway)
        with pytest.raises(OSError, match=os.strerror(errno.EIO)):
            client.projects.pull(P, tmp_path, prune=True)

    assert original.read_bytes() == PDF_BYTES


def test_an_index_that_cant_see_the_files_is_kept_and_nothing_is_pruned(
    server, client, tmp_path, monkeypatch
):
    server.add_file(P, "old-1", "old.pdf")
    client.projects.pull(P, tmp_path)
    out = tmp_path / "files"
    index = (out / "index.md").read_text()
    server.files[P].clear()
    server.add_file(P, "new-1", "new.pdf")

    with monkeypatch.context() as patched:
        # The new file's own listing comes before it's on disk: the next one is the index's.
        _fail_one_listing(patched, out, errno.EACCES, when=(out / "new-1-new.pdf").exists)
        result = client.projects.pull(P, tmp_path, prune=True)

    assert [item.name for item in result.not_saved] == ["index.md"]
    assert (out / "index.md").read_text() == index
    assert (out / "old-1-old.pdf").exists()
    assert sorted(_tracked(out)) == ["new-1", "old-1"]


def test_a_files_folder_that_cant_be_read_is_not_pruned_when_the_web_lists_no_files(
    server, client, tmp_path, monkeypatch
):
    server.add_file(P, "old-1", "old.pdf")
    client.projects.pull(P, tmp_path)
    out = tmp_path / "files"
    index = (out / "index.md").read_text()
    server.files[P].clear()

    with monkeypatch.context() as patched:
        _fail_one_listing(patched, out, errno.EACCES)
        result = client.projects.pull(P, tmp_path, prune=True)

    assert [item.name for item in result.not_saved] == ["index.md"]
    assert (out / "index.md").read_text() == index
    assert (out / "old-1-old.pdf").exists()
    assert _tracked(out) == ["old-1"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_files_folder_without_read_permission_keeps_the_original(server, client, tmp_path):
    original = _saved_original(server, client, tmp_path)

    original.parent.chmod(0o300)  # it can be entered and written to, but not listed
    try:
        result = client.projects.pull(P, tmp_path, prune=True)
    finally:
        original.parent.chmod(0o700)

    assert [item.name for item in result.not_saved] == ["pdf-1-report.pdf", "index.md"]
    assert original.read_bytes() == PDF_BYTES


def _saved_chat(server, client, tmp_path) -> Path:
    """A chat saved with its image, then changed on the web, where the image is now gone."""
    server.add_chat("c1", "pics", project=P, files=[image("img-1")])
    client.conversations.pull(P, tmp_path)
    server.conversations["c1"]["updated_at"] = "t2"
    server.faults["/files/img-1/preview"] = status(404)
    return tmp_path / "pics-c1.md"


@OPEN_OR_MIDWAY
def test_a_chat_whose_images_folder_cant_be_read_keeps_its_links(
    server, client, tmp_path, monkeypatch, midway
):
    saved = _saved_chat(server, client, tmp_path)
    markdown = saved.read_text()
    manifest = (tmp_path / MANIFEST_NAME).read_text()

    with monkeypatch.context() as patched:
        folder = tmp_path / "attachments" / "c1"
        _fail_one_listing(patched, folder, errno.EACCES, midway=midway)
        result = client.conversations.pull(P, tmp_path)

    assert saved.read_text() == markdown
    assert (tmp_path / MANIFEST_NAME).read_text() == manifest
    assert [(item.id, item.reason) for item in result.not_saved] == [("c1", "local file (EACCES)")]

    client.conversations.pull(P, tmp_path)  # the next run reads the folder, and finds the image

    assert "attachments/c1/img-1-shot.webp" in saved.read_text()


@OPEN_OR_MIDWAY
def test_an_images_folder_on_a_failing_disk_stops_the_pull(
    server, client, tmp_path, monkeypatch, midway
):
    saved = _saved_chat(server, client, tmp_path)
    markdown = saved.read_text()

    with monkeypatch.context() as patched:
        folder = tmp_path / "attachments" / "c1"
        _fail_one_listing(patched, folder, errno.EIO, midway=midway)
        with pytest.raises(OSError, match=os.strerror(errno.EIO)):
            client.conversations.pull(P, tmp_path)

    assert saved.read_text() == markdown


@pytest.mark.parametrize("name", ["missing", "a-file", "a-file/inside"])
def test_names_in_takes_a_folder_that_isnt_there_as_empty(tmp_path, name):
    (tmp_path / "a-file").write_text("x")

    assert names_in(tmp_path / name) == []


@pytest.mark.parametrize("in_the_way", ["attachments", "attachments/c1"])
def test_a_chat_with_a_file_where_its_images_folder_goes_is_still_saved(
    server, client, tmp_path, in_the_way
):
    server.add_chat("c1", "pics", project=P, files=[image("img-1")])
    (tmp_path / in_the_way).parent.mkdir(exist_ok=True)
    (tmp_path / in_the_way).write_text("x")

    result = client.conversations.pull(P, tmp_path)

    assert [(item.kind, item.id) for item in result.not_saved] == [("image", "img-1")]
    assert "[Image not downloaded: shot.png]" in (tmp_path / "pics-c1.md").read_text()


@pytest.mark.parametrize(
    ("code", "midway"),
    [
        (errno.EACCES, False),
        (errno.EACCES, True),
        (errno.EIO, False),
        (errno.EIO, True),
        (errno.ENOENT, True),  # halfway, it means the listing was cut
    ],
)
def test_names_in_raises_when_it_couldnt_list(tmp_path, monkeypatch, code, midway):
    (tmp_path / "a").write_text("x")
    (tmp_path / "b").write_text("x")

    with monkeypatch.context() as patched:
        _fail_one_listing(patched, tmp_path, code, midway=midway)
        with pytest.raises(OSError, match=os.strerror(code)):
            names_in(tmp_path)

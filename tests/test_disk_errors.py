"""
"I couldn't look" is not "it isn't there".

Since Python 3.14, `Path.exists` answers False for any error. A pull that believed it would
overwrite, forget or skip what is still on disk.
"""

import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from claude_client import ClaudeClient
from claude_client._files import stat_if_there
from claude_client._manifest import MANIFEST_NAME

from .fake_claude import ORG, FakeClaude, image

P = "p1"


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


def test_prune_keeps_a_chat_whose_images_cant_be_looked_at(server, client, tmp_path):
    server.add_chat("c1", "gone", project=P)
    client.conversations.pull(P, tmp_path)
    _make_unreachable(tmp_path / "attachments" / "c1")
    del server.conversations["c1"]

    with _raises_name_too_long():
        client.conversations.pull(P, tmp_path, prune=True)

    assert _tracked(tmp_path) == ["c1"]


def test_prune_keeps_a_project_whose_folder_cant_be_looked_at(server, client, tmp_path):
    client.projects.pull_all(tmp_path)
    _make_unreachable(tmp_path / "gone")
    del server.projects[P]

    with _raises_name_too_long():
        client.projects.pull_all(tmp_path, prune=True)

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

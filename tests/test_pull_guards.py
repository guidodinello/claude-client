"""What keeps a pull from deleting, overwriting or crashing when nothing asked it to."""

import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from claude_client import ClaudeClient
from claude_client._manifest import MANIFEST_NAME

from .fake_claude import ORG, FakeClaude, image, status

P = "p1"


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient("sk-ant-sid01-marker-token")


def _tracked(directory: Path) -> list[str]:
    """The ids the folder's manifest keeps."""
    return list(json.loads((directory / MANIFEST_NAME).read_text()))


# ------------------------------------------------------------- nothing deleted by default


def test_pull_all_keeps_a_project_gone_from_the_web_unless_pruning(server, client, tmp_path):
    server.add_project("p1", "Gone")
    server.add_doc("p1", "d1", "notes.md", content="kept words")
    server.add_project("p2", "Stays")
    client.projects.pull_all(tmp_path)
    del server.projects["p1"]

    result = client.projects.pull_all(tmp_path)

    assert result.deleted == []
    assert (tmp_path / "gone" / "project.md").exists()
    assert (tmp_path / "gone" / "docs" / "notes.md").read_text() == "kept words"


def test_pull_standalone_keeps_a_chat_gone_from_the_web_unless_pruning(server, client, tmp_path):
    server.add_chat("c1", "gone", "kept words")
    server.add_chat("c2", "stays")
    client.conversations.pull_standalone(tmp_path)
    del server.conversations["c1"]

    result = client.conversations.pull_standalone(tmp_path)

    assert "deleted" not in result.values()
    assert "kept words" in (tmp_path / "gone-c1.md").read_text()


# ----------------------------------------------------------------------- failed new chats


def test_a_forced_pull_saves_its_manifest_when_a_new_chat_fails(server, client, tmp_path):
    server.add_chat("good-chat", "good")
    server.add_chat("bad-chat", "bad")
    server.faults["/bad-chat?"] = status(500)

    result = client.conversations.pull_standalone(tmp_path, force=True)

    assert [item.id for item in result.not_saved] == ["bad-chat"]
    assert _tracked(tmp_path) == ["good-chat"]


# ------------------------------------------------ pruning what was already deleted by hand


def test_prune_forgets_a_doc_already_deleted_by_hand(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "gone.md", content="words")
    server.add_doc(P, "d2", "stays.md", content="words")
    client.projects.pull(P, tmp_path)
    del server.docs[P][0]
    (tmp_path / "docs" / "gone.md").unlink()
    server.add_chat("c1", "new", project=P)

    result = client.projects.pull(P, tmp_path, prune=True)

    assert result.docs == {"gone.md": "deleted", "stays.md": "unchanged"}
    assert _tracked(tmp_path / "docs") == ["d2"]
    assert (tmp_path / "conversations" / "new-c1.md").exists()


def test_prune_forgets_an_uploaded_file_already_deleted_by_hand(server, client, tmp_path):
    server.add_project(P)
    server.add_file(P, "f1", "gone.pdf")
    server.add_file(P, "f2", "stays.pdf")
    client.projects.pull(P, tmp_path)
    del server.files[P][0]
    (tmp_path / "files" / "f1-gone.pdf").unlink()
    server.add_chat("c1", "new", project=P)

    result = client.projects.pull(P, tmp_path, prune=True)

    assert result.files == {"f1-gone.pdf": "deleted", "f2-stays.pdf": "unchanged"}
    assert _tracked(tmp_path / "files") == ["f2"]
    assert (tmp_path / "conversations" / "new-c1.md").exists()


def test_prune_forgets_a_memory_file_already_deleted_by_hand(server, client, tmp_path):
    server.memory[ORG] = {"/gone.md": ("v1", "words"), "/stays.md": ("v1", "words")}
    client.memory.pull(tmp_path)
    del server.memory[ORG]["/gone.md"]
    (tmp_path / ORG / "gone.md").unlink()

    result = client.memory.pull(tmp_path, prune=True)

    assert result == {f"{ORG}/gone.md": "deleted", f"{ORG}/stays.md": "unchanged"}
    assert _tracked(tmp_path / ORG) == ["/stays.md"]


def test_prune_forgets_a_project_folder_already_deleted_by_hand(server, client, tmp_path):
    server.add_project("p1", "Gone")
    server.add_project("p2", "Stays")
    client.projects.pull_all(tmp_path)
    del server.projects["p1"]
    shutil.rmtree(tmp_path / "gone")

    result = client.projects.pull_all(tmp_path, prune=True)

    assert result.deleted == ["gone"]
    assert _tracked(tmp_path) == ["p2"]


# ------------------------------------------------------- a folder that can't be removed


def _gone_project(server, client, tmp_path) -> Path:
    """The folder of a project pulled once and then deleted on the web."""
    server.add_project("p1", "Gone")
    server.add_doc("p1", "d1", "notes.md", content="words")
    server.add_project("p2", "Stays")
    client.projects.pull_all(tmp_path)
    del server.projects["p1"]
    return tmp_path / "gone"


def _not_saved(result) -> list[tuple[str, str, str, str]]:
    return [(item.kind, item.id, item.name, item.reason) for item in result.not_saved]


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes from any folder")
def test_a_project_folder_that_cant_be_removed_is_reported_and_tried_again(
    server, client, tmp_path
):
    folder = _gone_project(server, client, tmp_path)

    (folder / "docs").chmod(0o500)  # nothing can be deleted from it
    try:
        result = client.projects.pull_all(tmp_path, prune=True)
    finally:
        (folder / "docs").chmod(0o700)

    assert _not_saved(result) == [
        ("project", "p1", "gone", "local file (EACCES, folder not removed)")
    ]
    assert result.deleted == []
    assert (folder / "docs" / "notes.md").exists()
    assert not (folder / "project.md").exists()  # the rest of it was removed
    assert _tracked(tmp_path) == ["p1", "p2"]
    [gone] = [project for project in result.projects if project.deleted_on_web]
    assert (gone.ok, gone.path) == (True, folder)  # there's nothing to pull again
    assert list(result) == ["Stays"]

    result = client.projects.pull_all(tmp_path, prune=True)

    assert result.deleted == ["gone"]
    assert result.not_saved == []
    assert not folder.exists()
    assert _tracked(tmp_path) == ["p2"]


def test_a_link_in_place_of_a_project_folder_is_reported_and_left_alone(server, client, tmp_path):
    folder = _gone_project(server, client, tmp_path / "mirror")
    elsewhere = tmp_path / "elsewhere"
    folder.rename(elsewhere)
    folder.symlink_to(elsewhere)

    result = client.projects.pull_all(tmp_path / "mirror", prune=True)

    assert [item.id for item in result.not_saved] == ["p1"]
    assert result.deleted == []
    assert folder.is_symlink()
    assert (elsewhere / "docs" / "notes.md").exists()


def test_a_project_folder_on_a_failing_disk_stops_the_pull(server, client, tmp_path, monkeypatch):
    _gone_project(server, client, tmp_path)
    real = os.unlink

    def unlink(path, *, dir_fd=None):
        if dir_fd is not None and path == "project.md":  # how `rmtree` deletes
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        real(path, dir_fd=dir_fd)

    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", unlink)
        with pytest.raises(OSError, match=os.strerror(errno.EIO)):
            client.projects.pull_all(tmp_path, prune=True)

    assert _tracked(tmp_path) == ["p1", "p2"]


def _gone_chat(server, client, tmp_path) -> Path:
    """The images folder of a chat pulled once and then deleted on the web."""
    server.add_chat("c1", "gone", project=P, files=[image("img-1")])
    client.conversations.pull(P, tmp_path)
    del server.conversations["c1"]
    server.add_chat("c2", "new", project=P)
    return tmp_path / "attachments" / "c1"


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes from any folder")
@pytest.mark.parametrize("mode", [0o500, 0o000])
def test_a_chat_whose_images_cant_be_removed_is_kept_reported_and_tried_again(
    server, client, tmp_path, mode
):
    images = _gone_chat(server, client, tmp_path)

    images.chmod(mode)
    try:
        result = client.conversations.pull(P, tmp_path, prune=True)
    finally:
        images.chmod(0o700)

    assert _not_saved(result) == [
        ("conversation", "c1", "gone-c1.md", "local file (EACCES, images not removed)")
    ]
    assert (tmp_path / "gone-c1.md").exists()
    assert (images / "img-1-shot.webp").exists()
    assert _tracked(tmp_path) == ["c1", "c2"]  # the run's manifest was saved

    result = client.conversations.pull(P, tmp_path, prune=True)

    assert result.not_saved == []
    assert result["gone-c1.md"] == "deleted"
    assert not (tmp_path / "gone-c1.md").exists()
    assert not images.exists()
    assert _tracked(tmp_path) == ["c2"]


def test_a_chats_images_on_a_failing_disk_stop_the_pull(server, client, tmp_path, monkeypatch):
    _gone_chat(server, client, tmp_path)
    real = os.unlink

    def unlink(path, *, dir_fd=None):
        if dir_fd is not None and path == "img-1-shot.webp":  # how `rmtree` deletes
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        real(path, dir_fd=dir_fd)

    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", unlink)
        with pytest.raises(OSError, match=os.strerror(errno.EIO)):
            client.conversations.pull(P, tmp_path, prune=True)

    assert (tmp_path / "gone-c1.md").exists()
    assert "c1" in _tracked(tmp_path)


def _points_nowhere(link: Path, scratch: Path) -> None:
    link.symlink_to(scratch / "not-mounted")


def _points_at_itself(link: Path, scratch: Path) -> None:
    link.symlink_to(link)


def _points_past_a_locked_folder(link: Path, scratch: Path) -> None:
    (scratch / "locked" / "target").mkdir(parents=True)
    link.symlink_to(scratch / "locked" / "target")
    (scratch / "locked").chmod(0o000)


BROKEN_LINKS = pytest.mark.parametrize(
    "make_link",
    [
        _points_nowhere,
        _points_at_itself,
        pytest.param(
            _points_past_a_locked_folder,
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root searches any folder"),
        ),
    ],
)


@pytest.fixture()
def unlock(tmp_path):
    yield
    if (tmp_path / "locked").exists():
        (tmp_path / "locked").chmod(0o700)


@BROKEN_LINKS
def test_a_link_to_nothing_reachable_in_place_of_a_project_folder_is_reported(
    server, client, tmp_path, unlock, make_link
):
    out = tmp_path / "mirror"
    folder = _gone_project(server, client, out)
    shutil.rmtree(folder)
    make_link(folder, tmp_path)

    result = client.projects.pull_all(out, prune=True)

    assert [item.id for item in result.not_saved] == ["p1"]
    assert result.deleted == []
    assert folder.is_symlink()
    assert _tracked(out) == ["p1", "p2"]


@BROKEN_LINKS
def test_a_link_to_nothing_reachable_in_place_of_a_chats_images_is_reported(
    server, client, tmp_path, unlock, make_link
):
    out = tmp_path / "mirror"
    images = _gone_chat(server, client, out)
    shutil.rmtree(images)
    make_link(images, tmp_path)

    result = client.conversations.pull(P, out, prune=True)

    assert [item.id for item in result.not_saved] == ["c1"]
    assert (out / "gone-c1.md").exists()
    assert images.is_symlink()
    assert _tracked(out) == ["c1", "c2"]


def test_a_project_new_to_a_run_that_stops_in_the_prune_is_tracked(
    server, client, tmp_path, monkeypatch
):
    _gone_project(server, client, tmp_path)
    server.add_project("p3", "New")
    real = os.unlink

    def unlink(path, *, dir_fd=None):
        if dir_fd is not None and path == "project.md":  # how `rmtree` deletes
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        real(path, dir_fd=dir_fd)

    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", unlink)
        with pytest.raises(OSError, match=os.strerror(errno.EIO)):
            client.projects.pull_all(tmp_path, prune=True)

    assert _tracked(tmp_path) == ["p1", "p2", "p3"]

"""What keeps a pull from deleting, overwriting or crashing when nothing asked it to."""

import errno
import json
import os
import shutil
import unicodedata
from pathlib import Path

import pytest

from claude_client import ClaudeClient, _manifest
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


# ----------------------------------------------- two names that are one folder or file


def _folded(name: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _disk_folds_names(tmp_path: Path) -> bool:
    (tmp_path / "Straße.probe").write_text("x")
    return (tmp_path / "Strasse.probe").exists()


def _one_folder_for_two_projects(server, client, out: Path) -> None:
    """
    A mirror where "two" is the folder of "one". On a disk that folds names, two names like
    "straße" and "strasse" are that; here a link stands in for it, so it means the same anywhere.
    """
    server.add_project("p1", "One")
    server.add_doc("p1", "d1", "one.md", content="1")
    server.add_project("p2", "Two")
    server.add_doc("p2", "d2", "two.md", content="2")
    client.projects.pull_all(out)
    shutil.rmtree(out / "two")
    (out / "two").symlink_to(out / "one")


@pytest.mark.parametrize("gone", ["p1", "p2"])
def test_pruning_a_project_never_deletes_the_folder_it_shares_with_a_live_one(
    server, client, tmp_path, gone
):
    _one_folder_for_two_projects(server, client, tmp_path)
    live = "p2" if gone == "p1" else "p1"
    del server.projects[gone]

    result = client.projects.pull_all(tmp_path, prune=True)

    assert result.deleted == []
    assert result.not_saved == []
    [kept] = result.projects
    assert kept.uuid == live
    assert (kept.path / "project.md").exists()
    assert list((kept.path / "docs").glob("*.md"))


def test_two_live_projects_that_share_a_folder_get_one_each(server, client, tmp_path):
    _one_folder_for_two_projects(server, client, tmp_path)

    for _ in range(2):  # the second run must find both where the first left them
        result = client.projects.pull_all(tmp_path, prune=True)

        first, second = result.projects
        assert first.path == tmp_path / "one"  # the first in the manifest keeps it
        assert second.path == tmp_path / "two-p2"
        assert [p.name for p in (first.path / "docs").glob("*.md")] == ["one.md"]
        assert [p.name for p in (second.path / "docs").glob("*.md")] == ["two.md"]
        assert result.deleted == []


@pytest.mark.parametrize(
    ("first", "second"),
    [("Straße", "Strasse"), ("\ufb01le", "file"), ("\uac00", "\u1100\u1161")],
    ids=["sharp-s", "ligature", "composed"],
)
def test_new_projects_whose_names_a_disk_may_take_for_one_get_their_own_folders(
    server, client, tmp_path, first, second
):
    server.add_project("p1", first)
    server.add_doc("p1", "d1", "one.md", content="1")
    server.add_project("p2", second)
    server.add_doc("p2", "d2", "two.md", content="2")

    for _ in range(2):
        result = client.projects.pull_all(tmp_path, prune=True)

        folders = [project.path for project in result.projects]
        assert len({_folded(folder.name) for folder in folders}) == 2
        assert [p.name for p in (folders[0] / "docs").glob("*.md")] == ["one.md"]
        assert [p.name for p in (folders[1] / "docs").glob("*.md")] == ["two.md"]


def test_a_new_project_never_takes_the_folder_of_a_deleted_one(server, client, tmp_path):
    server.add_project("p1", "Straße")
    client.projects.pull_all(tmp_path)
    del server.projects["p1"]
    server.add_project("p2", "Strasse")

    client.projects.pull_all(tmp_path)
    result = client.projects.pull_all(tmp_path, prune=True)

    assert result.deleted == ["straße"]
    assert (result["Strasse"].path / "project.md").exists()


def _two_folders_apart(server, client, tmp_path) -> Path:
    """
    A mirror with "straße" and "strasse", as an older client left it on a disk that keeps
    them apart: it told them apart by their exact names. Skips on a disk that doesn't.
    """
    if _disk_folds_names(tmp_path):
        pytest.skip("this disk takes the two names for one")
    out = tmp_path / "mirror"
    server.add_project("p1", "Straße")
    server.add_project("p2", "Other")
    client.projects.pull_all(out)
    (out / "other").rename(out / "strasse")
    manifest = json.loads((out / MANIFEST_NAME).read_text())
    manifest["p2"]["filename"] = "strasse"
    (out / MANIFEST_NAME).write_text(json.dumps(manifest))
    server.projects["p2"]["name"] = "Strasse"
    return out


def test_two_folders_an_existing_mirror_keeps_apart_are_not_renamed(server, client, tmp_path):
    out = _two_folders_apart(server, client, tmp_path)

    result = client.projects.pull_all(out, prune=True)

    assert [project.path.name for project in result.projects] == ["straße", "strasse"]


def test_a_folder_is_not_renamed_because_the_other_one_is_missing(server, client, tmp_path):
    out = _two_folders_apart(server, client, tmp_path)
    shutil.rmtree(out / "straße")
    (out / "strasse" / "marker").write_text("x")

    result = client.projects.pull_all(out, prune=True)

    assert [project.path.name for project in result.projects] == ["straße", "strasse"]
    assert (out / "strasse" / "marker").exists()
    assert result.deleted == []


def test_renaming_a_chat_to_a_name_the_disk_may_take_for_the_old_one_keeps_it(
    server, client, tmp_path
):
    server.add_chat("same0000-a", "Straße", "kept words")
    client.conversations.pull_standalone(tmp_path)
    server.conversations["same0000-a"].update(name="Strasse", updated_at="t2")

    client.conversations.pull_standalone(tmp_path, prune=True)

    assert "kept words" in (tmp_path / "strasse-same0000.md").read_text()


def test_renaming_a_memory_file_to_a_name_the_disk_may_take_for_the_old_one_keeps_it(
    server, client, tmp_path
):
    server.memory[ORG] = {"/straße.md": ("v1", "old words")}
    client.memory.pull(tmp_path)
    server.memory[ORG] = {"/strasse.md": ("v1", "kept words")}

    client.memory.pull(tmp_path, prune=True)

    assert (tmp_path / ORG / "strasse.md").read_text() == "kept words"


def test_pruning_a_chat_never_deletes_the_file_it_shares_with_a_live_one(server, client, tmp_path):
    server.add_chat("aaaaaaaa-1", "live", "kept words")
    server.add_chat("bbbbbbbb-2", "gone")
    client.conversations.pull_standalone(tmp_path)
    (tmp_path / "gone-bbbbbbbb.md").unlink()
    os.link(tmp_path / "live-aaaaaaaa.md", tmp_path / "gone-bbbbbbbb.md")  # two names, one file
    del server.conversations["bbbbbbbb-2"]

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert "deleted" not in result.values()
    assert (tmp_path / "gone-bbbbbbbb.md").exists()


def test_pruning_a_memory_file_never_deletes_the_file_it_shares_with_a_live_one(
    server, client, tmp_path
):
    server.memory[ORG] = {"/live.md": ("v1", "kept words"), "/gone.md": ("v1", "words")}
    client.memory.pull(tmp_path)
    (tmp_path / ORG / "gone.md").unlink()
    os.link(tmp_path / ORG / "live.md", tmp_path / ORG / "gone.md")  # two names, one file
    del server.memory[ORG]["/gone.md"]

    result = client.memory.pull(tmp_path, prune=True)

    assert "deleted" not in result.values()
    assert (tmp_path / ORG / "gone.md").exists()


# ------------------------------------------------------- a name that can't be compared


def _cant_compare(monkeypatch, path: Path, code: int = errno.EACCES) -> None:
    """Looking at `path` to compare it with other names fails. All else is real."""
    real = _manifest.identity

    def identity(other: Path):
        if other == path:
            raise OSError(code, os.strerror(code))
        return real(other)

    monkeypatch.setattr(_manifest, "identity", identity)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches any folder")
def test_a_memory_folder_that_cant_be_entered_holds_the_prune_back_and_the_pull_goes_on(
    server, client, tmp_path
):
    server.orgs.append("org-2")
    server.memory[ORG] = {"/topics/live.md": ("v1", "a"), "/gone.md": ("v1", "b")}
    server.memory["org-2"] = {}
    client.memory.pull(tmp_path)
    del server.memory[ORG]["/gone.md"]
    server.memory["org-2"]["/new.md"] = ("v1", "c")

    (tmp_path / ORG / "topics").chmod(0o000)
    try:
        result = client.memory.pull(tmp_path, prune=True)
    finally:
        (tmp_path / ORG / "topics").chmod(0o700)

    assert [(item.id, item.reason) for item in result.not_saved] == [
        (f"{ORG}/topics/live.md", "local file (EACCES)"),
        (f"{ORG}/gone.md", "local file (EACCES)"),
    ]
    assert result[f"{ORG}/gone.md"] == "failed"
    assert (tmp_path / ORG / "gone.md").exists()
    assert sorted(_tracked(tmp_path / ORG)) == ["/gone.md", "/topics/live.md"]
    assert (tmp_path / "org-2" / "new.md").exists()

    assert client.memory.pull(tmp_path, prune=True)[f"{ORG}/gone.md"] == "deleted"


def test_a_project_folder_that_cant_be_compared_is_reported_and_kept(
    server, client, tmp_path, monkeypatch
):
    folder = _gone_project(server, client, tmp_path)
    _cant_compare(monkeypatch, folder)

    result = client.projects.pull_all(tmp_path, prune=True)

    assert _not_saved(result) == [
        ("project", "p1", "gone", "local file (EACCES, folder not removed)")
    ]
    assert result.deleted == []
    assert folder.exists()
    assert _tracked(tmp_path) == ["p1", "p2"]


def test_a_chat_file_that_cant_be_compared_is_reported_and_kept(
    server, client, tmp_path, monkeypatch
):
    images = _gone_chat(server, client, tmp_path)
    _cant_compare(monkeypatch, tmp_path / "gone-c1.md")

    result = client.conversations.pull(P, tmp_path, prune=True)

    assert [(item.id, item.reason) for item in result.not_saved] == [("c1", "local file (EACCES)")]
    assert (tmp_path / "gone-c1.md").exists()
    assert images.exists()
    assert _tracked(tmp_path) == ["c1", "c2"]


def test_an_uploaded_file_that_cant_be_compared_is_reported_and_kept(
    server, client, tmp_path, monkeypatch
):
    server.add_project(P)
    server.add_file(P, "f1", "gone.pdf")
    client.projects.pull(P, tmp_path)
    server.files[P].clear()
    _cant_compare(monkeypatch, tmp_path / "files" / "f1-gone.pdf")

    result = client.projects.pull(P, tmp_path, prune=True)

    assert [item.id for item in result.not_saved] == ["f1"]
    assert (tmp_path / "files" / "f1-gone.pdf").exists()
    assert _tracked(tmp_path / "files") == ["f1"]


def test_a_renamed_docs_old_file_that_cant_be_compared_is_removed_by_a_later_prune(
    server, client, tmp_path, monkeypatch
):
    server.add_project(P)
    server.add_doc(P, "d1", "old.md", content="words")
    client.docs.pull(P, tmp_path)
    server.docs[P][0]["file_name"] = "new.md"

    with monkeypatch.context() as patched:
        _cant_compare(patched, tmp_path / "old.md")
        result = client.docs.pull(P, tmp_path, prune=True)

    assert [item.id for item in result.not_saved] == ["d1"]
    assert (tmp_path / "old.md").exists()

    assert client.docs.pull(P, tmp_path, prune=True) == {"new.md": "unchanged", "old.md": "deleted"}


def test_a_name_on_a_failing_disk_that_cant_be_compared_stops_the_pull(
    server, client, tmp_path, monkeypatch
):
    _gone_chat(server, client, tmp_path)
    _cant_compare(monkeypatch, tmp_path / "gone-c1.md", errno.EIO)

    with pytest.raises(OSError, match=os.strerror(errno.EIO)):
        client.conversations.pull(P, tmp_path, prune=True)

    assert (tmp_path / "gone-c1.md").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes from any folder")
@pytest.mark.parametrize("stuck", ["c1", "c2", None])
def test_two_chats_in_one_file_lose_it_only_when_both_are_removed(server, client, tmp_path, stuck):
    server.add_chat("c1", "one", project=P, files=[image("img-1")])
    server.add_chat("c2", "two", project=P, files=[image("img-2")])
    client.conversations.pull(P, tmp_path)
    # What an older client left: two chats saved under one name.
    manifest = json.loads((tmp_path / MANIFEST_NAME).read_text())
    (tmp_path / manifest["c2"]["filename"]).unlink()
    manifest["c2"]["filename"] = manifest["c1"]["filename"]
    (tmp_path / MANIFEST_NAME).write_text(json.dumps(manifest))
    server.conversations.clear()

    if stuck:
        (tmp_path / "attachments" / stuck).chmod(0o500)
    try:
        client.conversations.pull(P, tmp_path, prune=True)
    finally:
        if stuck:
            (tmp_path / "attachments" / stuck).chmod(0o700)

    assert (tmp_path / "one-c1.md").exists() == bool(stuck)
    assert _tracked(tmp_path) == ([stuck] if stuck else [])

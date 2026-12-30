"""What keeps a pull from deleting, overwriting or crashing when nothing asked it to."""

import json
import shutil
from pathlib import Path

import pytest

from claude_client import ClaudeClient
from claude_client._manifest import MANIFEST_NAME

from .fake_claude import ORG, FakeClaude, status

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

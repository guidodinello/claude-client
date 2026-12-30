"""What keeps a pull from deleting, overwriting or crashing when nothing asked it to."""

import pytest

from claude_client import ClaudeClient

from .fake_claude import FakeClaude


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient("sk-ant-sid01-marker-token")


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

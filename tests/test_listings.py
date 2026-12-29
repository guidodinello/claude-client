"""How a pull walks claude.ai's listings."""

import pytest

from claude_client import ClaudeClient

from .fake_claude import FakeClaude, FakeResponse

P = "p1"


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient("sk-ant-sid01-marker-token")


def _add_chats(server, count: int, project: str | None = None, prefix: str = "chat") -> list[str]:
    uuids = [f"{prefix}-{number:03}" for number in range(count)]
    for uuid in uuids:
        server.add_chat(uuid, project=project)
    return uuids


def _listed(chats: list[dict]) -> list[str]:
    return [chat["uuid"] for chat in chats]


# ------------------------------------------------------------------------------ paging


@pytest.mark.parametrize("page_cap", [7, 30, 1000])
def test_every_chat_is_listed_whatever_size_the_pages_come_in(server, client, page_cap):
    server.page_cap = page_cap
    in_project = _add_chats(server, 65, P, "project")
    standalone = _add_chats(server, 65)

    assert _listed(client.conversations.list(P)) == in_project
    assert _listed(client.conversations.list_standalone()) == standalone


def test_a_page_with_only_project_chats_does_not_end_the_standalone_listing(
    server, client, tmp_path
):
    """Ending there would make a prune delete every standalone chat after it."""
    server.page_cap = 10
    (first, *_) = _add_chats(server, 1, prefix="first")
    _add_chats(server, 25, P, "project")
    (last, *_) = _add_chats(server, 1, prefix="last")

    assert _listed(client.conversations.list_standalone()) == [first, last]
    client.conversations.pull_standalone(tmp_path)
    assert "deleted" not in client.conversations.pull_standalone(tmp_path, prune=True).values()


def test_a_chat_that_shows_up_in_two_pages_is_listed_once(server, client):
    """A chat updated in the middle of a listing moves the others to the next page."""
    _add_chats(server, 3, P)
    chats = list(server.conversations.values())
    pages = {
        "offset=0": {"data": chats[:2], "pagination": {"has_more": True}},
        "offset=2": {"data": chats[1:], "pagination": {"has_more": False}},
    }
    server.faults = {fragment: FakeResponse.of(page) for fragment, page in pages.items()}
    assert _listed(client.conversations.list(P)) == ["chat-000", "chat-001", "chat-002"]


def test_a_standalone_listing_that_ignores_the_offset_ends(server, client):
    _add_chats(server, 3)
    server.faults["/chat_conversations?"] = FakeResponse.of(list(server.conversations.values()))

    assert len(client.conversations.list_standalone()) == 3


@pytest.mark.parametrize("repeated", [False, True], ids=["empty", "repeated"])
def test_a_page_with_nothing_new_that_promises_more_fails_the_listing(
    server, client, tmp_path, repeated
):
    """The rest of the chats can't be seen, so a prune would delete them."""
    server.add_project(P)
    _add_chats(server, 3, P)
    client.projects.pull_all(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    chats = list(server.conversations.values())[:1]
    more = {"pagination": {"has_more": True}}
    server.faults["offset=0"] = FakeResponse.of({"data": chats, **more})
    server.faults["conversations_v2"] = FakeResponse.of({"data": chats * repeated, **more})

    result = client.projects.pull_all(tmp_path, prune=True)

    assert [(str(n.kind), n.id, str(n.cause)) for n in result.not_saved] == [
        ("project", P, "malformed")
    ]
    assert sorted(tmp_path.rglob("*")) == before

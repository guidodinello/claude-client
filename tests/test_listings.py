"""How a pull walks claude.ai's listings, and what it still asks for once it must stop."""

import errno
import logging
import re
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from curl_cffi.requests.exceptions import RequestException

from claude_client import AuthError, ClaudeClient, NotFoundError, _manifest
from claude_client.resources.conversations import _STANDALONE_PAGE_LIMIT

from .fake_claude import DEAD_TOKEN, FakeClaude, FakeResponse, status

P = "p1"
WORKERS = 5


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


def test_a_short_standalone_page_with_nothing_new_is_the_end(server, client):
    """A chat created meanwhile moves the last one onto a page of its own."""
    _add_chats(server, 3)
    chats = list(server.conversations.values())
    server.faults["offset=3"] = FakeResponse.of(chats[-1:])

    assert _listed(client.conversations.list_standalone()) == ["chat-000", "chat-001", "chat-002"]


def test_a_full_standalone_page_with_nothing_new_fails_the_listing(server, client, tmp_path):
    """The offset was ignored, so the rest can't be seen and a prune would delete it."""
    _add_chats(server, _STANDALONE_PAGE_LIMIT + 1)
    client.conversations.pull_standalone(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    first_page = list(server.conversations.values())[:_STANDALONE_PAGE_LIMIT]
    server.faults["/chat_conversations?"] = FakeResponse.of(first_page)

    with pytest.raises(ValueError, match="only some"):
        client.conversations.pull_standalone(tmp_path, prune=True)

    assert sorted(tmp_path.rglob("*")) == before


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


# ------------------------------------------------- a listing that can't be read as a list


# Each listing: its URL, the call that prunes by it, and what the log calls it.
BARE_LISTINGS = {
    "projects": ("/projects", "projects", "the projects"),
    "docs": (f"/projects/{P}/docs", "projects", "the project's docs"),
    "standalone chats": ("/chat_conversations?", "standalone", "the standalone conversations"),
}
ENVELOPED_LISTINGS = {
    "project chats": ("/conversations_v2", "projects", "the project's conversations"),
    "memory": ("/melange/list", "memory", "the memory files"),
}
FAILS_ONLY_ITS_PROJECT = {"docs", "project chats"}
NOT_LISTS = {"object": {}, "text": "", "null": None}


def _unreadable_answers():
    for name in [*BARE_LISTINGS, *ENVELOPED_LISTINGS]:
        for shape, body in NOT_LISTS.items():
            yield pytest.param(name, body, id=f"{name}-{shape}")
    for name in BARE_LISTINGS:
        page = {"data": [], "has_more": True}
        yield pytest.param(name, page, id=f"{name}-partial")
    for name in ENVELOPED_LISTINGS:
        for shape, data in NOT_LISTS.items():
            page = {"data": data, "pagination": {"has_more": False}}
            yield pytest.param(name, page, id=f"{name}-data is {shape}")
        page = {"data": [], "pagination": {"has_more": True}}
        yield pytest.param(name, page, id=f"{name}-partial")
        page = {"pagination": {"has_more": False}}
        yield pytest.param(name, page, id=f"{name}-without data")
    yield pytest.param("project chats", {"data": []}, id="project chats-without pagination")
    page = {"data": [], "pagination": {}}
    yield pytest.param("project chats", page, id="project chats-without has_more")
    yield pytest.param("memory", {"data": [], "has_more": True}, id="memory-partial, top level")


def _pull(client, what: str, out: Path):
    match what:
        case "projects":
            return client.projects.pull_all(out, prune=True)
        case "standalone":
            return client.conversations.pull_standalone(out, prune=True)
        case "memory":
            return client.memory.pull(out, prune=True)


def _warnings(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.parametrize(("listing", "answer"), list(_unreadable_answers()))
def test_a_listing_that_cannot_be_read_deletes_nothing_and_fails(
    server, client, tmp_path, caplog, listing, answer
):
    """Read as an empty list, it would say that everything was deleted on the web."""
    fragment, pull, called = (BARE_LISTINGS | ENVELOPED_LISTINGS)[listing]
    server.add_project(P)
    server.add_doc(P, "doc-1", "notes.md", content="notes")
    _add_chats(server, 2, P, "project")
    _add_chats(server, 2)
    server.memory["org-1"] = {"/profile.md": ("v1", "profile"), "/topics/a.md": ("v1", "a")}
    _pull(client, pull, tmp_path)
    before = _everything(tmp_path)
    assert len(before) > 2  # the manifest and what it lists
    server.faults[fragment] = FakeResponse.of(answer)

    if listing in FAILS_ONLY_ITS_PROJECT:
        result = _pull(client, pull, tmp_path)
        assert [(str(n.kind), n.id, str(n.cause)) for n in result.not_saved] == [
            ("project", P, "malformed")
        ]
    else:
        with pytest.raises(ValueError, match=r"claude\.ai (sent|listed)"):
            _pull(client, pull, tmp_path)

    assert _everything(tmp_path) == before
    assert called in _warnings(caplog)


def test_a_later_standalone_page_that_cannot_be_read_deletes_nothing(server, client, tmp_path):
    """Taken for the end of the list, it would hide the chats that come after."""
    server.page_cap = 2
    _add_chats(server, 3)
    client.conversations.pull_standalone(tmp_path)
    before = _everything(tmp_path)
    server.faults["offset=2"] = FakeResponse.of({})

    with pytest.raises(ValueError, match="standalone conversations"):
        client.conversations.pull_standalone(tmp_path, prune=True)

    assert _everything(tmp_path) == before


@pytest.mark.parametrize("answer", [{}, "", None])
def test_a_projects_listing_that_cannot_be_read_is_not_a_missing_project(server, client, answer):
    server.add_project(P)
    server.faults["/projects"] = FakeResponse.of(answer)

    with pytest.raises(ValueError, match="the projects"):
        client.projects.find_org(P)


@pytest.mark.parametrize(
    "last_page",
    [{}, {"has_more": False}, {"pagination": None}, {"pagination": {"has_more": False}}],
)
def test_a_memory_listing_without_more_pages_is_accepted(server, client, last_page):
    server.faults["/melange/list"] = FakeResponse.of({"data": [], **last_page})

    assert client.memory.list_entries() == []


# --------------------------------------------------------- an account with nothing in it


def test_a_new_directory_for_an_account_without_projects(server, client, tmp_path):
    out = tmp_path / "new" / "mirror"

    assert client.projects.pull_all(out) == {}
    assert _manifest.load(out) == {}
    assert out.is_dir()


def test_a_failed_project_listing_creates_nothing(server, client, tmp_path):
    server.faults["/projects"] = status(500)

    with pytest.raises(RequestException):
        client.projects.pull_all(tmp_path / "new")

    assert not (tmp_path / "new").exists()


PULLS = {
    "pull_all": lambda client, out, **kw: client.projects.pull_all(out, **kw),
    "pull_standalone": lambda client, out, **kw: client.conversations.pull_standalone(out, **kw),
}


@pytest.fixture()
def account_without_orgs(server):
    """A client that finds no organization with chats. A new one, since they are cached."""

    def _client() -> ClaudeClient:
        server.orgs = []
        return ClaudeClient("sk-ant-sid01-marker-token")

    return _client


def _everything(directory: Path) -> dict[str, bytes]:
    return {str(path): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize("pull", PULLS)
def test_no_organization_over_a_backup_is_an_error_and_touches_nothing(
    server, client, tmp_path, account_without_orgs, pull, prune
):
    server.add_project(P)
    _add_chats(server, 2)
    _add_chats(server, 2, P, "project")
    PULLS[pull](client, tmp_path)
    before = _everything(tmp_path)

    with pytest.raises(NotFoundError, match="organization"):
        PULLS[pull](account_without_orgs(), tmp_path, prune=prune)

    assert _everything(tmp_path) == before


@pytest.mark.parametrize("damage", [b"not json", b"\xff\xfe", b"[]"])
@pytest.mark.parametrize("pull", PULLS)
def test_no_organization_over_a_damaged_manifest_is_an_error_too(
    tmp_path, account_without_orgs, pull, damage
):
    (tmp_path / _manifest.MANIFEST_NAME).write_bytes(damage)

    with pytest.raises(NotFoundError):
        PULLS[pull](account_without_orgs(), tmp_path, prune=True)

    assert _everything(tmp_path) == {str(tmp_path / _manifest.MANIFEST_NAME): damage}


@pytest.mark.parametrize("pull", PULLS)
def test_no_organization_without_a_backup_is_only_a_warning(
    tmp_path, account_without_orgs, caplog, pull
):
    result = PULLS[pull](account_without_orgs(), tmp_path / "new", prune=True)

    assert result == {}
    assert result.not_saved == []
    assert not (tmp_path / "new").exists()
    assert "organization" in caplog.text


def test_no_organization_over_a_pull_that_found_nothing_is_only_a_warning(
    client, tmp_path, account_without_orgs
):
    client.projects.pull_all(tmp_path)

    assert account_without_orgs().projects.pull_all(tmp_path) == {}


# ----------------------------------------------------------- requests after a hard stop


def _slow_down(server, seconds: dict[str, float]) -> None:
    """Make these chats take that long to arrive. The rest arrive at once."""
    answer = server._answer

    def slow_answer(url: str, payload: dict | None) -> FakeResponse:
        found = re.search(r"/chat_conversations/([^/?]+)", url)
        if found and found[1] in seconds:
            time.sleep(seconds[found[1]])
        return answer(url, payload)

    server._answer = slow_answer


@pytest.mark.parametrize("dies_at", [0, 1, 7])
def test_an_expired_token_leaves_the_queued_chats_unasked(server, client, tmp_path, dies_at):
    """Even when an earlier chat is slow, so the error isn't the first thing to arrive."""
    uuids = _add_chats(server, 100)
    server.faults[f"/{uuids[dies_at]}?"] = DEAD_TOKEN
    seconds = {**dict.fromkeys(uuids, 0.05), uuids[0]: 0.3}
    del seconds[uuids[dies_at]]
    _slow_down(server, seconds)

    with pytest.raises(AuthError):
        client.conversations.pull_standalone(tmp_path)

    assert len(server.chat_requests()) <= dies_at + 2 * WORKERS


def test_a_full_disk_leaves_the_queued_chats_unasked(server, client, tmp_path):
    uuids = _add_chats(server, 100)
    _slow_down(server, dict.fromkeys(uuids[1:], 0.05))
    disk_full = OSError(errno.ENOSPC, "No space left on device")

    with (
        patch.object(Path, "write_bytes", side_effect=disk_full),
        pytest.raises(OSError, match="No space left"),
    ):
        client.conversations.pull_standalone(tmp_path)

    assert len(server.chat_requests()) <= 1 + 2 * WORKERS

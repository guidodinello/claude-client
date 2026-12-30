"""
Items whose uuids start with the same 8 characters. claude.ai's uuids begin with the time, so
two chats started within about a minute of each other share them, and so do two projects.
"""

import json
import shutil
from pathlib import Path

import pytest

from claude_client import ClaudeClient
from claude_client._manifest import MANIFEST_NAME

from .fake_claude import ORG, FakeClaude, FakeResponse, message, status

P = "project-1"
ONE, TWO = "aaaaaaaa-1", "aaaaaaaa-2"
SHORT = "same-aaaaaaaa.md"
FULL = {uuid: f"same-{uuid}.md" for uuid in (ONE, TWO)}
WORDS = {ONE: "words of one", TWO: "words of two"}


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient("sk-ant-sid01-marker-token")


def _names(directory: Path) -> dict[str, str]:
    """{uuid: file or folder name}, as the manifest has them."""
    saved = json.loads((directory / MANIFEST_NAME).read_text())
    return {uuid: entry["filename"] for uuid, entry in saved.items()}


def _share_one_name(directory: Path, name: str) -> None:
    """Make every manifest entry point to `name`, as an older client left them."""
    path = directory / MANIFEST_NAME
    saved = json.loads(path.read_text())
    path.write_text(json.dumps({uuid: entry | {"filename": name} for uuid, entry in saved.items()}))


# ----------------------------------------------------------------------- conversations


def _add_twins(server, *uuids: str, title: str = "same", **fields) -> None:
    for uuid in uuids:
        server.add_chat(uuid, title, WORDS[uuid], **fields)


def _assert_each_has_its_own(directory: Path, *uuids: str) -> None:
    names = _names(directory)
    assert len({names[uuid] for uuid in uuids}) == len(uuids)
    for uuid in uuids:
        assert WORDS[uuid] in (directory / names[uuid]).read_text()


@pytest.mark.parametrize("order", [(ONE, TWO), (TWO, ONE)])
@pytest.mark.parametrize("in_project", [False, True])
def test_two_new_chats_get_their_full_uuid_in_any_order(
    server, client, tmp_path, order, in_project
):
    server.add_project(P)
    _add_twins(server, *order, project=P if in_project else None)

    if in_project:
        result = client.conversations.pull(P, tmp_path)
    else:
        result = client.conversations.pull_standalone(tmp_path)

    assert result == {FULL[ONE]: "created", FULL[TWO]: "created"}
    _assert_each_has_its_own(tmp_path, ONE, TWO)


def test_a_chat_keeps_its_short_name_when_a_twin_comes(server, client, tmp_path):
    _add_twins(server, ONE)
    client.conversations.pull_standalone(tmp_path)
    _add_twins(server, TWO)

    assert client.conversations.pull_standalone(tmp_path) == {
        SHORT: "unchanged",
        FULL[TWO]: "created",
    }
    _assert_each_has_its_own(tmp_path, ONE, TWO)


def test_a_chat_keeps_its_full_name_when_its_twin_is_gone(server, client, tmp_path):
    _add_twins(server, ONE, TWO)
    client.conversations.pull_standalone(tmp_path)
    del server.conversations[ONE]
    server.conversations[TWO]["updated_at"] = "t2"

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert result == {FULL[TWO]: "unchanged", FULL[ONE]: "deleted"}
    assert _names(tmp_path) == {TWO: FULL[TWO]}


def test_a_new_chat_does_not_overwrite_a_twin_that_is_gone_from_the_web(server, client, tmp_path):
    _add_twins(server, ONE)
    client.conversations.pull_standalone(tmp_path)
    del server.conversations[ONE]
    _add_twins(server, TWO)

    client.conversations.pull_standalone(tmp_path)

    assert WORDS[ONE] in (tmp_path / SHORT).read_text()
    assert WORDS[TWO] in (tmp_path / FULL[TWO]).read_text()


@pytest.mark.parametrize("twin_fails", [False, True])
def test_a_chat_with_the_short_name_is_pruned_though_its_twin_stays(
    server, client, tmp_path, twin_fails
):
    _add_twins(server, ONE)
    client.conversations.pull_standalone(tmp_path)
    _add_twins(server, TWO)
    client.conversations.pull_standalone(tmp_path)
    del server.conversations[ONE]
    if twin_fails:
        server.conversations[TWO]["updated_at"] = "t2"
        server.faults[f"/{TWO}?"] = status(500)

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert result == {
        FULL[TWO]: "not_saved" if twin_fails else "unchanged",
        SHORT: "deleted",
    }
    assert _names(tmp_path) == {TWO: FULL[TWO]}
    _assert_each_has_its_own(tmp_path, TWO)


def test_a_chat_renamed_to_the_title_of_its_twin(server, client, tmp_path):
    _add_twins(server, ONE)
    _add_twins(server, TWO, title="other")
    client.conversations.pull_standalone(tmp_path)
    _add_twins(server, TWO, updated_at="t2")

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert result == {
        SHORT: "unchanged",
        FULL[TWO]: "created",
        "other-aaaaaaaa.md": "deleted",
    }
    _assert_each_has_its_own(tmp_path, ONE, TWO)


def test_a_chat_renamed_after_it_was_listed_does_not_take_a_name_in_use(server, client, tmp_path):
    """The name comes from the chat itself, which may be newer than the listing."""
    _add_twins(server, ONE)
    _add_twins(server, TWO, title="other")
    listed = [dict(chat) for chat in server.conversations.values()]
    server.conversations[TWO]["name"] = "same"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(client.conversations), "list_standalone", lambda _self: listed)
        client.conversations.pull_standalone(tmp_path)

    _assert_each_has_its_own(tmp_path, ONE, TWO)


@pytest.mark.parametrize("orgs", [(ORG, "org-2"), ("org-2", ORG)])
def test_twins_in_two_organizations(server, client, tmp_path, orgs):
    server.orgs = [ORG, "org-2"]
    for uuid, org in zip((ONE, TWO), orgs, strict=True):
        _add_twins(server, uuid, org=org)

    client.conversations.pull_standalone(tmp_path)

    assert _names(tmp_path) == FULL
    _assert_each_has_its_own(tmp_path, ONE, TWO)


@pytest.fixture(params=["one org", "two orgs"])
def shared_file(request, server, client, tmp_path):
    """A mirror by an older client: both chats in one file, which has the words of the second."""
    server.orgs = [ORG, "org-2"]
    _add_twins(server, ONE)
    _add_twins(server, TWO, org=ORG if request.param == "one org" else "org-2")
    client.conversations.pull_standalone(tmp_path)
    (tmp_path / _names(tmp_path)[TWO]).replace(tmp_path / SHORT)
    (tmp_path / _names(tmp_path)[ONE]).unlink()
    _share_one_name(tmp_path, SHORT)
    server.requested.clear()
    return tmp_path


@pytest.mark.parametrize("prune", [False, True])
def test_two_chats_already_in_one_file_are_told_apart_once(server, client, shared_file, prune):
    result = client.conversations.pull_standalone(shared_file, prune=prune)

    pruned = {SHORT: "deleted"} if prune else {}
    assert result == {FULL[ONE]: "created", FULL[TWO]: "created", **pruned}
    assert _names(shared_file) == FULL
    _assert_each_has_its_own(shared_file, ONE, TWO)
    assert (shared_file / SHORT).exists() is not prune  # like any old name

    server.requested.clear()
    assert client.conversations.pull_standalone(shared_file, prune=prune) == {
        FULL[ONE]: "unchanged",
        FULL[TWO]: "unchanged",
    }
    assert server.chat_requests() == []


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize("failing", [ONE, TWO])
def test_telling_two_chats_apart_is_tried_again_if_one_fails(
    server, client, shared_file, failing, prune
):
    server.faults[f"/{failing}?"] = status(500)
    client.conversations.pull_standalone(shared_file, prune=prune)
    server.faults.clear()

    client.conversations.pull_standalone(shared_file, prune=prune)

    saved = ONE if failing == TWO else TWO
    settled = {failing: SHORT, saved: FULL[saved]}
    assert _names(shared_file) == settled
    _assert_each_has_its_own(shared_file, ONE, TWO)

    server.requested.clear()
    client.conversations.pull_standalone(shared_file, prune=prune)
    assert server.chat_requests() == []
    assert _names(shared_file) == settled


NO_CONTENT = FakeResponse.of({"uuid": TWO, "name": "same", "chat_messages": [message(None)]})


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize(
    "fault", [status(500), status(403), NO_CONTENT], ids=["5xx", "403", "no content"]
)
def test_the_only_copy_of_a_chat_that_fails_is_kept_while_told_apart(
    server, client, shared_file, fault, prune
):
    """The file has the words of the second one, and the first one is fetched well."""
    server.faults[f"/{TWO}?"] = fault

    for _ in range(2):
        result = client.conversations.pull_standalone(shared_file, prune=prune)

        assert [item.id for item in result.not_saved] == [TWO]
        assert WORDS[TWO] in (shared_file / SHORT).read_text()
        assert "deleted" not in result.values()
        _assert_each_has_its_own(shared_file, ONE, TWO)


def test_three_chats_in_one_file_are_told_apart_though_two_fail_at_first(server, client, tmp_path):
    three = "aaaaaaaa-3"
    _add_twins(server, ONE, TWO)
    server.add_chat(three, "same", "words of three")
    client.conversations.pull_standalone(tmp_path)
    (tmp_path / FULL[TWO]).replace(tmp_path / SHORT)
    _share_one_name(tmp_path, SHORT)
    server.faults.update({f"/{TWO}?": status(500), f"/{three}?": status(500)})
    client.conversations.pull_standalone(tmp_path, prune=True)
    assert WORDS[TWO] in (tmp_path / SHORT).read_text()
    server.faults.clear()

    client.conversations.pull_standalone(tmp_path, prune=True)

    _assert_each_has_its_own(tmp_path, ONE, TWO)
    assert "words of three" in (tmp_path / _names(tmp_path)[three]).read_text()
    assert not (tmp_path / SHORT).exists()


def test_a_file_shared_with_a_chat_that_is_gone_is_not_fetched_every_time(
    server, client, shared_file
):
    del server.conversations[ONE]

    client.conversations.pull_standalone(shared_file)

    assert server.chat_requests() == []


# ---------------------------------------------------------------------------- projects


def _add_twin_projects(server, *uuids: str) -> None:
    for uuid in uuids:
        server.add_project(uuid, "same")
        server.add_doc(uuid, f"doc-{uuid}", f"{uuid}.md", content=WORDS[uuid])


def _assert_each_project_has_its_own(directory: Path, *uuids: str) -> None:
    names = _names(directory)
    for uuid in uuids:
        docs = directory / names[uuid] / "docs"
        assert [doc.name for doc in docs.glob("*.md")] == [f"{uuid}.md"]


@pytest.mark.parametrize("order", [(ONE, TWO), (TWO, ONE)])
def test_two_new_projects_get_their_full_uuid_in_any_order(server, client, tmp_path, order):
    _add_twin_projects(server, *order)

    client.projects.pull_all(tmp_path, prune=True)

    assert _names(tmp_path) == {ONE: f"same-{ONE}", TWO: f"same-{TWO}"}
    _assert_each_project_has_its_own(tmp_path, ONE, TWO)


def test_new_projects_only_get_as_much_uuid_as_they_need(server, client, tmp_path):
    server.add_project("bbbbbbbb-1", "same")
    _add_twin_projects(server, ONE, TWO)
    server.add_project("cccccccc-1", "alone")

    client.projects.pull_all(tmp_path)

    assert _names(tmp_path) == {
        ONE: f"same-{ONE}",
        TWO: f"same-{TWO}",
        "bbbbbbbb-1": "same-bbbbbbbb",
        "cccccccc-1": "alone",
    }


def test_a_project_named_like_the_folder_of_a_twin_does_not_share_it(server, client, tmp_path):
    other, namesake = "bbbbbbbb-1", "cccccccc-1"
    for uuid, name in ((ONE, "same"), (other, "same"), (namesake, "same aaaaaaaa")):
        server.add_project(uuid, name)
        server.add_doc(uuid, f"doc-{uuid}", f"{uuid}.md", content="words")

    client.projects.pull_all(tmp_path)

    assert _names(tmp_path) == {
        ONE: f"same-{ONE}",
        other: "same-bbbbbbbb",
        namesake: "same-aaaaaaaa",
    }
    _assert_each_project_has_its_own(tmp_path, ONE, other, namesake)


def test_a_long_name_cut_at_a_hyphen_keeps_it(server, client, tmp_path):
    server.add_project(ONE, "x" * 49 + " and more")

    client.projects.pull_all(tmp_path)

    assert _names(tmp_path) == {ONE: "x" * 49 + "-"}


def test_a_new_project_does_not_take_the_folder_of_its_twin(server, client, tmp_path):
    server.add_project("bbbbbbbb-1", "same")
    client.projects.pull_all(tmp_path)
    _add_twin_projects(server, ONE)
    client.projects.pull_all(tmp_path)
    _add_twin_projects(server, TWO)

    client.projects.pull_all(tmp_path, prune=True)

    assert _names(tmp_path) == {
        "bbbbbbbb-1": "same",
        ONE: "same-aaaaaaaa",
        TWO: f"same-{TWO}",
    }
    _assert_each_project_has_its_own(tmp_path, ONE, TWO)


@pytest.fixture()
def shared_folder(server, client, tmp_path):
    """A mirror by an older client: both projects in one folder, whoever was pulled last."""
    _add_twin_projects(server, ONE, TWO)
    client.projects.pull_all(tmp_path)
    (tmp_path / _names(tmp_path)[TWO]).rename(tmp_path / "same-aaaaaaaa")
    shutil.rmtree(tmp_path / _names(tmp_path)[ONE])
    _share_one_name(tmp_path, "same-aaaaaaaa")
    return tmp_path


@pytest.mark.parametrize("listed_first", [ONE, TWO])
def test_two_projects_already_in_one_folder_are_told_apart(
    server, client, shared_folder, listed_first
):
    server.projects = {listed_first: server.projects[listed_first], **server.projects}

    client.projects.pull_all(shared_folder, prune=True)

    assert _names(shared_folder) == {ONE: "same-aaaaaaaa", TWO: "same"}
    _assert_each_project_has_its_own(shared_folder, ONE, TWO)


@pytest.mark.parametrize("gone", [ONE, TWO])
def test_a_folder_shared_with_a_project_that_is_gone_is_kept(server, client, shared_folder, gone):
    del server.projects[gone]
    left = ONE if gone == TWO else TWO

    result = client.projects.pull_all(shared_folder, prune=True)

    assert result.deleted == []
    assert _names(shared_folder)[left] == "same-aaaaaaaa"
    _assert_each_project_has_its_own(shared_folder, left)


@pytest.mark.parametrize("prune", [False, True])
def test_a_project_that_fails_while_told_apart_keeps_both(server, client, shared_folder, prune):
    server.faults[f"/projects/{TWO}"] = status(500)
    client.projects.pull_all(shared_folder, prune=prune)
    server.faults.clear()

    client.projects.pull_all(shared_folder, prune=True)

    _assert_each_project_has_its_own(shared_folder, ONE, TWO)

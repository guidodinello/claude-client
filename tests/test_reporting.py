"""Every pull reports what it could not save, and one bad item never stops the rest."""

import errno
import json
import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from curl_cffi.requests.exceptions import RequestException, Timeout

from claude_client import (
    AuthError,
    ClaudeClient,
    ProjectPullResult,
    UploadError,
    cli,
    migrate_project,
)
from claude_client._files import _TEMP_NAME
from claude_client._manifest import MANIFEST_NAME
from claude_client.resources.docs import DocsResource

from .fake_claude import (
    CLOUDFLARE,
    DEAD_TOKEN,
    MALFORMED,
    ORG,
    FakeClaude,
    FakeResponse,
    image,
    status,
)

TOKEN = "sk-ant-sid01-marker-token"
SECRET = "marker message text"
HALF_EMOJI = "\ud83d"
BAD, GOOD = "bad-chat", "good-chat"
BAD_MD, GOOD_MD = "bad-bad-chat.md", "good-good-cha.md"
P = "p1"


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient(TOKEN)


def _reported(result) -> list[tuple[str, str, str]]:
    return [(str(n.kind), n.id, str(n.cause)) for n in result.not_saved]


def _manifest(directory: Path) -> dict:
    return json.loads((directory / MANIFEST_NAME).read_text())


def _disk_full(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


# ------------------------------------------------- one table of failures, every pull

# What goes wrong with the one bad conversation -> the cause it is reported with.
ITEM_FAILURES = {
    "timeout": (lambda s: s.faults.update({f"/{BAD}?": Timeout("slow", 28)}), "network"),
    "500": (lambda s: s.faults.update({f"/{BAD}?": status(500)}), "http"),
    "429": (lambda s: s.faults.update({f"/{BAD}?": status(429)}), "http"),
    "403": (lambda s: s.faults.update({f"/{BAD}?": status(403)}), "forbidden"),
    "malformed json": (lambda s: s.faults.update({f"/{BAD}?": MALFORMED}), "malformed"),
    # Saving it would replace a good copy with an empty chat.
    "null messages": (lambda s: s.conversations[BAD].update(chat_messages=None), "malformed"),
    "content of an unknown shape": (
        lambda s: s.conversations[BAD]["chat_messages"][0].update(content=7),
        "malformed",
    ),
}
RUN_FAILURES = {"401": status(401), "dead token": DEAD_TOKEN, "cloudflare": CLOUDFLARE}


def _pull_project_chats(client, out):
    return client.conversations.pull(P, out)


def _pull_standalone(client, out):
    return client.conversations.pull_standalone(out)


def _pull_everything(client, out):
    return client.projects.pull_all(out)


PULLS = [
    pytest.param(_pull_project_chats, P, id="conversations.pull"),
    pytest.param(_pull_standalone, None, id="pull_standalone"),
    pytest.param(_pull_everything, P, id="pull_all"),
]


@pytest.mark.parametrize(("pull", "project"), PULLS)
@pytest.mark.parametrize("failure", ITEM_FAILURES)
def test_a_bad_conversation_is_reported_and_the_rest_is_saved(
    server, client, tmp_path, pull, project, failure
):
    break_it, cause = ITEM_FAILURES[failure]
    server.add_project(P)
    server.add_chat(BAD, "bad", project=project)
    server.add_chat(GOOD, "good", project=project)
    break_it(server)

    result = pull(client, tmp_path)

    assert _reported(result) == [("conversation", BAD, cause)]
    assert list(tmp_path.rglob(GOOD_MD))
    assert not list(tmp_path.rglob("*bad-chat*"))


@pytest.mark.parametrize(("pull", "project"), PULLS)
@pytest.mark.parametrize("failure", RUN_FAILURES)
def test_an_expired_token_or_a_cloudflare_block_stops_the_run(
    server, client, tmp_path, pull, project, failure
):
    server.add_project(P)
    server.add_chat(BAD, "bad", project=project)
    server.faults[f"/{BAD}?"] = RUN_FAILURES[failure]

    with pytest.raises(AuthError):
        pull(client, tmp_path)


@pytest.mark.parametrize(("pull", "project"), PULLS)
def test_a_full_disk_stops_the_run(server, client, tmp_path, pull, project):
    server.add_project(P)
    server.add_chat(BAD, "bad", project=project)

    with (
        patch.object(Path, "write_text", _disk_full),
        patch.object(Path, "write_bytes", _disk_full),
        pytest.raises(OSError, match="No space left"),
    ):
        pull(client, tmp_path)


# ------------------------------------------------------- a 403: the item or the token?


def _pull_memory(client, out):
    return client.memory.pull(out)


@pytest.mark.parametrize(
    ("pull", "dies_at"),
    [
        pytest.param(_pull_everything, "/projects/p1/docs", id="pull_all, project"),
        pytest.param(_pull_everything, "/chat-0?", id="pull_all, chat"),
        pytest.param(_pull_standalone, "/chat-s?", id="pull_standalone"),
        pytest.param(_pull_standalone, "/files/", id="pull_standalone, image"),
        pytest.param(_pull_memory, "/a.md", id="memory.pull"),
    ],
)
def test_a_token_that_dies_after_the_listing_stops_the_run(server, client, tmp_path, pull, dies_at):
    server.add_project(P)
    server.add_project("p2", "Second")
    server.add_chat("chat-0", project=P)
    server.add_chat("chat-s", files=[image("img-1")])
    server.memory[ORG] = {"/a.md": ("v1", "a"), "/b.md": ("v1", "b")}
    server.token_dies_at = dies_at

    with pytest.raises(AuthError):
        pull(client, tmp_path)


def test_one_forbidden_chat_among_good_ones_costs_only_itself(server, client, tmp_path):
    server.add_chat("good-1", "first")
    server.add_chat(BAD, "bad")
    server.add_chat("good-2", "last")
    server.faults[f"/{BAD}?"] = status(403)

    result = client.conversations.pull_standalone(tmp_path)

    assert _reported(result) == [("conversation", BAD, "forbidden")]
    assert list(result.values()).count("created") == 2


@pytest.mark.parametrize(
    "error",
    [
        None,
        "account_session_invalid",
        {"details": None},
        {"details": "account_session_invalid"},
        {"details": [{"error_code": "account_session_invalid"}]},
        {"details": {"error_code": None}},
        {"details": {"error_code": "something_else"}},
    ],
)
@pytest.mark.parametrize("fragment", [f"/{BAD}?", "/files/img-1"], ids=["chat", "image"])
def test_any_other_403_body_only_costs_the_item(server, client, tmp_path, fragment, error):
    server.add_chat(BAD, "bad", files=[image("img-1")])
    server.faults[fragment] = FakeResponse.of({"error": error}, 403)

    result = client.conversations.pull_standalone(tmp_path)

    assert [n.cause for n in result.not_saved] == ["forbidden"]


# --------------------------------------------------------------------- conversations


def test_a_failed_conversation_has_a_status_under_its_file_name(server, client, tmp_path):
    server.add_chat(BAD, "bad")
    server.faults[f"/{BAD}?"] = status(500)

    result = client.conversations.pull_standalone(tmp_path)

    assert result == {BAD_MD: "not_saved"}
    assert result.not_saved[0].name == BAD_MD


def test_an_untitled_failed_conversation_still_gets_a_name(server, client, tmp_path):
    server.add_chat(BAD, None)
    server.faults[f"/{BAD}?"] = status(500)

    assert client.conversations.pull_standalone(tmp_path) == {"untitled-bad-chat.md": "not_saved"}


def test_half_an_emoji_is_saved_as_its_escape_everywhere(server, client, tmp_path):
    server.add_project(P)
    server.projects[P]["description"] = f"project {HALF_EMOJI}"
    server.add_doc(P, "d1", "notes.md", content=f"doc {HALF_EMOJI}")
    server.add_chat(GOOD, f"good {HALF_EMOJI}", f"año {HALF_EMOJI}", project=P)

    result = client.projects.pull_all(tmp_path)
    again = client.projects.pull_all(tmp_path)

    assert result.not_saved == again.not_saved == []
    out = tmp_path / "project"
    assert r"project \ud83d" in (out / "project.md").read_text("utf-8")
    assert (out / "docs" / "notes.md").read_text("utf-8") == r"doc \ud83d"
    chat = (out / "conversations" / GOOD_MD).read_text("utf-8")
    assert r"### good \ud83d" in chat
    assert r"año \ud83d" in chat
    assert set(again["Project"].docs.values()) == {"unchanged"}


def test_a_local_file_cut_mid_character_is_rewritten(server, client, tmp_path):
    server.add_chat(BAD, "bad", "año")
    client.conversations.pull_standalone(tmp_path)
    good = (tmp_path / BAD_MD).read_bytes()
    (tmp_path / BAD_MD).write_bytes(good[: good.index("ñ".encode()) + 1])
    server.conversations[BAD]["updated_at"] = "t2"

    result = client.conversations.pull_standalone(tmp_path)

    assert result == {BAD_MD: "updated"}
    assert (tmp_path / BAD_MD).read_bytes() == good


def test_a_failed_conversation_is_not_pruned_and_is_retried(server, client, tmp_path):
    server.add_chat(BAD, "bad", "first version")
    client.conversations.pull_standalone(tmp_path)
    server.add_chat(BAD, "renamed", "second version", updated_at="t2")
    server.faults[f"/{BAD}?"] = status(500)

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert result == {BAD_MD: "not_saved"}  # the name it has on disk
    assert "first version" in (tmp_path / BAD_MD).read_text()

    server.faults.clear()
    client.conversations.pull_standalone(tmp_path)
    assert "second version" in (tmp_path / "renamed-bad-chat.md").read_text()


@pytest.mark.parametrize("prune", [False, True])
def test_a_forced_pull_that_failed_is_tried_again_by_the_next_plain_one(
    server, client, tmp_path, prune
):
    server.add_chat(BAD, "bad", "right")
    server.add_chat(GOOD, "good")
    client.conversations.pull_standalone(tmp_path)
    (tmp_path / BAD_MD).write_text("edited by hand")
    server.faults[f"/{BAD}?"] = status(500)
    client.conversations.pull_standalone(tmp_path, force=True, prune=prune)
    # The backup reads an empty date as an image that failed.
    assert _manifest(tmp_path)[BAD]["updated_at"] == "t1"

    server.faults.clear()
    server.requested.clear()
    result = client.conversations.pull_standalone(tmp_path)

    assert result == {BAD_MD: "updated", GOOD_MD: "unchanged"}
    assert "right" in (tmp_path / BAD_MD).read_text()
    assert server.chat_requests() == [BAD]


def test_a_forced_pull_that_worked_is_not_repeated(server, client, tmp_path):
    server.add_chat(BAD, "bad", files=[image("img-1")])
    server.add_chat(GOOD, "good")
    server.memory[ORG] = {"/a.md": ("v1", "a")}
    _pull_standalone(client, tmp_path / "chats")
    _pull_memory(client, tmp_path / "memory")
    client.conversations.pull_standalone(tmp_path / "chats", force=True)
    client.memory.pull(tmp_path / "memory", force=True)
    server.requested.clear()

    _pull_standalone(client, tmp_path / "chats")
    _pull_memory(client, tmp_path / "memory")

    assert server.chat_requests() == []
    assert not [url for url in server.requested if url.endswith("/melange/read")]


def test_a_plain_pull_that_failed_does_not_change_the_manifest(server, client, tmp_path):
    server.add_chat(BAD, "bad")
    client.conversations.pull_standalone(tmp_path)
    before = _manifest(tmp_path)
    server.conversations[BAD]["updated_at"] = "t2"
    server.faults[f"/{BAD}?"] = status(500)

    client.conversations.pull_standalone(tmp_path)

    assert _manifest(tmp_path) == before


def test_a_forced_memory_pull_that_failed_is_tried_again_by_the_next_plain_one(
    server, client, tmp_path
):
    server.memory[ORG] = {"/a.md": ("v1", "right"), "/b.md": ("v1", "b")}
    client.memory.pull(tmp_path)
    (tmp_path / ORG / "a.md").write_text("edited by hand")
    server.faults["/a.md"] = status(500)
    client.memory.pull(tmp_path, force=True, prune=True)

    server.faults.clear()
    result = client.memory.pull(tmp_path)

    assert result == {f"{ORG}/a.md": "updated", f"{ORG}/b.md": "unchanged"}
    assert (tmp_path / ORG / "a.md").read_text() == "right"


def test_a_failed_conversation_does_not_look_like_a_failed_image(server, client, tmp_path):
    """The backup reads a "failed" status, or a manifest entry with a blank `updated_at`,
    as a failed image, and exits 1 for it."""
    server.add_project(P)
    server.add_chat(BAD, "bad", project=P)
    server.faults[f"/{BAD}?"] = status(500)

    result = client.projects.pull_all(tmp_path)

    assert result["Project"].ok is True
    assert result["Project"].error is None
    assert "failed" not in result["Project"].conversations.values()
    assert _manifest(tmp_path / "project" / "conversations") == {}


NO_JSON_403 = FakeResponse("<html>denied</html>", 403)


@pytest.mark.parametrize(
    ("fault", "cause"),
    [
        (Timeout("slow", 28), "network"),
        (status(403), "forbidden"),
        (NO_JSON_403, "forbidden"),
        (status(500), "http"),
    ],
)
def test_a_failed_image_is_reported_by_its_own_id(server, client, tmp_path, fault, cause):
    server.add_chat(BAD, "bad", files=[image("img-1"), image("img-2")])
    server.faults["img-1"] = fault

    result = client.conversations.pull_standalone(tmp_path)

    assert _reported(result) == [("image", "img-1", cause)]
    assert result[f"attachments/{BAD}/img-1-shot"] == "failed"
    assert result[f"attachments/{BAD}/img-2-shot.webp"] == "created"
    assert result[BAD_MD] == "created"
    assert _manifest(tmp_path)[BAD]["updated_at"] == ""


@pytest.mark.parametrize(
    "answer",
    [
        FakeResponse("<html>sign in</html>", 200, {"content-type": "text/html; charset=utf-8"}),
        FakeResponse('{"error": 1}', 200, {"content-type": "application/json"}),
        FakeResponse("", 200, {"content-type": "image/webp"}),
        FakeResponse("something", 200),
    ],
    ids=["html", "json", "empty", "no type"],
)
def test_an_answer_that_is_not_an_image_is_a_failed_image(server, client, tmp_path, answer):
    server.add_chat(BAD, "bad", files=[image("img-1")])
    server.faults["img-1"] = answer

    first = client.conversations.pull_standalone(tmp_path)

    assert _reported(first) == [("image", "img-1", "malformed")]
    assert not (tmp_path / "attachments").exists()
    assert "[Image not downloaded: shot.png]" in (tmp_path / BAD_MD).read_text()

    server.faults.clear()
    second = client.conversations.pull_standalone(tmp_path)
    assert second == {f"attachments/{BAD}/img-1-shot.webp": "created", BAD_MD: "updated"}


@pytest.mark.parametrize("failure", RUN_FAILURES)
def test_an_image_can_stop_the_run_too(server, client, tmp_path, failure):
    server.add_chat(BAD, "bad", files=[image("img-1")])
    server.faults["img-1"] = RUN_FAILURES[failure]

    with pytest.raises(AuthError):
        client.conversations.pull_standalone(tmp_path)


def test_standalone_reports_failures_from_every_org(server, client, tmp_path):
    server.orgs = ["org-0", ORG]
    server.add_chat(BAD, "bad")
    server.faults[f"/{BAD}?"] = status(500)

    assert _reported(client.conversations.pull_standalone(tmp_path)) == [
        ("conversation", BAD, "http")
    ]


def test_an_entry_without_an_id_fails_the_listing_and_prunes_nothing(server, client, tmp_path):
    server.add_chat(BAD, "bad")
    client.conversations.pull_standalone(tmp_path)
    server.conversations[BAD]["uuid"] = None

    with pytest.raises(ValueError, match="uuid"):
        client.conversations.pull_standalone(tmp_path, prune=True)

    assert (tmp_path / BAD_MD).exists()


# ------------------------------------------------------------------------------ docs


@pytest.mark.parametrize("missing", [{}, {"content": None}])
@pytest.mark.parametrize("has_local_copy", [True, False])
def test_a_doc_without_content_is_always_reported(
    server, client, tmp_path, missing, has_local_copy
):
    server.add_project(P)
    if has_local_copy:
        server.add_doc(P, "d1", "notes.md", content="old")
        client.docs.pull(P, tmp_path)
        server.docs[P].clear()
    server.add_doc(P, "d1", "notes.md", **missing)

    result = client.docs.pull(P, tmp_path, prune=True)

    assert result == {"notes.md": "content_missing"}
    assert _reported(result) == [("doc", "d1", "content_missing")]
    assert (tmp_path / "notes.md").exists() is has_local_copy


def test_a_doc_name_the_disk_refuses_fails_only_that_doc(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "x" * 300, content="a")
    server.add_doc(P, "d2", "ok.md", content="b")

    result = client.docs.pull(P, tmp_path)

    assert _reported(result) == [("doc", "d1", "local_file")]
    assert "ENAMETOOLONG" in result.not_saved[0].reason
    assert result["ok.md"] == "created"


def test_an_unreadable_local_doc_fails_only_that_doc(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="a")
    server.add_doc(P, "d2", "ok.md", content="b")
    (tmp_path / "notes.md").mkdir()

    result = client.docs.pull(P, tmp_path)

    assert result == {"notes.md": "not_saved", "ok.md": "created"}
    assert _reported(result) == [("doc", "d1", "local_file")]
    assert {path.name for path in tmp_path.iterdir()} == {"notes.md", "ok.md", MANIFEST_NAME}


def test_a_local_file_without_read_permission_is_replaced(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="new")
    server.add_chat(GOOD, "good", project=P)
    client.projects.pull(P, tmp_path)
    for path in (tmp_path / "docs" / "notes.md", tmp_path / "project.md"):
        path.write_text("unreadable")
        path.chmod(0)
    chat = tmp_path / "conversations" / GOOD_MD
    chat.chmod(0)
    server.conversations[GOOD]["updated_at"] = "t2"

    result = client.projects.pull(P, tmp_path)

    assert result.not_saved == []
    assert (tmp_path / "docs" / "notes.md").read_text() == "new"
    assert "# Project" in (tmp_path / "project.md").read_text()
    assert "hello" in chat.read_text()


def test_a_rewritten_file_keeps_its_permissions(server, client, tmp_path):
    server.add_project(P)
    client.projects.pull(P, tmp_path)
    (tmp_path / "project.md").chmod(0o600)

    client.projects.pull(P, tmp_path)

    assert (tmp_path / "project.md").stat().st_mode & 0o777 == 0o600


def test_a_link_left_where_the_temp_file_goes_is_not_followed(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="a")
    outside, out = tmp_path / "outside.txt", tmp_path / "docs"
    outside.write_text("mine")
    out.mkdir()
    (out / _TEMP_NAME).symlink_to(outside)

    assert client.docs.pull(P, out) == {"notes.md": "created"}
    assert outside.read_text() == "mine"
    assert not (out / "notes.md").is_symlink()


def test_a_disk_that_cannot_be_read_still_stops_the_run(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="a")
    client.docs.pull(P, tmp_path)

    with (
        patch.object(Path, "read_bytes", side_effect=OSError(errno.EIO, "I/O error")),
        pytest.raises(OSError, match="I/O error"),
    ):
        client.docs.pull(P, tmp_path)


def test_a_write_cut_short_keeps_the_good_copy(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="good copy")
    client.docs.pull(P, tmp_path)
    server.docs[P][0]["content"] = "new"

    def cut_short(path: Path, data: bytes) -> None:
        with path.open("wb") as file:
            file.write(data[:1])
        _disk_full()

    with patch.object(Path, "write_bytes", cut_short), pytest.raises(OSError, match="No space"):
        client.docs.pull(P, tmp_path)

    assert (tmp_path / "notes.md").read_text() == "good copy"
    assert {path.name for path in tmp_path.iterdir()} == {"notes.md", MANIFEST_NAME}


def test_a_doc_name_almost_too_long_for_the_disk_is_saved(server, client, tmp_path):
    server.add_project(P)
    name = f"{'x' * 252}.md"
    server.add_doc(P, "d1", name, content="a")

    assert client.docs.pull(P, tmp_path) == {name: "created"}


def test_a_local_doc_cut_mid_character_is_rewritten(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="ñ")
    (tmp_path / "notes.md").write_bytes("ñ".encode()[:1])

    assert client.docs.pull(P, tmp_path) == {"notes.md": "updated"}
    assert (tmp_path / "notes.md").read_text() == "ñ"


@pytest.mark.parametrize("content", [{}, {"content": 7}], ids=["missing", "malformed"])
def test_prune_keeps_the_copy_of_a_doc_pushed_again_that_failed(server, client, tmp_path, content):
    """Pushing a doc again gives it a new uuid under the same name."""
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="good copy")
    client.docs.pull(P, tmp_path)
    server.docs[P].clear()
    server.add_doc(P, "d2", "notes.md", **content)

    result = client.docs.pull(P, tmp_path, prune=True)

    assert list(result) == ["notes.md"]
    assert result["notes.md"] in {"content_missing", "not_saved"}
    assert (tmp_path / "notes.md").read_text() == "good copy"

    # Once it's really gone, it's pruned.
    server.docs[P].clear()
    assert client.docs.pull(P, tmp_path, prune=True) == {"notes.md": "deleted"}


def test_prune_keeps_both_names_of_a_doc_whose_rename_failed(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "old.md", content="one")
    server.add_doc(P, "d2", "new.md", content="two")
    client.docs.pull(P, tmp_path)
    server.docs[P].clear()
    server.add_doc(P, "d1", "new.md", content=7)

    result = client.docs.pull(P, tmp_path, prune=True)

    assert result == {"new.md": "not_saved"}
    assert (tmp_path / "old.md").read_text() == "one"
    assert (tmp_path / "new.md").read_text() == "two"


def test_prune_still_tracks_a_doc_that_was_renamed(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "old.md", content="text")
    client.docs.pull(P, tmp_path)
    server.docs[P][0]["file_name"] = "new.md"

    result = client.docs.pull(P, tmp_path, prune=True)

    assert result == {"new.md": "created", "old.md": "deleted"}
    assert _manifest(tmp_path) == {"d1": {"filename": "new.md", "updated_at": ""}}

    server.docs[P].clear()
    assert client.docs.pull(P, tmp_path, prune=True) == {"new.md": "deleted"}
    assert _manifest(tmp_path) == {}


def test_prune_keeps_a_doc_whose_old_and_new_names_are_one_file(server, client, tmp_path):
    """On a case-insensitive filesystem "Notes.md" and "notes.md" are. Here, a hard link."""
    server.add_project(P)
    server.add_doc(P, "d1", "old.md", content="text")
    client.docs.pull(P, tmp_path)
    os.link(tmp_path / "old.md", tmp_path / "new.md")
    server.docs[P][0]["file_name"] = "new.md"

    result = client.docs.pull(P, tmp_path, prune=True)

    assert result == {"new.md": "unchanged"}
    assert (tmp_path / "old.md").exists()
    assert _manifest(tmp_path)["d1"]["filename"] == "new.md"


@pytest.mark.parametrize("renamed", [False, True])
def test_prune_keeps_a_file_that_a_failed_conversation_would_have(
    server, client, tmp_path, renamed
):
    """File names only carry the first 8 characters of the uuid."""
    server.add_chat("aaaaaaaa-1", "same", "good copy")
    if renamed:
        server.add_chat("aaaaaaaa-2", "other", "second")
    client.conversations.pull_standalone(tmp_path)
    server.conversations.clear()
    server.add_chat("aaaaaaaa-2", "same", updated_at="t2")
    server.faults["/aaaaaaaa-2?"] = status(500)

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert "deleted" not in result.values()
    assert "good copy" in (tmp_path / "same-aaaaaaaa.md").read_text()
    assert (tmp_path / "other-aaaaaaaa.md").exists() is renamed


# ------------------------------------------------- a manifest that points somewhere else


@pytest.fixture()
def outside(tmp_path):
    """Something next to the mirror (`tmp_path / "mirror"`), which no pull may touch."""
    kept = tmp_path / "outside"
    kept.mkdir()
    (kept / "keep.md").write_text("not ours")
    return kept


def _edit_manifest(directory: Path, change) -> None:
    entries = _manifest(directory)
    change(entries)
    (directory / MANIFEST_NAME).write_text(json.dumps(entries))


@pytest.mark.parametrize("absolute", [False, True])
def test_prune_never_deletes_a_project_folder_outside_the_mirror(
    server, client, tmp_path, outside, absolute
):
    out = tmp_path / "mirror"
    server.add_project(P)
    client.projects.pull_all(out)
    name = str(outside) if absolute else "../outside"
    _edit_manifest(out, lambda entries: entries.update(gone={"filename": name}))

    result = client.projects.pull_all(out, prune=True)

    assert (outside / "keep.md").read_text() == "not ours"
    assert result.deleted == []
    assert list(_manifest(out)) == [P]


@pytest.mark.parametrize("name", ["", "."])
def test_prune_never_deletes_the_whole_mirror(server, client, tmp_path, name):
    server.add_project(P)
    client.projects.pull_all(tmp_path)
    _edit_manifest(tmp_path, lambda entries: entries.update(gone={"filename": name}))

    client.projects.pull_all(tmp_path, prune=True)

    assert (tmp_path / "project" / "project.md").exists()


@pytest.mark.parametrize("pull", ["docs", "chats", "memory"])
def test_prune_never_deletes_a_file_outside_the_mirror(server, client, tmp_path, outside, pull):
    out = tmp_path / "mirror"
    server.add_project(P)
    run, directory = {
        "docs": (lambda: client.docs.pull(P, out, prune=True), out),
        "chats": (lambda: client.conversations.pull_standalone(out, prune=True), out),
        "memory": (lambda: client.memory.pull(out, prune=True), out / ORG),
    }[pull]
    run()
    unsafe = {"filename": str(outside / "keep.md")}
    _edit_manifest(directory, lambda entries: entries.update(gone=unsafe))

    run()

    assert (outside / "keep.md").exists()
    assert _manifest(directory) == {}


@pytest.mark.parametrize("key", ["../../outside", "ABSOLUTE", "", "."])
def test_prune_never_deletes_images_by_an_unsafe_id(server, client, tmp_path, outside, key):
    out = tmp_path / "mirror"
    server.add_chat(GOOD, "good", files=[image("img-1")])
    client.conversations.pull_standalone(out)
    (out / "gone.md").write_text("gone")
    key = str(outside) if key == "ABSOLUTE" else key
    _edit_manifest(out, lambda entries: entries.update({key: {"filename": "gone.md"}}))

    result = client.conversations.pull_standalone(out, prune=True)

    assert (outside / "keep.md").exists()
    assert list((out / "attachments" / GOOD).iterdir())
    assert result == {GOOD_MD: "unchanged", "gone.md": "deleted"}
    assert list(_manifest(out)) == [GOOD]


@pytest.mark.parametrize("pull", ["projects", "docs", "chats", "memory"])
def test_prune_never_follows_a_link_out_of_the_mirror(server, client, tmp_path, outside, pull):
    out = tmp_path / "mirror"
    server.add_project(P)
    run, directory = {
        "projects": (lambda: client.projects.pull_all(out, prune=True), out),
        "docs": (lambda: client.docs.pull(P, out, prune=True), out),
        "chats": (lambda: client.conversations.pull_standalone(out, prune=True), out),
        "memory": (lambda: client.memory.pull(out, prune=True), out / ORG),
    }[pull]
    run()
    (outside / "folder").mkdir()
    (directory / "link").symlink_to(outside)
    name = "link/folder" if pull == "projects" else "link/keep.md"
    _edit_manifest(directory, lambda entries: entries.update(gone={"filename": name}))

    run()

    assert _saved_names(outside) == {"keep.md"}
    assert (outside / "folder").is_dir()
    assert "gone" not in _manifest(directory)


def test_prune_never_follows_a_linked_images_folder(server, client, tmp_path, outside):
    out = tmp_path / "mirror"
    client.conversations.pull_standalone(out)
    (outside / "folder").mkdir()
    (out / "attachments").symlink_to(outside)
    _edit_manifest(out, lambda entries: entries.update(folder={"filename": "gone.md"}))

    client.conversations.pull_standalone(out, prune=True)

    assert (outside / "folder").is_dir()


def test_a_mirror_reached_through_a_link_is_still_pruned(server, client, tmp_path):
    (tmp_path / "real").mkdir()
    out = tmp_path / "mirror"
    out.symlink_to(tmp_path / "real")
    server.memory[ORG] = {"/topics/a.md": ("v1", "a")}
    server.add_chat(GOOD, "good", files=[image("img-1")])
    client.memory.pull(out)
    client.conversations.pull_standalone(out / "chats")
    server.memory[ORG].clear()
    server.conversations.clear()

    client.memory.pull(out, prune=True)
    client.conversations.pull_standalone(out / "chats", prune=True)

    assert not list((tmp_path / "real").rglob("*.md"))
    assert not list((tmp_path / "real").rglob("*.webp"))


def test_a_live_project_with_an_unsafe_name_is_pulled_again(server, client, tmp_path, outside):
    out = tmp_path / "mirror"
    server.add_project(P)
    client.projects.pull_all(out)
    _edit_manifest(out, lambda entries: entries[P].update(filename="../outside"))

    client.projects.pull_all(out, prune=True)

    assert _manifest(out)[P]["filename"] == "project"
    assert _saved_names(outside) == {"keep.md"}


# -------------------------------------------------------------------------- pull_all


@pytest.mark.parametrize("failing", ["p1", "p2"])
def test_projects_with_the_same_name_do_not_hide_each_other(server, client, tmp_path, failing):
    server.add_project("p1", "Twin")
    server.add_project("p2", "Twin")
    server.faults[f"/projects/{failing}/docs"] = status(500)

    result = client.projects.pull_all(tmp_path)

    assert [(p.uuid, p.name, p.org_id, p.ok) for p in result.projects] == [
        ("p1", "Twin", ORG, failing != "p1"),
        ("p2", "Twin", ORG, failing != "p2"),
    ]
    assert _reported(result) == [("project", failing, "http")]


@pytest.mark.parametrize(
    ("fault", "cause"),
    [(status(403), "forbidden"), (MALFORMED, "malformed"), (Timeout("slow", 28), "network")],
)
def test_a_failed_project_does_not_stop_the_others(server, client, tmp_path, fault, cause):
    server.add_project("p1", "First")
    server.add_project("p2", "Second")
    server.faults["/projects/p1/docs"] = fault

    result = client.projects.pull_all(tmp_path)

    assert not result["First"]
    assert result["First"].error is not None
    assert result["Second"]
    assert _reported(result) == [("project", "p1", cause)]


def test_docs_already_reported_survive_a_failed_conversation_listing(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "ok.md", content="a")
    server.add_doc(P, "d2", "gone.md")
    server.faults["conversations_v2"] = status(500)

    [project] = client.projects.pull_all(tmp_path).projects

    assert project.docs == {"ok.md": "created", "gone.md": "content_missing"}
    assert _reported(project) == [("project", P, "http"), ("doc", "d2", "content_missing")]


@pytest.mark.parametrize("name", [None, "", "notes [/x]", f"half {HALF_EMOJI}"])
def test_an_odd_project_name_does_not_stop_the_account(server, client, tmp_path, name):
    server.add_project("p1", name)
    server.add_project("p2", "Second")

    result = client.projects.pull_all(tmp_path)

    assert (tmp_path / "second" / "project.md").exists()
    assert list(result) == ["p1" if name is None else name, "Second"]


def _full_project(server, uuid: str = P, name: str = "Project") -> None:
    server.add_project(uuid, name)
    server.add_doc(uuid, f"{uuid}-doc", "notes.md", content="a doc")
    server.add_chat(f"{uuid}-chat", "talk", project=uuid)
    server.add_file(uuid, f"{uuid}-file", "report.pdf")


def _saved_names(directory: Path) -> set[str]:
    return {path.name for path in directory.rglob("*") if path.is_file()} - {MANIFEST_NAME}


# What breaks a project's own part -> the cause it is reported with.
PROJECT_FILE_FAILURES = {
    "memory 500": (lambda s: s.faults.update({"/memory?": status(500)}), "http"),
    "memory 403": (lambda s: s.faults.update({"/memory?": status(403)}), "forbidden"),
    "memory of an odd shape": (
        lambda s: s.faults.update({"/memory?": FakeResponse.of(None)}),
        "malformed",
    ),
    "controls of an odd shape": (
        lambda s: s.faults.update({"/memory?": FakeResponse.of({"memory": "", "controls": 7})}),
        "malformed",
    ),
}


@pytest.mark.parametrize("failure", PROJECT_FILE_FAILURES)
def test_a_failed_project_file_does_not_cost_the_rest_of_the_project(
    server, client, tmp_path, failure
):
    break_it, cause = PROJECT_FILE_FAILURES[failure]
    _full_project(server)
    break_it(server)

    result = client.projects.pull_all(tmp_path)

    project = result["Project"]
    assert _reported(result) == [("project", P, cause)]
    assert result.not_saved[0].name == "project.md"
    assert project.project == {"project.md": "not_saved"}
    assert _saved_names(tmp_path / "project") == {
        "notes.md",
        "talk-p1-chat.md",
        "p1-file-report.pdf",
        "index.md",
    }
    # The backup only reads these two: without them it would exit 0.
    assert not project.ok
    assert project.error is not None


def test_a_failed_memory_keeps_the_project_file_and_is_retried(server, client, tmp_path):
    _full_project(server)
    client.projects.pull_all(tmp_path)
    before = (tmp_path / "project" / "project.md").read_bytes()
    server.projects[P]["description"] = "new words"
    server.faults["/memory?"] = status(500)

    client.projects.pull_all(tmp_path, prune=True)
    assert (tmp_path / "project" / "project.md").read_bytes() == before

    server.faults.clear()
    result = client.projects.pull_all(tmp_path)
    assert result["Project"].ok
    assert result["Project"].project == {"project.md": "updated"}
    assert "new words" in (tmp_path / "project" / "project.md").read_text()


MEMORY = {"memory": "remembered", "controls": ["a rule"]}
DETAILS = {"description": "what it is", "prompt_template": "how to answer"}
PROJECT_FILE_KEYS = [*DETAILS, *MEMORY]


def _set_project_file_keys(server, answer: dict) -> None:
    """Make claude.ai send exactly these of the keys that project.md is written from."""
    project = {key: value for key, value in server.projects[P].items() if key not in DETAILS}
    server.projects[P] = project | {key: answer[key] for key in DETAILS if key in answer}
    memory = {key: answer[key] for key in MEMORY if key in answer}
    server.faults["/memory?"] = FakeResponse.of(memory)


def _without(key: str) -> dict:
    return {name: value for name, value in (DETAILS | MEMORY).items() if name != key}


@pytest.mark.parametrize("key", PROJECT_FILE_KEYS)
def test_a_missing_key_keeps_the_project_file(server, client, tmp_path, caplog, key):
    """Written without it, the file would lose that section."""
    _full_project(server)
    _set_project_file_keys(server, DETAILS | MEMORY)
    client.projects.pull_all(tmp_path)
    project_file = tmp_path / "project" / "project.md"
    before = project_file.read_bytes()
    assert b"remembered" in before
    _set_project_file_keys(server, _without(key))
    server.add_doc(P, "new-doc", "new.md", content="new")
    server.add_chat("new-chat", "new", project=P)
    server.add_file(P, "new-file", "new.pdf")

    result = client.projects.pull_all(tmp_path, prune=True)

    assert project_file.read_bytes() == before
    assert _reported(result) == [("project", P, "malformed")]
    assert result.not_saved[0].name == "project.md"
    assert result.not_saved[0].reason == "malformed (ValueError)"
    assert not result["Project"].ok
    assert {"new.md", "new-new-chat.md", "new-file-new.pdf"} <= _saved_names(tmp_path)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(f'without "{key}"' in line for line in warnings)


@pytest.mark.parametrize(
    "empty",
    [
        {"description": "", "prompt_template": "", "memory": "", "controls": []},
        dict.fromkeys(PROJECT_FILE_KEYS),
    ],
    ids=["empty", "null"],
)
def test_a_project_file_key_without_a_value_is_saved_as_empty(server, client, tmp_path, empty):
    """Emptied on the web, so its section goes away here too."""
    _full_project(server)
    _set_project_file_keys(server, DETAILS | MEMORY)
    client.projects.pull_all(tmp_path)
    _set_project_file_keys(server, empty)

    result = client.projects.pull_all(tmp_path)

    assert result.not_saved == []
    assert (tmp_path / "project" / "project.md").read_text() == "# Project\n"
    assert client.projects.export_data(P).not_saved == []


def test_a_project_with_two_failures_names_both(server, client, tmp_path):
    _full_project(server)
    server.faults["/memory?"] = status(500)
    server.faults["conversations_v2"] = status(403)

    result = client.projects.pull_all(tmp_path)

    assert _reported(result) == [("project", P, "http"), ("project", P, "forbidden")]
    assert [n.name for n in result.not_saved] == ["project.md", "Project"]
    assert result["Project"].docs == {"notes.md": "created"}


@pytest.mark.parametrize("failure", RUN_FAILURES)
def test_a_project_file_can_still_stop_the_run(server, client, tmp_path, failure):
    _full_project(server)
    server.faults["/memory?"] = RUN_FAILURES[failure]

    with pytest.raises(AuthError):
        client.projects.pull_all(tmp_path)


def test_projects_pull_returns_what_it_saved_when_the_project_file_fails(server, client, tmp_path):
    _full_project(server)
    server.faults["/memory?"] = status(500)

    result = client.projects.pull(P, tmp_path)

    assert _reported(result) == [("project", P, "http")]
    assert result.docs == {"notes.md": "created"}


def test_projects_pull_raises_when_the_whole_project_fails(server, client, tmp_path):
    _full_project(server)
    server.faults[f"/projects/{P}/docs"] = status(500)

    with pytest.raises(RequestException):
        client.projects.pull(P, tmp_path)


def test_pull_all_says_which_projects_it_deleted(server, client, tmp_path):
    server.add_project("p1", "First")
    server.add_project("p2", "Second")
    assert client.projects.pull_all(tmp_path, prune=True).deleted == []
    del server.projects["p1"]

    assert client.projects.pull_all(tmp_path, prune=True).deleted == ["first"]


def test_projects_pull_reports_docs_and_conversations(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "gone.md")
    server.add_chat(BAD, "bad", project=P)
    server.faults[f"/{BAD}?"] = status(500)

    assert _reported(client.projects.pull(P, tmp_path)) == [
        ("doc", "d1", "content_missing"),
        ("conversation", BAD, "http"),
    ]


def test_a_result_built_by_hand_keeps_working():
    assert ProjectPullResult(ok=True)
    failed = ProjectPullResult(ok=False, error=RequestException("boom"), uuid=P, name="Mine")
    assert not failed
    assert _reported(failed) == [("project", P, "network")]


# --------------------------------------------------------------------------- privacy


def test_reasons_never_carry_the_token_or_conversation_text(
    server, client, tmp_path, caplog, capsys
):
    caplog.set_level(logging.DEBUG)
    leaky = f"{SECRET} sessionKey={TOKEN}"
    server.add_project(P)
    server.add_chat("chat-a", "a", project=P)
    server.conversations["chat-a"]["chat_messages"][0]["content"] = leaky
    server.add_chat("chat-b", "b", project=P)
    server.faults["/chat-b?"] = RequestException(leaky)
    server.add_chat("chat-c", "c", project=P)
    server.faults["/chat-c?"] = FakeResponse(f'{{"{leaky}', 200)
    server.add_project("p2", "Second")
    server.faults["project_uuid=p2"] = RequestException(leaky)
    server.add_project("p3", "Third")
    server.faults["/projects/p3/docs"] = RequestException(leaky)
    server.add_chat("chat-d", "d", project=P, files=[image("img-1")])
    server.faults["/files/img-1"] = RequestException(leaky)

    result = client.projects.pull_all(tmp_path)

    assert len(result.not_saved) == 6
    captured = capsys.readouterr()
    seen = [n.reason for n in result.not_saved]
    seen += [repr(result.not_saved), repr(result), repr(result.projects), caplog.text]
    seen += [captured.out, captured.err]
    for text in seen:
        assert SECRET not in text
        assert TOKEN not in text


UNREADABLE = {
    "projects": ("/projects", lambda c, out: c.projects.pull_all(out)),
    "docs": (f"/projects/{P}/docs", lambda c, out: c.projects.pull_all(out)),
    "project chats": ("/conversations_v2", lambda c, out: c.projects.pull_all(out)),
    "details": (f"/projects/{P}", lambda c, out: c.projects.pull_all(out)),
    "project memory": ("/memory?", lambda c, out: c.projects.pull_all(out)),
    "standalone chats": (
        "/chat_conversations?",
        lambda c, out: c.conversations.pull_standalone(out),
    ),
    "memory files": ("/melange/list", lambda c, out: c.memory.pull(out)),
}


def _refused_answers():
    for answer in UNREADABLE:
        yield pytest.param(answer, {SECRET: SECRET}, id=f"{answer}-object")
        if answer != "details":  # as a text, the whole project fails before any check
            yield pytest.param(answer, SECRET, id=f"{answer}-text")


@pytest.mark.parametrize(("answer", "body"), list(_refused_answers()))
def test_a_refused_answer_is_never_quoted(server, client, tmp_path, caplog, answer, body):
    """The backup shows the error in a desktop notification, and the log is kept."""
    caplog.set_level(logging.DEBUG)
    fragment, pull = UNREADABLE[answer]
    server.add_project(P)
    server.faults[fragment] = FakeResponse.of(body)

    try:
        result = pull(client, tmp_path)
    except ValueError as exc:
        said = str(exc)
    else:
        assert result.not_saved
        said = repr(result)

    assert "claude.ai sent" in caplog.text
    assert SECRET not in said + caplog.text


def test_a_swallowed_error_says_where_it_happened(server, client, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    server.add_chat("chat-a", "a")
    server.conversations["chat-a"]["chat_messages"][0]["content"] = 7
    server.add_chat("chat-b", "b", files=[image("img-1")])
    server.faults["/files/img-1"] = Timeout("slow", 28)

    client.conversations.pull_standalone(tmp_path)

    debug = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)
    assert "in format_content" in debug
    assert "in _download_attachment" in debug


# ------------------------------------------------------------------------------- cli

COMMANDS = [
    ["project", "pull", f"{P}"],
    ["docs", "pull", f"{P}"],
    ["conversations", "pull", f"{P}"],
    ["account", "pull"],
    ["account", "pull-conversations"],
    ["account", "pull-memory"],
]


def _run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["claude-client", "--token", TOKEN, *argv])
    monkeypatch.setattr(cli, "init_logging", lambda: None)
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    return 0


def _one_of_each(server) -> None:
    server.add_project(P)
    server.add_doc(P, "good-doc", "good.md", content="a")
    server.add_doc(P, "bad-doc", "bad.md", content="a")
    server.add_chat("bad-pchat", "bad", project=P)
    server.add_chat("bad-schat", "bad")
    server.memory[ORG] = {"/bad.md": ("v1", "a")}


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_cli_exits_zero_when_everything_was_saved(server, tmp_path, monkeypatch, command):
    _one_of_each(server)

    assert _run_cli(monkeypatch, *command, str(tmp_path)) == 0


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_cli_exits_one_and_names_what_was_not_saved(server, tmp_path, monkeypatch, capsys, command):
    _one_of_each(server)
    server.docs[P][1]["content"] = None
    server.faults |= {
        "/bad-pchat?": status(500),
        "/bad-schat?": status(500),
        "/bad.md": status(500),
    }

    assert _run_cli(monkeypatch, *command, str(tmp_path)) == 1

    err = capsys.readouterr().err
    assert "bad" in err
    assert "http" in err or "content missing" in err


def test_cli_names_the_project_file_that_failed(server, tmp_path, monkeypatch, capsys):
    _full_project(server)
    server.faults["/memory?"] = status(500)

    assert _run_cli(monkeypatch, "project", "pull", P, str(tmp_path)) == 1

    captured = capsys.readouterr()
    assert "[docs/created] notes.md" in captured.out
    assert f"project project.md [{P}]: http (500)" in captured.err


def test_cli_lists_both_projects_that_share_a_name(server, tmp_path, monkeypatch, capsys):
    server.add_project("p1", "Twin")
    server.add_project("p2", "Twin")
    server.faults["/projects/p1/docs"] = status(500)

    assert _run_cli(monkeypatch, "account", "pull", str(tmp_path)) == 1

    captured = capsys.readouterr()
    assert "[ok] Twin" in captured.out
    assert "[FAILED] Twin" in captured.out
    assert "Pulled 1/2 project(s)" in captured.out
    assert "p1" in captured.err


def test_cli_names_a_folder_it_couldnt_remove_without_counting_it_as_a_project(
    server, tmp_path, monkeypatch, capsys
):
    server.add_project("p1", "Gone")
    server.add_project("p2", "Stays")
    assert _run_cli(monkeypatch, "account", "pull", str(tmp_path)) == 0
    del server.projects["p1"]
    (tmp_path / "gone").rename(tmp_path / "moved")
    (tmp_path / "gone").symlink_to(tmp_path / "moved")  # a link isn't removed
    capsys.readouterr()

    assert _run_cli(monkeypatch, "account", "pull", str(tmp_path), "--prune") == 1

    captured = capsys.readouterr()
    assert "[ok] gone" not in captured.out
    assert "Pulled 1/1 project(s)" in captured.out
    assert "project gone [p1]: local file (OSError, folder not removed)" in captured.err


def test_cli_prints_a_name_that_is_not_valid_text(server, tmp_path, monkeypatch, capsys):
    server.add_project(P)
    server.add_doc(P, "d1", f"half {HALF_EMOJI}", content="a")

    assert _run_cli(monkeypatch, "docs", "pull", P, str(tmp_path)) == 1

    captured = capsys.readouterr()
    assert "Pulled 0 file(s)" in captured.out
    assert r"half \ud83d" in captured.err


def test_cli_export_and_get_write_half_an_emoji_as_its_escape(
    server, tmp_path, monkeypatch, capsys
):
    server.add_project(P)
    server.add_chat(GOOD, "good", f"half {HALF_EMOJI}", project=P)

    assert _run_cli(monkeypatch, "project", "export", P, str(tmp_path / "out.md")) == 0
    assert _run_cli(monkeypatch, "conversations", "get", P, GOOD) == 0

    assert r"half \ud83d" in (tmp_path / "out.md").read_text("utf-8")
    assert r"half \ud83d" in capsys.readouterr().out


# --------------------------------------------------------------------- export, migrate


def test_export_has_the_controls_the_docs_and_the_chats(server, client):
    server.add_project(P)
    server.add_doc(P, "d1", "notes.md", content="words of a doc")
    server.add_chat(GOOD, "good", "words of a chat", project=P)
    server.faults["/memory?"] = FakeResponse.of({"memory": "", "controls": ["answer briefly"]})

    text = client.projects.export(P)

    assert "## Controls" in text
    assert "- answer briefly" in text
    assert "## Knowledge Files" in text
    assert "### notes.md" in text
    assert "words of a doc" in text
    assert "## Conversations" in text
    assert "words of a chat" in text


def _two_chats_one_broken(server, fault) -> None:
    server.add_project(P)
    server.add_chat(BAD, "bad", "lost words", project=P)
    server.add_chat(GOOD, "good", "kept words", project=P)
    server.faults[f"/{BAD}?"] = fault


CHAT_FAULTS = {
    "500": (status(500), "http"),
    "403": (status(403), "forbidden"),
    "timeout": (Timeout("slow", 28), "network"),
    "malformed": (MALFORMED, "malformed"),
}


@pytest.mark.parametrize("failure", CHAT_FAULTS)
def test_export_names_the_chat_it_could_not_fetch(server, client, failure):
    fault, cause = CHAT_FAULTS[failure]
    _two_chats_one_broken(server, fault)

    data = client.projects.export_data(P)

    assert _reported(data) == [("conversation", BAD, cause)]
    assert [chat["uuid"] for chat in data.conversations] == [GOOD]
    assert "kept words" in client.projects.export(P)


@pytest.mark.parametrize(
    ("name", "title"),
    [({"name": None}, f"# {P}"), ({}, f"# {P}"), ({"name": ""}, "# ")],
    ids=["null", "missing", "empty"],
)
def test_export_and_pull_give_a_project_without_a_name_the_same_title(
    server, client, tmp_path, name, title
):
    server.add_project(P)
    del server.projects[P]["name"]
    server.projects[P].update(name)

    exported = client.projects.export(P)
    client.projects.pull(P, tmp_path)

    assert exported.splitlines()[0] == title
    assert (tmp_path / "project.md").read_text(encoding="utf-8").splitlines()[0] == title


def test_cli_export_writes_what_it_has_and_exits_one(server, tmp_path, monkeypatch, capsys):
    _two_chats_one_broken(server, status(500))

    assert _run_cli(monkeypatch, "project", "export", P, str(tmp_path / "out.md")) == 1

    assert "kept words" in (tmp_path / "out.md").read_text()
    captured = capsys.readouterr()
    assert "Exported to" in captured.out
    assert f"conversation {BAD_MD} [{BAD}]: http (500)" in captured.err


@pytest.mark.parametrize("lost", [{}, {"content": None}], ids=["missing", "null"])
def test_export_leaves_out_and_names_a_doc_that_came_without_content(server, client, lost):
    server.add_project(P)
    server.add_doc(P, "lost-doc", "lost.md", **lost)
    server.add_doc(P, "empty-doc", "empty.md", content="")
    server.add_doc(P, "good-doc", "good.md", content="kept words")

    data = client.projects.export_data(P)

    assert [str(item) for item in data.not_saved] == ["doc lost.md [lost-doc]: content missing"]
    assert [doc["file_name"] for doc in data.docs] == ["empty.md", "good.md"]


def test_cli_export_exits_one_if_a_doc_came_without_content(server, tmp_path, monkeypatch, capsys):
    server.add_project(P)
    server.add_doc(P, "lost-doc", "lost.md", content=None)
    server.add_doc(P, "good-doc", "good.md", content="kept words")

    assert _run_cli(monkeypatch, "project", "export", P, str(tmp_path / "out.md")) == 1

    exported = (tmp_path / "out.md").read_text()
    assert "kept words" in exported
    assert "lost.md" not in exported
    assert "doc lost.md [lost-doc]: content missing" in capsys.readouterr().err


@pytest.mark.parametrize("key", PROJECT_FILE_KEYS)
def test_export_without_a_key_fails_and_keeps_the_previous_file(
    server, client, tmp_path, monkeypatch, key
):
    _full_project(server)
    _set_project_file_keys(server, DETAILS | MEMORY)
    out = tmp_path / "out.md"
    assert _run_cli(monkeypatch, "project", "export", P, str(out)) == 0
    before = out.read_bytes()
    _set_project_file_keys(server, _without(key))
    server.requested.clear()

    with pytest.raises(SystemExit, match=f'Error: .*without "{key}"'):
        cli.main()  # the same command line again

    assert out.read_bytes() == before
    assert server.chat_requests() == []


@pytest.mark.parametrize("failure", CHAT_FAULTS)
def test_migrate_names_the_chat_it_could_not_fetch(server, client, failure):
    fault, cause = CHAT_FAULTS[failure]
    _two_chats_one_broken(server, fault)
    server.add_project("p2")

    result = migrate_project(client, P, client, "p2")

    assert _reported(result) == [("conversation", BAD, cause)]
    assert result == {"docs": 0, "conversations": 1, "memory": 0}
    assert [doc["file_name"] for doc in server.docs["p2"]] == ["Conversation - good"]


def test_migrate_stops_when_the_destination_refuses_an_upload(server, client, monkeypatch):
    server.add_project(P)
    server.add_project("p2")
    server.add_chat(GOOD, "good", project=P)

    def refuse(*_args) -> None:
        raise UploadError("refused")

    monkeypatch.setattr(DocsResource, "push_content", refuse)

    with pytest.raises(UploadError):
        migrate_project(client, P, client, "p2")


@pytest.mark.parametrize("failure", RUN_FAILURES)
def test_an_expired_token_stops_export_and_migrate(server, client, failure):
    _two_chats_one_broken(server, RUN_FAILURES[failure])
    server.add_project("p2")

    with pytest.raises(AuthError):
        client.projects.export_data(P)
    with pytest.raises(AuthError):
        migrate_project(client, P, client, "p2")


@pytest.mark.parametrize("something_failed", [False, True])
def test_cli_migrate_exits_one_only_if_a_chat_is_missing(
    server, monkeypatch, capsys, something_failed
):
    source, dest = (f"00000000-0000-4000-8000-00000000000{number}" for number in (1, 2))
    server.add_project(source)
    server.add_project(dest, "Destination")
    server.add_chat(BAD, "bad", project=source)
    if something_failed:
        server.faults[f"/{BAD}?"] = status(500)

    tokens = ("--source-token", TOKEN, "--dest-token", TOKEN)
    code = _run_cli(monkeypatch, "project", "migrate", source, dest, *tokens)

    assert code == int(something_failed)
    captured = capsys.readouterr()
    assert f"{int(not something_failed)} conversation(s)" in captured.out
    assert (BAD in captured.err) == something_failed


@pytest.fixture()
def two_projects(server):
    """A project to migrate to "p2", which already has a good copy of its doc."""
    server.add_project(P)
    server.add_doc(P, "source-doc", "notes.md", content="new notes")
    server.add_doc(P, "source-other", "other.md", content="other")
    server.add_project("p2", "Destination")
    server.add_doc("p2", "dest-doc", "notes.md", content="good notes")


def _docs_in(server, project: str) -> dict[str, object]:
    return {doc["file_name"]: doc.get("content") for doc in server.docs[project]}


@pytest.mark.parametrize("include_conversations", [True, False])
@pytest.mark.parametrize("lost", [{}, {"content": None}], ids=["missing", "null"])
def test_migrate_never_replaces_a_doc_with_one_that_came_without_content(
    server, client, two_projects, lost, include_conversations
):
    server.docs[P][0] = {"uuid": "source-doc", "file_name": "notes.md", **lost}

    result = migrate_project(client, P, client, "p2", include_conversations=include_conversations)

    assert _docs_in(server, "p2") == {"notes.md": "good notes", "other.md": "other"}
    assert "dest-doc" in [doc["uuid"] for doc in server.docs["p2"]]
    assert _reported(result) == [("doc", "source-doc", "content_missing")]
    assert result.not_saved[0].name == "notes.md"
    assert result["docs"] == 1


def test_migrate_names_a_doc_that_came_with_nothing(server, client, two_projects):
    server.faults["/docs/source-doc"] = FakeResponse.of({})

    result = migrate_project(client, P, client, "p2")

    assert [str(item) for item in result.not_saved] == [
        "doc notes.md [source-doc]: content missing"
    ]
    assert _docs_in(server, "p2") == {"notes.md": "good notes", "other.md": "other"}


def test_migrate_copies_an_empty_doc(server, client, two_projects):
    server.docs[P][0]["content"] = ""

    result = migrate_project(client, P, client, "p2")

    assert result.not_saved == []
    assert _docs_in(server, "p2") == {"notes.md": "", "other.md": "other"}


@pytest.mark.parametrize(
    ("memory", "reported"),
    [
        ({"controls": []}, [("memory", P, "content_missing")]),
        ({"memory": "", "controls": []}, []),
        ({"memory": None, "controls": []}, []),
    ],
    ids=["missing", "empty", "null"],
)
def test_migrate_reports_a_missing_memory_but_not_an_empty_one(
    server, client, two_projects, memory, reported
):
    server.faults["/memory?"] = FakeResponse.of(memory)

    result = migrate_project(client, P, client, "p2")

    assert _reported(result) == reported
    assert result["memory"] == 0
    assert set(_docs_in(server, "p2")) == {"notes.md", "other.md"}


def test_cli_migrate_exits_one_if_a_doc_came_without_content(server, monkeypatch, capsys):
    source, dest = (f"00000000-0000-4000-8000-00000000000{number}" for number in (1, 2))
    server.add_project(source)
    server.add_project(dest, "Destination")
    server.add_doc(source, "source-doc", "notes.md")

    tokens = ("--source-token", TOKEN, "--dest-token", TOKEN)
    code = _run_cli(monkeypatch, "project", "migrate", source, dest, *tokens, "--no-conversations")

    assert code == 1
    assert "doc notes.md [source-doc]: content missing" in capsys.readouterr().err


# --------------------------------------------------------------------------------- token


def test_a_refreshed_token_is_sent_by_every_request_of_an_account_pull(server, client, tmp_path):
    # a project makes the pull build a per-org transport, which reads the stored token
    server.add_project(P)
    client.update_token("sk-ant-sid01-new-token")

    client.projects.pull_all(tmp_path)

    assert set(server.cookies) == {"sessionKey=sk-ant-sid01-new-token"}

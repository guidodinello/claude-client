"""What a pull does with content it can't show, and how mirrors on disk get repaired."""

import json
import sys
from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import Timeout

from claude_client import AuthError, ClaudeClient, cli, migrate_project
from claude_client._manifest import MANIFEST_NAME
from claude_client._org_record import RECORD_NAME
from claude_client.render import render_conversation

from .fake_claude import (
    CLOUDFLARE,
    DEAD_TOKEN,
    IMAGE_BYTES,
    ORG,
    ROOT_MESSAGE,
    FakeClaude,
    FakeResponse,
    image,
    message,
    status,
)

TOKEN = "sk-ant-sid01-marker-token"
CHAT, CHAT_MD = "chat-1", "chat-chat-1.md"
P = "p1"


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient(TOKEN)


def _with_paste(text: str = "pasted words") -> list[dict]:
    return [{**message("typed"), "attachments": [{"file_name": "", "extracted_content": text}]}]


def _with_blocks(*blocks: dict) -> list[dict]:
    return [{**message(""), "content": list(blocks)}]


def _tool_image(file_uuid: object = "img-1", **fields) -> dict:
    preview = f"/api/{ORG}/files/{file_uuid}/preview"
    return {"type": "image", "file_uuid": file_uuid, "preview_url": preview, **fields}


def _result(*items: dict) -> dict:
    return {"type": "tool_result", "content": list(items)}


def _manifest(directory: Path) -> dict:
    return json.loads((directory / MANIFEST_NAME).read_text())


def _age_manifest(directory: Path) -> None:
    """Turn the manifest into the one a client from before `render_version` wrote."""
    entries = _manifest(directory)
    for entry in entries.values():
        entry.pop("render_version", None)
    (directory / MANIFEST_NAME).write_text(json.dumps(entries))


def _unrendered(result) -> list[tuple[str, str, str, int]]:
    return [(u.id, str(u.part), u.type, u.count) for u in result.unrendered]


def _previews(server) -> list[str]:
    return [url for url in server.requested if "/files/" in url]


# ------------------------------------------------------------- mirrors already on disk


def _old_mirror(server, client, out: Path, **chats: list[dict]) -> None:
    """A mirror of `chats` as an older client left it: none of the new content in it."""
    for uuid, messages in chats.items():
        server.add_chat(uuid, "chat", messages=messages)
    client.conversations.pull_standalone(out)
    _age_manifest(out)
    for uuid in chats:
        (out / f"chat-{uuid}.md").write_text("old render")
    server.requested.clear()


def test_a_chat_on_disk_gets_its_missing_content_once(server, client, tmp_path):
    _old_mirror(server, client, tmp_path, c1=_with_paste())

    first = client.conversations.pull_standalone(tmp_path)
    assert server.chat_requests() == ["c1"]
    second = client.conversations.pull_standalone(tmp_path)

    assert first == {"chat-c1.md": "updated"}
    assert second == {"chat-c1.md": "unchanged"}
    assert server.chat_requests() == ["c1"]
    assert "pasted words" in (tmp_path / "chat-c1.md").read_text()
    assert {p.name for p in tmp_path.iterdir()} == {"chat-c1.md", MANIFEST_NAME, RECORD_NAME}


def test_a_failed_repair_keeps_the_copy_and_is_retried(server, client, tmp_path):
    _old_mirror(server, client, tmp_path, c1=_with_paste(), c2=_with_paste())
    server.faults["/c1?"] = status(500)

    client.conversations.pull_standalone(tmp_path)
    assert (tmp_path / "chat-c1.md").read_text() == "old render"

    server.faults.clear()
    server.requested.clear()
    client.conversations.pull_standalone(tmp_path)
    client.conversations.pull_standalone(tmp_path)

    assert server.chat_requests() == ["c1"]
    assert "pasted words" in (tmp_path / "chat-c1.md").read_text()


def test_a_chat_with_nothing_new_is_not_rewritten_by_the_repair(server, client, tmp_path):
    server.add_chat(CHAT, files=[image("img-1")])
    client.conversations.pull_standalone(tmp_path)
    before = (tmp_path / CHAT_MD).stat().st_mtime_ns
    _age_manifest(tmp_path)

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "unchanged"}
    assert (tmp_path / CHAT_MD).stat().st_mtime_ns == before
    assert len(_previews(server)) == 1


def test_only_chats_carry_the_render_version(server, client, tmp_path):
    server.add_project(P)
    server.add_doc(P, "d1", "a.md", content="a")
    server.add_chat(CHAT, project=P)

    client.projects.pull_all(tmp_path)

    keys = {"filename", "updated_at"}
    assert set(_manifest(tmp_path)[P]) == keys
    assert set(_manifest(tmp_path / "project" / "docs")["d1"]) == keys
    chat = _manifest(tmp_path / "project" / "conversations")[CHAT]
    assert set(chat) == {*keys, "attachments", "render_version"}


@pytest.mark.parametrize("key", ["content", "files", "attachments"])
@pytest.mark.parametrize("value", ["a string", {"a": "dict"}, 7])
def test_a_message_of_an_unexpected_shape_keeps_the_good_copy(server, client, tmp_path, key, value):
    server.add_chat(CHAT, text="good copy")
    client.conversations.pull_standalone(tmp_path)
    server.add_chat(CHAT, messages=[{**message("x"), key: value}], updated_at="t2")

    result = client.conversations.pull_standalone(tmp_path)

    assert [(n.id, str(n.cause)) for n in result.not_saved] == [(CHAT, "malformed")]
    assert "good copy" in (tmp_path / CHAT_MD).read_text()


def test_an_orphan_of_an_unexpected_shape_does_not_cost_the_chat(server, client, tmp_path):
    orphan = {**message("x"), "uuid": "m2", "parent_message_uuid": "gone", "content": 7}
    server.add_chat(CHAT, messages=[message("good"), orphan])

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "created"}


# ------------------------------------------------------------------- when it was updated


def _without_date(server, how: str) -> None:
    for chat in server.conversations.values():
        if how == "null":
            chat["updated_at"] = None
        else:
            del chat["updated_at"]


@pytest.mark.parametrize("how", ["null", "missing"])
def test_a_chat_without_a_date_is_fetched_every_time_and_costs_nothing_else(
    server, client, tmp_path, how
):
    server.add_chat(CHAT)
    _without_date(server, how)
    server.add_chat("chat-2", "gone")
    client.conversations.pull_standalone(tmp_path)

    # The backup reads an empty date as an image that failed.
    assert "updated_at" not in _manifest(tmp_path)[CHAT]
    del server.conversations["chat-2"]
    server.requested.clear()
    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert result == {CHAT_MD: "unchanged", "gone-chat-2.md": "deleted"}
    assert server.chat_requests() == [CHAT]


def test_a_chat_edited_after_it_was_listed_is_not_marked_as_newer_than_its_text(
    server, client, tmp_path
):
    """The listing says "t2", but the text that arrives is still the one from "t1"."""
    server.add_chat(CHAT, text="old text")
    stale = FakeResponse.of(server.conversations[CHAT])
    server.add_chat(CHAT, text="new text", updated_at="t2")
    server.faults[f"/{CHAT}?"] = stale
    client.conversations.pull_standalone(tmp_path)

    server.faults.clear()
    client.conversations.pull_standalone(tmp_path)
    assert "new text" in (tmp_path / CHAT_MD).read_text()

    server.requested.clear()
    client.conversations.pull_standalone(tmp_path)
    assert server.chat_requests() == []


def test_a_fetched_chat_without_a_date_takes_the_one_it_was_listed_with(server, client, tmp_path):
    server.add_chat(CHAT)
    server.faults[f"/{CHAT}?"] = FakeResponse.of({**server.conversations[CHAT], "updated_at": None})

    client.conversations.pull_standalone(tmp_path)

    assert _manifest(tmp_path)[CHAT]["updated_at"] == "t1"


# ------------------------------------------------------------------------------ images


def test_a_tool_image_is_saved_and_linked(server, client, tmp_path):
    server.add_chat(CHAT, messages=_with_blocks(_result(_tool_image())))

    result = client.conversations.pull_standalone(tmp_path)

    relpath = f"attachments/{CHAT}/img-1-image.webp"
    assert result == {relpath: "created", CHAT_MD: "created"}
    assert (tmp_path / relpath).read_bytes() == IMAGE_BYTES
    assert f"[Result]\n![image]({relpath})" in (tmp_path / CHAT_MD).read_text()
    assert _manifest(tmp_path)[CHAT]["attachments"] == [relpath]
    assert not result.unrendered


def _refused(code: int):
    return lambda server: server.faults.update({"/files/img-1": status(code)})


# A tool image claude.ai will never hand over -> it must not be asked for every night.
GONE_FOR_GOOD = {
    "403": (_tool_image(), _refused(403), 1),
    "404": (_tool_image(), _refused(404), 1),
    "410": (_tool_image(), _refused(410), 1),
    "no preview": ({"type": "image", "file_uuid": "img-1"}, None, 0),
    "null preview": (_tool_image(preview_url=None), None, 0),
    "another host": (_tool_image(preview_url="@evil.example/x"), None, 0),
    "absolute url": (_tool_image(preview_url="https://evil.example/api/x"), None, 0),
    "unsafe id": (_tool_image("../../x"), None, 0),
    "id with a newline": (_tool_image("img-1\n"), None, 0),
    "no id": (_tool_image(None), None, 0),
    "id that is not text": (_tool_image(["img-1"]), None, 0),
}


@pytest.mark.parametrize("case", GONE_FOR_GOOD)
def test_a_tool_image_that_cannot_be_had_is_marked_and_not_retried(server, client, tmp_path, case):
    item, break_it, requests = GONE_FOR_GOOD[case]
    server.add_chat(CHAT, messages=_with_blocks(_result(item)))
    if break_it:
        break_it(server)

    first = client.conversations.pull_standalone(tmp_path)
    second = client.conversations.pull_standalone(tmp_path)

    assert first == {CHAT_MD: "created"}
    assert first.not_saved == []
    assert _unrendered(first) == [(CHAT, "image", "image", 1)]
    assert "[Image not downloaded: image]" in (tmp_path / CHAT_MD).read_text()
    assert second == {CHAT_MD: "unchanged"}
    assert len(_previews(server)) == requests


# Not claude.ai's own answer, so it says nothing about the image.
PROXY_BLOCK = FakeResponse("<html>Blocked by policy</html>", 403, {"content-type": "text/html"})


@pytest.mark.parametrize(
    "fault",
    [
        Timeout("slow", 28),
        status(500),
        status(429),
        PROXY_BLOCK,
        FakeResponse("", 403),
        FakeResponse("[]", 403, {"content-type": "application/json"}),
    ],
    ids=["timeout", "500", "429", "proxy 403", "empty 403", "odd json 403"],
)
def test_a_tool_image_that_may_work_later_is_retried(server, client, tmp_path, fault):
    server.add_chat(CHAT, messages=_with_blocks(_result(_tool_image())))
    server.faults["/files/img-1"] = fault

    first = client.conversations.pull_standalone(tmp_path)
    assert [n.id for n in first.not_saved] == ["img-1"]
    assert first.unrendered == []
    assert _manifest(tmp_path)[CHAT]["updated_at"] == ""

    server.faults.clear()
    second = client.conversations.pull_standalone(tmp_path)
    assert second[f"attachments/{CHAT}/img-1-image.webp"] == "created"
    assert second[CHAT_MD] == "updated"


@pytest.mark.parametrize("fault", [DEAD_TOKEN, CLOUDFLARE, status(401)])
def test_a_tool_image_can_still_stop_the_run(server, client, tmp_path, fault):
    server.add_chat(CHAT, messages=_with_blocks(_result(_tool_image())))
    server.faults["/files/img-1"] = fault

    with pytest.raises(AuthError):
        client.conversations.pull_standalone(tmp_path)


@pytest.mark.parametrize("change", [{"preview_url": None}, {"preview_url": "@evil.example/x"}])
def test_an_upload_without_a_usable_preview_is_reported(server, client, tmp_path, change):
    server.add_chat(CHAT, files=[{**image("img-1"), **change}])

    result = client.conversations.pull_standalone(tmp_path)

    assert result == {CHAT_MD: "created"}
    assert _unrendered(result) == [(CHAT, "image", "image", 1)]
    assert "[Image not downloaded: shot.png]" in (tmp_path / CHAT_MD).read_text()
    assert _previews(server) == []


def test_an_image_both_uploaded_and_returned_by_a_tool_is_one_file(server, client, tmp_path):
    returned = _with_blocks(_result(_tool_image()))[0]
    uploaded = {**message("mine", files=[image("img-1")]), "uuid": "m2"}
    server.add_chat(CHAT, messages=[returned, {**uploaded, "parent_message_uuid": "m1"}])

    client.conversations.pull_standalone(tmp_path)

    relpath = f"attachments/{CHAT}/img-1-shot.webp"
    assert len(_previews(server)) == 1
    assert [p.name for p in (tmp_path / "attachments" / CHAT).iterdir()] == ["img-1-shot.webp"]
    assert (tmp_path / CHAT_MD).read_text().count(relpath) == 2


def test_an_image_shown_twice_is_asked_for_and_reported_once(server, client, tmp_path):
    server.add_chat(CHAT, messages=_with_blocks(_result(_tool_image()), _result(_tool_image())))
    server.faults["/files/img-1"] = status(404)

    result = client.conversations.pull_standalone(tmp_path)

    assert len(_previews(server)) == 1
    assert _unrendered(result) == [(CHAT, "image", "image", 1)]


def test_a_tool_image_with_text_is_saved_too(server, client, tmp_path):
    server.add_chat(CHAT, messages=_with_blocks(_result(_tool_image(text="a caption"))))

    client.conversations.pull_standalone(tmp_path)

    relpath = f"attachments/{CHAT}/img-1-image.webp"
    assert (tmp_path / relpath).read_bytes() == IMAGE_BYTES
    assert f"![image]({relpath})\na caption" in (tmp_path / CHAT_MD).read_text()


@pytest.mark.parametrize("why", ["refused", "no preview"])
def test_the_report_of_an_image_is_true_whatever_the_reason(server, client, tmp_path, why):
    item = _tool_image() if why == "refused" else _tool_image(preview_url=None)
    server.add_chat(CHAT, messages=_with_blocks(_result(item)))
    server.faults["/files/img-1"] = status(404)

    (item,) = client.conversations.pull_standalone(tmp_path).unrendered

    assert item.reason == "1 image(s) that could not be downloaded from claude.ai"


def test_a_link_in_a_tool_result_is_never_requested(server, client, tmp_path):
    item = {"type": "knowledge", "title": "Doc", "url": "https://claude.ai/api/secret"}
    server.add_chat(CHAT, messages=_with_blocks(_result(item)))

    client.conversations.pull_standalone(tmp_path)

    assert not [url for url in server.requested if "secret" in url]


# -------------------------------------------------------------------------- the report


def _add_odd_chat(server, project: str | None = None, uuid: str = CHAT) -> None:
    orphan = {**message("lost"), "uuid": "m2", "parent_message_uuid": "gone"}
    blocks = [{"type": "hologram"}, {"type": "hologram"}, {"type": "a secret sentence"}]
    server.add_chat(uuid, project=project, messages=[*_with_blocks(*blocks), orphan])


ODD_CHAT = [
    (CHAT, "block", "hologram", 2),
    (CHAT, "block", "unknown", 1),
    (CHAT, "message", "orphan", 1),
]


def test_an_odd_chat_is_saved_and_reported_apart(server, client, tmp_path, caplog):
    _add_odd_chat(server)

    result = client.conversations.pull_standalone(tmp_path)

    assert result == {CHAT_MD: "created"}
    assert result.not_saved == []
    assert _unrendered(result) == ODD_CHAT
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == len(ODD_CHAT)
    assert all(CHAT_MD in line and CHAT in line for line in warnings)
    assert "secret" not in "".join(warnings)


def test_a_broken_orphan_says_where_it_broke_and_is_not_reported_as_shown(
    server, client, tmp_path, caplog
):
    caplog.set_level("DEBUG")
    broken = [{"type": "text", "text": ["a secret sentence"]}]
    orphan = {**message("x"), "uuid": "m2", "parent_message_uuid": "gone", "content": broken}
    server.add_chat(CHAT, messages=[message("good"), orphan])

    (item,) = client.conversations.pull_standalone(tmp_path).unrendered

    assert (str(item.part), item.type, item.count) == ("message", "malformed", 1)
    assert "not fully shown" in item.reason
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "in format_content" in logged
    assert "TypeError" in logged
    assert "secret" not in logged


def test_a_chat_with_a_message_without_content_is_saved(server, client, tmp_path):
    bare = {"uuid": "m2", "sender": "assistant", "parent_message_uuid": "m1", "text": "bare"}
    server.add_chat(CHAT, messages=[message("good"), bare])

    result = client.conversations.pull_standalone(tmp_path)

    assert result == {CHAT_MD: "created"}
    assert _unrendered(result) == [(CHAT, "message", "without_content", 1)]
    assert "**Claude**\nbare\n" in (tmp_path / CHAT_MD).read_text()


def test_a_chat_with_null_content_is_saved(server, client, tmp_path):
    empty = {**message(None), "uuid": "m2", "parent_message_uuid": "m1"}
    spoken = {**empty, "uuid": "m3", "parent_message_uuid": "m2", "text": "top-level words"}
    server.add_chat(CHAT, messages=[message("good"), empty, spoken])

    result = client.conversations.pull_standalone(tmp_path)

    assert result == {CHAT_MD: "created"}
    assert _unrendered(result) == [(CHAT, "message", "without_content", 2)]
    text = (tmp_path / CHAT_MD).read_text()
    assert "good" in text
    assert "[Not shown: message without content]" in text
    assert "top-level words" in text


def _bare(uuid: str = "m1", parent: str = ROOT_MESSAGE, **fields: object) -> dict:
    return {"uuid": uuid, "sender": "human", "parent_message_uuid": parent, **fields}


NOTHING_TO_SHOW = {
    "null": [_bare(content=None)],
    "missing": [_bare()],
    "null and an empty text": [_bare(content=None, text="")],
    "every message": [_bare(content=None), _bare("m2", "m1", content=None)],
    "next to an empty message": [message(""), _bare("m2", "m1", content=None)],
    "with a missing parent": [_bare(parent="gone", content=None)],
}


@pytest.mark.parametrize("case", NOTHING_TO_SHOW)
def test_a_chat_that_came_with_nothing_to_show_keeps_the_good_copy(server, client, tmp_path, case):
    server.add_chat(CHAT, text="good copy")
    client.conversations.pull_standalone(tmp_path)
    server.add_chat(CHAT, messages=NOTHING_TO_SHOW[case], updated_at="t2")

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    assert result == {CHAT_MD: "not_saved"}
    assert [(n.id, str(n.cause)) for n in result.not_saved] == [(CHAT, "malformed")]
    assert result.unrendered == []
    assert "good copy" in (tmp_path / CHAT_MD).read_text()

    server.add_chat(CHAT, text="back again", updated_at="t2")
    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "updated"}


@pytest.mark.parametrize(
    "other",
    [
        {"content": [{"type": "text", "text": "words"}]},
        {"content": None, "text": "top-level words"},
        {"content": None, "attachments": [{"file_name": "", "extracted_content": "paste"}]},
        {"content": [{"type": "hologram"}]},
    ],
    ids=["content", "top-level text", "paste", "unknown block"],
)
def test_a_null_message_does_not_stop_a_chat_that_has_something_to_show(
    server, client, tmp_path, other
):
    """Failing it would keep the chat from ever being updated again."""
    server.add_chat(CHAT, messages=[_bare(content=None), _bare("m2", "m1", **other)])

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "created"}


def test_a_chat_of_empty_messages_is_saved_as_before(server, client, tmp_path):
    server.add_chat(CHAT, messages=[message("")])

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "created"}


def test_a_chat_with_a_null_title_is_saved_as_untitled(server, client, tmp_path):
    server.add_chat(CHAT, None)

    assert client.conversations.pull_standalone(tmp_path) == {"untitled-chat-1.md": "created"}
    assert "### Untitled\n" in (tmp_path / "untitled-chat-1.md").read_text()

    again = client.conversations.pull_standalone(tmp_path, prune=True)
    assert again == {"untitled-chat-1.md": "unchanged"}


def test_a_chat_with_an_empty_title_keeps_its_file_name(server, client, tmp_path):
    server.add_chat(CHAT, "")

    assert client.conversations.pull_standalone(tmp_path) == {"conversation-chat-1.md": "created"}


def test_every_project_level_result_carries_the_report(server, client, tmp_path):
    server.add_project(P)
    _add_odd_chat(server, P)

    everything = client.projects.pull_all(tmp_path / "all")
    one = client.projects.pull(P, tmp_path / "one")

    assert _unrendered(everything) == ODD_CHAT
    assert _unrendered(everything["Project"]) == ODD_CHAT
    assert _unrendered(one) == ODD_CHAT
    assert everything.not_saved == one.not_saved == []


def test_a_chat_that_could_not_be_saved_is_not_reported_as_incomplete(server, client, tmp_path):
    _add_odd_chat(server)
    (tmp_path / CHAT_MD).mkdir()

    result = client.conversations.pull_standalone(tmp_path)

    assert [n.id for n in result.not_saved] == [CHAT]
    assert result.unrendered == []


@pytest.mark.parametrize(
    "command",
    [
        ["project", "pull", P],
        ["conversations", "pull", P],
        ["account", "pull"],
        ["account", "pull-conversations"],
    ],
    ids=" ".join,
)
@pytest.mark.parametrize("something_failed", [False, True])
def test_cli_lists_what_it_could_not_show_and_only_failures_exit_one(
    server, tmp_path, monkeypatch, capsys, command, something_failed
):
    server.add_project(P)
    _add_odd_chat(server, P)
    _add_odd_chat(server, None, "chat-2")
    if something_failed:
        server.add_chat("bad-p", project=P)
        server.add_chat("bad-s")
        server.faults |= {"/bad-p?": status(500), "/bad-s?": status(500)}
    monkeypatch.setattr(sys, "argv", ["claude-client", "--token", TOKEN, *command, str(tmp_path)])
    monkeypatch.setattr(cli, "init_logging", lambda: None)

    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code

    err = capsys.readouterr().err
    assert code == int(something_failed)
    assert "hologram" in err
    assert ("not saved" in err) == something_failed


def test_an_unchanged_chat_is_not_reported_again(server, client, tmp_path):
    _add_odd_chat(server)
    client.conversations.pull_standalone(tmp_path)

    assert client.conversations.pull_standalone(tmp_path).unrendered == []


# ------------------------------------------------- a known part without its main field

MISSING = object()
GONE = pytest.mark.parametrize("gone", [MISSING, None], ids=["missing", "null"])


def _without(part: dict, key: str, gone: object) -> dict:
    """`part` as claude.ai would send it without `key`, or with a null one."""
    rest = {name: value for name, value in part.items() if name != key}
    return rest if gone is MISSING else {**rest, key: gone}


def _text(text: object) -> dict:
    return {"type": "text", "text": text}


def _tool_call(**fields: object) -> dict:
    return {"type": "tool_use", "input": {"q": "x"}, **fields}


def _arrives_as(server, uuid: str, /, **changes: object) -> None:
    """From now on the chat's own answer has these changes; what's listed stays whole."""
    chat = {**server.conversations[uuid], **changes}
    left = {key: value for key, value in chat.items() if value is not MISSING}
    server.faults[f"/{uuid}?"] = FakeResponse.of(left)


def _message_with(*blocks: dict, **fields: object) -> list[dict]:
    return [{**_with_blocks(*blocks)[0], **fields}]


THINKING_WITHOUT_TEXT = {"type": "thinking", "thinking": "", "summaries": []}
ATTACHMENT = {"file_name": "a.txt", "file_type": "txt", "extracted_content": "pasted words"}
ATTACHMENT_WITHOUT_TEXT = {**ATTACHMENT, "extracted_content": ""}
BLOB = {"file_kind": "blob", "file_name": "a.xlsx"}
IMAGE_WITHOUT_PREVIEW = {**image("img-1"), "preview_url": None}
LOST_TEXT = {gone: _without(_text("x"), "text", gone) for gone in (MISSING, None)}
# The messages of a chat when all that had words in it came without them.
NOTHING_LEFT = {
    "no messages": lambda gone: gone,
    "text": lambda gone: _with_blocks(LOST_TEXT[gone]),
    "text and thinking": lambda gone: _with_blocks(THINKING_WITHOUT_TEXT, LOST_TEXT[gone]),
    "text and an empty one": lambda gone: _with_blocks(_text(""), LOST_TEXT[gone]),
    "text and an empty result": lambda gone: _with_blocks(_result(), LOST_TEXT[gone]),
    "text and an attachment without any": lambda gone: _message_with(
        LOST_TEXT[gone], attachments=[ATTACHMENT_WITHOUT_TEXT]
    ),
    "text with a missing parent": lambda gone: _message_with(
        LOST_TEXT[gone], parent_message_uuid="gone"
    ),
    "tool call": lambda gone: _with_blocks(_without(_tool_call(name="search"), "input", gone)),
    "tool result": lambda gone: _with_blocks(_without(_result(), "content", gone)),
    "text of a tool result": lambda gone: _with_blocks(_result(LOST_TEXT[gone])),
    "text of an attachment": lambda gone: _message_with(
        attachments=[_without(ATTACHMENT, "extracted_content", gone)]
    ),
    "text and a file": lambda gone: _message_with(LOST_TEXT[gone], files=[BLOB]),
    "text and an image": lambda gone: _message_with(LOST_TEXT[gone], files=[IMAGE_WITHOUT_PREVIEW]),
    "text and a tool's file": lambda gone: _with_blocks(
        LOST_TEXT[gone], _result({"type": "local_resource", "name": "out.csv"})
    ),
    "text and a tool's image": lambda gone: _with_blocks(
        LOST_TEXT[gone], _result(_tool_image(preview_url=None))
    ),
}


@GONE
@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize("case", NOTHING_LEFT)
def test_a_chat_with_nothing_left_in_it_never_replaces_the_good_copy(
    server, client, tmp_path, case, prune, gone
):
    server.add_chat(CHAT, text="good copy")
    client.conversations.pull_standalone(tmp_path)
    good = (tmp_path / CHAT_MD).read_bytes()
    server.add_chat(CHAT, text="new words", updated_at="t2")
    _arrives_as(server, CHAT, chat_messages=NOTHING_LEFT[case](gone))

    result = client.conversations.pull_standalone(tmp_path, prune=prune)

    assert result == {CHAT_MD: "not_saved"}
    assert [(n.id, str(n.cause)) for n in result.not_saved] == [(CHAT, "malformed")]
    assert result.unrendered == []
    assert (tmp_path / CHAT_MD).read_bytes() == good

    server.faults.clear()
    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "updated"}
    assert "new words" in (tmp_path / CHAT_MD).read_text()


# A whole part -> how it comes without its main field, the mark that leaves, what's reported.
ONE_PART_MISSING = {
    "text": (
        _text("x"),
        lambda gone: LOST_TEXT[gone],
        '[Not shown: block of type "text"]',
        ("block", "text"),
    ),
    "tool call": (
        _tool_call(name="search"),
        lambda gone: _without(_tool_call(name="search"), "input", gone),
        '[Not shown: block of type "tool_use" (search)]',
        ("block", "tool_use"),
    ),
    "tool call without a name": (
        _tool_call(),
        lambda gone: _without(_tool_call(), "input", gone),
        '[Not shown: block of type "tool_use"]',
        ("block", "tool_use"),
    ),
    "tool result": (
        _result(_text("x")),
        lambda gone: _without(_result(), "content", gone),
        '[Not shown: block of type "tool_result"]',
        ("block", "tool_result"),
    ),
    "text of a tool result": (
        _result(_text("x")),
        lambda gone: _result(LOST_TEXT[gone]),
        '[Result]\n[Not shown: tool result item of type "text"]',
        ("tool result item", "text"),
    ),
}


@GONE
@pytest.mark.parametrize("case", ONE_PART_MISSING)
def test_a_missing_part_leaves_a_mark_and_the_next_run_repairs_it(
    server, client, tmp_path, case, gone
):
    part, spoil, mark, reported = ONE_PART_MISSING[case]
    server.add_chat(CHAT, messages=_with_blocks(_text("good words"), part))
    client.conversations.pull_standalone(tmp_path)
    whole = (tmp_path / CHAT_MD).read_bytes()
    server.conversations[CHAT]["updated_at"] = "t2"
    _arrives_as(server, CHAT, chat_messages=_with_blocks(_text("good words"), spoil(gone)))

    first = client.conversations.pull_standalone(tmp_path)

    assert first == {CHAT_MD: "updated"}
    assert first.not_saved == []
    assert _unrendered(first) == [(CHAT, *reported, 1)]
    assert f"good words\n\n{mark}\n" in (tmp_path / CHAT_MD).read_text()

    server.faults.clear()
    second = client.conversations.pull_standalone(tmp_path)
    assert second == {CHAT_MD: "updated"}
    assert second.unrendered == []
    assert (tmp_path / CHAT_MD).read_bytes() == whole

    server.requested.clear()
    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "unchanged"}
    assert server.chat_requests() == []


@GONE
def test_an_attachment_without_its_text_leaves_a_mark_and_the_next_run_repairs_it(
    server, client, tmp_path, gone
):
    server.add_chat(CHAT, messages=_message_with(_text("typed"), attachments=[ATTACHMENT]))
    client.conversations.pull_standalone(tmp_path)
    whole = (tmp_path / CHAT_MD).read_bytes()
    server.conversations[CHAT]["updated_at"] = "t2"
    lost = _without(ATTACHMENT, "extracted_content", gone)
    _arrives_as(server, CHAT, chat_messages=_message_with(_text("typed"), attachments=[lost, lost]))

    first = client.conversations.pull_standalone(tmp_path)

    assert first == {CHAT_MD: "updated"}
    assert _unrendered(first) == [(CHAT, "attachment", "txt", 2)]
    mark = '[Not shown: attachment of type "txt" (a.txt)]'
    assert f"{mark}\n\n{mark}\n\ntyped\n" in (tmp_path / CHAT_MD).read_text()

    server.faults.clear()
    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "updated"}
    assert (tmp_path / CHAT_MD).read_bytes() == whole

    server.requested.clear()
    client.conversations.pull_standalone(tmp_path)
    assert server.chat_requests() == []


def test_a_saved_image_is_worth_saving_the_chat_but_the_mark_of_a_failed_one_is_not(
    server, client, tmp_path
):
    server.add_chat(CHAT, messages=_message_with({"type": "text"}, files=[image("img-1")]))
    server.faults["/files/img-1"] = status(500)

    failed = client.conversations.pull_standalone(tmp_path)
    assert failed[CHAT_MD] == "not_saved"
    assert {n.id for n in failed.not_saved} == {CHAT, "img-1"}
    assert not (tmp_path / CHAT_MD).exists()

    server.faults.clear()
    saved = client.conversations.pull_standalone(tmp_path)
    assert saved[CHAT_MD] == "created"
    assert _unrendered(saved) == [(CHAT, "block", "text", 1)]


def test_the_text_next_to_a_file_that_was_not_downloaded_is_worth_saving(server, client, tmp_path):
    captioned = _result(_tool_image(preview_url=None, text="a caption"))
    server.add_chat(CHAT, messages=_with_blocks({"type": "text"}, captioned))

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "created"}
    assert "a caption" in (tmp_path / CHAT_MD).read_text()


def test_a_result_with_words_and_a_missing_text_is_worth_saving(server, client, tmp_path):
    """The words are inside the same part that has the mark, and nowhere else."""
    server.add_chat(CHAT, messages=_with_blocks(_result(_text("good words"), {"type": "text"})))

    for status_now in ("created", "unchanged"):
        result = client.conversations.pull_standalone(tmp_path)
        assert result == {CHAT_MD: status_now}
        assert _unrendered(result) == [(CHAT, "tool result item", "text", 1)]

    mark = '[Not shown: tool result item of type "text"]'
    assert f"[Result]\ngood words\n{mark}\n" in (tmp_path / CHAT_MD).read_text()
    assert server.chat_requests() == [CHAT, CHAT]


@GONE
@pytest.mark.parametrize("top_level", [{}, {"text": "top-level words"}], ids=["mark", "text"])
def test_a_chat_with_a_message_without_content_is_fetched_until_it_comes_whole(
    server, client, tmp_path, top_level, gone
):
    second = {**message("second words"), "uuid": "m2", "parent_message_uuid": "m1"}
    server.add_chat(CHAT, messages=[message("good words"), second])
    bare = _without({**second, **top_level}, "content", gone)
    _arrives_as(server, CHAT, chat_messages=[message("good words"), bare])

    for _ in range(2):
        result = client.conversations.pull_standalone(tmp_path)
        assert _unrendered(result) == [(CHAT, "message", "without_content", 1)]

    server.faults.clear()
    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "updated"}
    assert "second words" in (tmp_path / CHAT_MD).read_text()

    server.requested.clear()
    client.conversations.pull_standalone(tmp_path)
    assert server.chat_requests() == []


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [message("words"), {**message(""), "uuid": "m2", "content": []}],
        _with_blocks(_text("")),
        _with_blocks(_text("words"), _tool_call(name="search", input={})),
        _with_blocks(_text("words"), {"type": "tool_result", "content": ""}),
        _with_blocks(_text("words"), _result()),
        _with_blocks(_text("words"), _result(_text(""))),
        _message_with(attachments=[ATTACHMENT_WITHOUT_TEXT]),
    ],
    ids=[
        "chat",
        "message",
        "text",
        "tool call",
        "result",
        "result list",
        "result text",
        "attachment",
    ],
)
def test_an_empty_field_is_not_a_missing_one(server, client, tmp_path, messages):
    server.add_chat(CHAT, messages=messages)

    first = client.conversations.pull_standalone(tmp_path)

    assert first == {CHAT_MD: "created"}
    assert first.not_saved == first.unrendered == []
    assert "Not shown" not in (tmp_path / CHAT_MD).read_text()
    server.requested.clear()
    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "unchanged"}
    assert server.chat_requests() == []


def test_a_chat_with_an_unknown_part_is_not_fetched_again(server, client, tmp_path):
    """Asking again wouldn't help: nothing is missing from the answer."""
    _add_odd_chat(server)
    client.conversations.pull_standalone(tmp_path)
    server.requested.clear()

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "unchanged"}
    assert server.chat_requests() == []


@pytest.mark.parametrize("others", [[], [message("good")]], ids=["alone", "next to words"])
def test_what_a_broken_section_had_shown_does_not_count(others):
    """Its words never get to the file, so they can't make the chat worth saving."""
    blocks = [_text("lost words"), {"type": "text"}, _text(["not", "text"])]
    (orphan,) = _message_with(*blocks, uuid="m2", parent_message_uuid="gone")

    rendered = render_conversation({"name": "Chat", "chat_messages": [*others, orphan]}, {})

    assert "lost words" not in rendered.markdown
    assert rendered.incomplete
    assert rendered.came_empty == (not others)
    assert [(str(part), kind) for part, kind in rendered.unrendered] == [("message", "malformed")]


def test_a_chat_already_emptied_on_disk_is_repaired_by_a_normal_pull(server, client, tmp_path):
    server.add_chat(CHAT, text="good words")
    client.conversations.pull_standalone(tmp_path)
    whole = (tmp_path / CHAT_MD).read_bytes()
    entries = _manifest(tmp_path)
    entries[CHAT]["render_version"] = 1
    (tmp_path / MANIFEST_NAME).write_text(json.dumps(entries))
    (tmp_path / CHAT_MD).write_text("### Chat\n")

    assert client.conversations.pull_standalone(tmp_path) == {CHAT_MD: "updated"}
    assert (tmp_path / CHAT_MD).read_bytes() == whole

    server.requested.clear()
    client.conversations.pull_standalone(tmp_path)
    assert server.chat_requests() == []


# ----------------------------------------------------------------- without its own uuid


@GONE
def test_two_chats_that_arrive_without_a_uuid_keep_a_file_each(server, client, tmp_path, gone):
    words = {"aaaaaaaa-1": "first words", "bbbbbbbb-2": "second words"}
    for uuid, text in words.items():
        server.add_chat(uuid, text=text)
    client.conversations.pull_standalone(tmp_path)
    for uuid in words:
        server.conversations[uuid]["updated_at"] = "t2"
        _arrives_as(server, uuid, uuid=gone)

    result = client.conversations.pull_standalone(tmp_path, prune=True)

    files = {"chat-aaaaaaaa.md": "first words", "chat-bbbbbbbb.md": "second words"}
    assert result == dict.fromkeys(files, "unchanged")
    assert {path.name for path in tmp_path.glob("*.md")} == set(files)
    for name, text in files.items():
        assert text in (tmp_path / name).read_text()


# ------------------------------------------------------------------- export and migrate


@GONE
def test_export_leaves_out_and_names_a_chat_without_its_messages(server, client, gone):
    server.add_project(P)
    server.add_chat(CHAT, project=P)
    server.add_chat("chat-2", "Good", "good words", project=P)
    _arrives_as(server, CHAT, chat_messages=gone)

    data = client.projects.export_data(P)

    assert [chat["uuid"] for chat in data.conversations] == ["chat-2"]
    assert [(n.id, str(n.cause)) for n in data.not_saved] == [(CHAT, "malformed")]


@GONE
def test_migrate_never_replaces_a_chat_with_one_without_its_messages(server, client, gone):
    server.add_project(P)
    server.add_project("p2")
    server.add_chat(CHAT, text="good words", project=P)
    migrate_project(client, P, client, "p2")
    migrated = list(server.docs["p2"])
    assert "good words" in migrated[0]["content"]
    _arrives_as(server, CHAT, chat_messages=gone)

    result = migrate_project(client, P, client, "p2")

    assert server.docs["p2"] == migrated
    assert [(n.id, str(n.cause)) for n in result.not_saved] == [(CHAT, "malformed")]
    assert result["conversations"] == 0


@GONE
@pytest.mark.parametrize("already_migrated", [True, False])
@pytest.mark.parametrize("case", NOTHING_LEFT)
def test_migrate_leaves_out_a_chat_with_nothing_left_in_it_and_keeps_its_name(
    server, client, case, already_migrated, gone
):
    """No other chat with its title may take the name, or it would replace the good copy."""
    server.add_project(P)
    server.add_project("p2")
    server.add_chat(CHAT, "Plan", "good words", project=P, created_at="t1")
    server.add_chat("chat-2", "Plan", "other words", project=P, created_at="t2")
    if already_migrated:
        migrate_project(client, P, client, "p2")
    good = [doc for doc in server.docs["p2"] if doc["file_name"] == "Conversation - Plan"]
    assert len(good) == already_migrated
    _arrives_as(server, CHAT, chat_messages=NOTHING_LEFT[case](gone))

    result = migrate_project(client, P, client, "p2")

    others = [doc for doc in server.docs["p2"] if doc not in good]
    assert [doc for doc in server.docs["p2"] if doc in good] == good
    assert [doc["file_name"] for doc in others] == ["Conversation - Plan-chat-2"]
    assert "other words" in others[0]["content"]
    assert [(n.id, str(n.cause)) for n in result.not_saved] == [(CHAT, "malformed")]
    assert result["conversations"] == 1


def test_migrate_still_copies_a_chat_that_is_only_missing_a_part(server, client):
    server.add_project(P)
    server.add_project("p2")
    messages = _with_blocks(_text("good words"), {"type": "text"})
    server.add_chat(CHAT, "Plan", messages=messages, project=P)

    result = migrate_project(client, P, client, "p2")

    (doc,) = server.docs["p2"]
    assert 'good words\n\n[Not shown: block of type "text"]' in doc["content"]
    assert result.not_saved == []


def test_migrate_still_copies_a_chat_that_only_has_images_and_files(server, client):
    """Nothing was lost: this is all there is in it."""
    server.add_project(P)
    server.add_project("p2")
    server.add_chat(CHAT, messages=_message_with(files=[image("img-1"), BLOB]), project=P)

    result = migrate_project(client, P, client, "p2")

    (doc,) = server.docs["p2"]
    assert "[Image not downloaded: shot.png]\n\n[File not downloaded: a.xlsx]" in doc["content"]
    assert result.not_saved == []

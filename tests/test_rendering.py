"""A conversation never loses content without a mark."""

import json
import re
from pathlib import Path

import pytest

from claude_client.render import conversation_to_markdown, render_conversation

from .fake_claude import ROOT_MESSAGE, image

FIXTURES = Path(__file__).parent / "fixtures"
HALF_EMOJI = "\ud83d"
ORPHANS = "#### Messages with a missing parent"


def _msg(uuid: str, parent: str = ROOT_MESSAGE, *content: dict, **fields) -> dict:
    return {
        "uuid": uuid,
        "sender": "human",
        "parent_message_uuid": parent,
        "content": list(content),
        **fields,
    }


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _result(*items: dict) -> dict:
    return {"type": "tool_result", "content": list(items)}


def _paste(text: str, name: str = "") -> dict:
    return {
        "id": "att",
        "file_name": name,
        "file_type": "txt",
        "file_size": len(text),
        "extracted_content": text,
        "created_at": "2024-01-01",
    }


def _render(*messages: dict, saved: dict[str, str] | None = None):
    return render_conversation({"name": "Chat", "chat_messages": list(messages)}, saved or {})


def _reported(rendered) -> dict[tuple[str, str], int]:
    return {(str(part), kind): count for (part, kind), count in rendered.unrendered.items()}


# ------------------------------------------------------------------------ the property

# Every shape a message can hold, known or not, built around a token of its own.
SHAPES = {
    "text": lambda t: {"content": [_text(t)]},
    "thinking": lambda t: {"content": [{"type": "thinking", "thinking": t}]},
    "thinking summary": lambda t: {
        "content": [{"type": "thinking", "thinking": "", "summaries": [{"summary": t}]}]
    },
    "tool use": lambda t: {"content": [{"type": "tool_use", "name": t, "input": {}}]},
    "tool input": lambda t: {"content": [{"type": "tool_use", "name": "x", "input": {"q": t}}]},
    "result string": lambda t: {"content": [{"type": "tool_result", "content": t}]},
    "result text": lambda t: {"content": [_result(_text(t))]},
    "result knowledge title": lambda t: {
        "content": [_result({"type": "knowledge", "title": t, "url": "https://example.com"})]
    },
    "result knowledge url": lambda t: {
        "content": [_result({"type": "knowledge", "title": "x", "url": f"https://e.com/{t}"})]
    },
    "result local resource": lambda t: {
        "content": [_result({"type": "local_resource", "name": t, "uuid": "u"})]
    },
    "result unknown item": lambda t: {"content": [_result({"type": t, "data": "x"})]},
    "unknown block": lambda t: {"content": [{"type": t, "data": "x"}]},
    "paste": lambda t: {"attachments": [_paste(t)]},
    "attachment without text": lambda t: {"attachments": [_paste("", name=t)]},
    "unknown attachment": lambda t: {"attachments": [{"file_type": t}]},
    "uploaded image": lambda t: {"files": [{**image(t), "file_name": t}]},
    "image without preview": lambda t: {"files": [{"file_kind": "image", "file_name": t}]},
    "blob": lambda t: {"files": [{"file_kind": "blob", "file_uuid": t, "file_name": t}]},
    "blob in files_v2": lambda t: {"files_v2": [{"file_kind": "blob", "file_name": t}]},
    "unknown file": lambda t: {"files": [{"file_kind": t}]},
}


def test_every_part_of_a_conversation_is_in_the_output_or_in_the_report():
    tokens: list[str] = []

    def everything(place: str) -> dict[str, list[dict]]:
        merged: dict[str, list[dict]] = {}
        for number, shape in enumerate(SHAPES.values()):
            tokens.append(f"{place}-{number}-x")
            for key, parts in shape(tokens[-1]).items():
                merged.setdefault(key, []).extend(parts)
        return merged

    rendered = _render(
        {**_msg("root"), **everything("thread")},
        {**_msg("a", "root"), **everything("branch-a")},
        {**_msg("b", "root"), **everything("branch-b")},
        {**_msg("lost", "nowhere"), **everything("orphan")},
        {**_msg("lost-child", "lost"), **everything("orphan-child")},
    )

    reported = {kind for _, kind in rendered.unrendered}
    assert len(tokens) == 5 * len(SHAPES)
    assert [t for t in tokens if t not in rendered.markdown and t not in reported] == []
    assert _reported(rendered)["message", "orphan"] == 2


@pytest.mark.parametrize(
    ("fields", "part", "mark"),
    [
        ({"content": [{"type": "hologram"}]}, "block", '[Not shown: block of type "hologram"]'),
        (
            {"content": [_result({"type": "hologram"})]},
            "tool result item",
            '[Not shown: tool result item of type "hologram"]',
        ),
        (
            {"attachments": [{"file_type": "hologram"}]},
            "attachment",
            '[Not shown: attachment of type "hologram"]',
        ),
        ({"files": [{"file_kind": "hologram"}]}, "file", '[Not shown: file of type "hologram"]'),
    ],
)
def test_anything_unknown_leaves_a_mark_and_is_reported(fields, part, mark):
    rendered = _render({**_msg("m"), **fields})

    assert mark in rendered.markdown
    assert _reported(rendered) == {(part, "hologram"): 1}


def test_an_unknown_file_still_shows_its_name():
    rendered = _render(_msg("m", files=[{"file_kind": "hologram", "file_name": "plan.xyz"}]))

    assert '[Not shown: file of type "hologram" (plan.xyz)]' in rendered.markdown


@pytest.mark.parametrize("kind", [None, 7, ["x"], "secret sentence", "x" * 41, HALF_EMOJI])
def test_a_type_that_is_not_a_plain_name_never_reaches_the_report(kind):
    rendered = _render(_msg("m", ROOT_MESSAGE, {"type": kind}))

    assert _reported(rendered) == {("block", "unknown"): 1}
    assert '[Not shown: block of type "unknown"]' in rendered.markdown


@pytest.mark.parametrize("junk", [None, "junk", 7])
def test_a_part_that_is_not_an_object_leaves_a_mark(junk):
    rendered = _render(
        _msg("m", ROOT_MESSAGE, junk, _result(junk), attachments=[junk], files=[junk])
    )

    assert rendered.markdown.count("[Not shown: ") == 4
    assert sum(rendered.unrendered.values()) == 4


def test_a_part_shared_by_two_threads_is_reported_once():
    rendered = _render(
        _msg("root", ROOT_MESSAGE, {"type": "hologram"}),
        _msg("a", "root", _text("a")),
        _msg("b", "root", _text("b")),
    )

    assert rendered.markdown.count('"hologram"') == 2
    assert _reported(rendered) == {("block", "hologram"): 1}


# --------------------------------------------------------------- nothing else changes


def test_a_chat_with_nothing_new_is_byte_identical():
    """The fixture was written by the renderer as it was before it learned these marks."""
    conv = json.loads((FIXTURES / "healthy_chat.json").read_text(encoding="utf-8"))
    saved = {"img-1": "attachments/healthy-chat/img-1-a.webp"}

    rendered = render_conversation(conv, saved)

    assert rendered.markdown.encode() == (FIXTURES / "healthy_chat.md").read_bytes()
    assert not rendered.unrendered
    assert conversation_to_markdown(conv, saved) == rendered.markdown


@pytest.mark.parametrize("empty", [[], {}, ""])
def test_an_empty_message_leaves_nothing_whatever_its_shape(empty):
    message = {**_msg("a"), "content": empty, "files": empty, "attachments": empty}

    rendered = _render(message)

    assert "**Human**" not in rendered.markdown
    assert not rendered.unrendered


# ------------------------------------------------------------------------- pasted text


def _fenced(markdown: str) -> str:
    """What a CommonMark parser takes as the content of the first code fence."""
    lines = markdown.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("```"))
    fence = re.match("`+", lines[start])[0]
    end = next(
        i
        for i in range(start + 1, len(lines))
        if re.fullmatch(rf" {{0,3}}`{{{len(fence)},}}\s*", lines[i])
    )
    return "\n".join(lines[start + 1 : end])


@pytest.mark.parametrize(
    "paste",
    [
        "one line",
        "# Heading\n\n---\n\n**Claude**\nnot really",
        "```python\nprint(1)\n```",
        "``````\nsix\n``````\n#### Thread 2",
        "ends open\n````",
        "trailing newline\n",
    ],
)
def test_a_paste_is_kept_whole_and_cannot_break_the_page(paste):
    rendered = _render(_msg("m", ROOT_MESSAGE, _text("typed"), attachments=[_paste(paste)]))

    assert _fenced(rendered.markdown) == paste
    assert not rendered.unrendered


def test_a_paste_goes_before_the_typed_text_of_its_own_message():
    rendered = _render(
        _msg("a", ROOT_MESSAGE, _text("first typed")),
        _msg("b", "a", _text("```\nopen fence"), attachments=[_paste("pasted")]),
    )

    assert (
        "**Human**\nfirst typed\n\n**Human**\n[Pasted text]\n```\npasted\n```\n\n```\nopen fence\n"
    ) in rendered.markdown


def test_an_attachment_with_a_name_shows_it():
    rendered = _render(_msg("m", attachments=[_paste("body", name="notes [v1].txt")]))

    assert "[Attachment: notes \\[v1\\].txt]\n```\nbody\n```" in rendered.markdown


def test_an_attached_image_with_text_keeps_both():
    both = {**image("img-1"), "extracted_content": "words in the image"}

    rendered = _render(
        _msg("m", files=[image("img-1")], attachments=[both]), saved={"img-1": "attachments/a.webp"}
    )

    assert "words in the image" in rendered.markdown
    assert rendered.markdown.count("](attachments/a.webp)") == 1


# ------------------------------------------------------------------- tool result items


@pytest.mark.parametrize(
    ("item", "line"),
    [
        ({"title": "Doc", "url": "https://e.com/a"}, "- [Doc](https://e.com/a)"),
        (
            {"title": "Doc", "url": "https://e.com/a", "is_missing": True},
            "- [Doc](https://e.com/a) (missing)",
        ),
        ({"title": "[x]\ny", "url": "http://e.com"}, "- [\\[x\\] y](http://e.com)"),
        ({"title": "Doc", "url": "https://e.com/a (b)"}, "- [Doc](https://e.com/a%20%28b%29)"),
        ({"title": "Doc", "url": "javascript:alert(1)"}, "- Doc: javascript:alert(1)"),
        ({"title": "Doc", "url": None}, "- Doc"),
        ({"title": "", "url": "https://e.com"}, "- [https://e.com](https://e.com)"),
        ({}, "- untitled"),
    ],
)
def test_knowledge_shows_its_title_and_link(item, line):
    rendered = _render(_msg("m", ROOT_MESSAGE, _result({"type": "knowledge", **item})))

    assert f"[Result]\n{line}\n" in rendered.markdown
    assert not rendered.unrendered


def test_a_local_resource_shows_its_name():
    item = {"type": "local_resource", "name": "out.csv", "file_path": "/tmp/out.csv"}
    unnamed = {"type": "local_resource", "file_path": "/tmp/other.csv"}

    rendered = _render(_msg("m", ROOT_MESSAGE, _result(item, unnamed)))

    assert "[File not downloaded: out.csv]\n[File not downloaded: /tmp/other.csv]" in (
        rendered.markdown
    )
    assert not rendered.unrendered


def test_a_tool_image_is_linked_inside_its_result():
    item = {"type": "image", "file_uuid": "img-1", "preview_url": "/api/o/files/img-1/preview"}
    message = _msg("m", ROOT_MESSAGE, _result(_text("made it"), item), _text("after"))

    linked = _render(message, saved={"img-1": "attachments/c/img-1-image.webp"})
    assert "[Result]\nmade it\n![image](attachments/c/img-1-image.webp)\n\nafter" in linked.markdown
    assert "[Image not downloaded: image]" in _render(message).markdown


@pytest.mark.parametrize(
    ("item", "line"),
    [
        ({"type": "knowledge", "title": "Doc", "url": "https://e.com"}, "- [Doc](https://e.com)"),
        ({"type": "local_resource", "name": "out.csv"}, "[File not downloaded: out.csv]"),
        (
            {"type": "image", "file_uuid": "img-1", "preview_url": "/api/o/files/img-1/preview"},
            "![image](attachments/a.webp)",
        ),
    ],
    ids=["knowledge", "local_resource", "image"],
)
def test_an_item_of_a_known_type_shows_its_line_and_its_text(item, line):
    message = _msg("m", ROOT_MESSAGE, _result({**item, "text": "words"}))

    rendered = _render(message, saved={"img-1": "attachments/a.webp"})

    assert f"[Result]\n{line}\nwords\n" in rendered.markdown
    assert not rendered.unrendered


def test_an_item_of_an_unknown_type_with_text_shows_just_the_text():
    rendered = _render(_msg("m", ROOT_MESSAGE, _result({"type": "hologram", "text": "words"})))

    assert "[Result]\nwords\n" in rendered.markdown
    assert not rendered.unrendered


# ---------------------------------------------------------------------------- thinking


def test_thinking_without_text_shows_its_summaries_or_a_mark():
    summarised = {"type": "thinking", "thinking": "", "summaries": [{"summary": "Weighing it"}]}
    empty = {"type": "thinking", "thinking": "", "summaries": []}

    rendered = _render(_msg("m", ROOT_MESSAGE, summarised, empty))

    assert "[Thinking summary]\nWeighing it\n\n[Thinking: no text provided]" in rendered.markdown
    assert not rendered.unrendered


# ---------------------------------------------------- messages no thread leads to


@pytest.mark.parametrize(
    ("messages", "orphans"),
    [
        ([_msg("a"), _msg("b", "gone", _text("<b>"))], 1),
        ([_msg("a", "gone", _text("<a>")), _msg("b", "a", _text("<b>"))], 2),
        ([_msg("a", "b", _text("<a>")), _msg("b", "a", _text("<b>"))], 2),
        ([_msg("a"), _msg("b", "a", _text("<a>")), _msg("b", "a", _text("<b>"))], 1),
        # The thread runs back into its own first uuid, so it is never closed.
        ([_msg("a", ROOT_MESSAGE, _text("<a>")), _msg("a", "a", _text("<b>"))], 2),
        ([_msg("a", None, _text("<a>")), _msg("b", "a", _text("<b>"))], 2),
    ],
    ids=["missing parent", "no root", "cycle", "duplicate uuid", "loop to root", "null parent"],
)
def test_a_message_no_thread_reaches_is_shown_and_reported(messages, orphans):
    rendered = _render(*messages)

    for message in messages:
        for block in message["content"]:
            assert rendered.markdown.count(block["text"]) == 1
    assert ORPHANS in rendered.markdown
    assert _reported(rendered) == {("message", "orphan"): orphans}


@pytest.mark.parametrize(
    ("broken", "kind"),
    [
        ({"content": 7}, "malformed"),
        ({"content": [_text(["not", "text"])]}, "malformed"),
        ({"content": [_text("fine")], "sender": None}, "orphan"),
        ({"content": [_text(HALF_EMOJI)]}, "orphan"),
    ],
)
def test_a_broken_orphan_does_not_fail_a_chat_that_was_fine_without_it(broken, kind):
    rendered = _render(_msg("a", ROOT_MESSAGE, _text("good")), {**_msg("b", "gone"), **broken})

    rendered.markdown.encode("utf-8")
    assert "good" in rendered.markdown
    assert ORPHANS in rendered.markdown
    assert _reported(rendered) == {("message", kind): 1}


@pytest.mark.parametrize("content", ["a string", 7])
def test_a_broken_orphan_still_shows_its_good_parts(content):
    orphan = {
        **_msg("b", "gone", attachments=[_paste("pasted")], files=[image("img-1")]),
        "content": content,
    }

    markdown = _render(_msg("a"), orphan).markdown

    assert "```\npasted\n```\n\n[Not shown: malformed content]\n\n[Image not downloaded" in markdown


# --------------------------------------------------------- messages without content


@pytest.mark.parametrize("content", [{}, {"content": None}], ids=["missing", "null"])
@pytest.mark.parametrize("parent", [ROOT_MESSAGE, "gone"])
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ({"text": "top-level words"}, "top-level words"),
        ({"text": f"half {HALF_EMOJI}"}, r"half \ud83d"),
        ({"text": ""}, "[Not shown: message without content]"),
        ({"text": None}, "[Not shown: message without content]"),
        ({}, "[Not shown: message without content]"),
    ],
)
def test_a_message_without_content_shows_its_text_or_a_mark(text, shown, parent, content):
    message = {"uuid": "m", "sender": "human", "parent_message_uuid": parent, **text, **content}

    rendered = _render(message)

    rendered.markdown.encode("utf-8")
    assert f"**Human**\n{shown}\n" in rendered.markdown
    assert _reported(rendered)["message", "without_content"] == 1


# ------------------------------------------------------------------------- odd text


def test_half_an_emoji_in_the_new_content_is_escaped():
    half = f"half {HALF_EMOJI}"
    rendered = _render(
        _msg(
            "m",
            ROOT_MESSAGE,
            _result({"type": "knowledge", "title": half, "url": f"https://e.com/{HALF_EMOJI}"}),
            _result({"type": "local_resource", "name": half}),
            {"type": "thinking", "thinking": "", "summaries": [{"summary": half}]},
            attachments=[_paste(half, name=half)],
            files=[{"file_kind": "blob", "file_name": half}],
        )
    )

    rendered.markdown.encode("utf-8")
    assert rendered.markdown.count(r"half \ud83d") == 6


def test_an_image_that_is_not_saved_is_marked_when_there_is_no_map():
    """What `project export`, `conversations get` and `migrate` show."""
    conv = {"name": "Chat", "chat_messages": [_msg("m", files=[image("img-1")])]}

    assert "[Image not downloaded: shot.png]" in conversation_to_markdown(conv)

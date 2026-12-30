"""What migrate, push and update send to claude.ai, checked by what it ends up holding."""

import pytest
from curl_cffi.requests.exceptions import HTTPError

from claude_client import ClaudeClient, UploadError, migrate_project
from claude_client.render import conversation_to_markdown

from .fake_claude import FakeClaude, status

TOKEN = "sk-ant-sid01-test"
SOURCE, DEST = "p1", "p2"
MEMORY_DOC = "Project Memory (migrated)"


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        fake.add_project(SOURCE)
        fake.add_project(DEST, "Destination")
        yield fake


@pytest.fixture()
def client(server):
    return ClaudeClient(TOKEN)


def _migrate(client, **options):
    return migrate_project(client, SOURCE, client, DEST, **options)


def _docs(server) -> list[tuple[str, str]]:
    """The destination's docs, as sorted pairs so that two with one name don't hide each other."""
    return sorted((doc["file_name"], doc["content"]) for doc in server.docs[DEST])


def _markdown(server, chat: str) -> str:
    return conversation_to_markdown(server.conversations[chat])


def _add_doc(server, uuid: str, name: str, content: str, created_at: str = "t1") -> None:
    server.add_doc(SOURCE, uuid, name, content=content, created_at=created_at)


def _add_chat(server, uuid: str, title: str | None, created_at: str = "t1") -> None:
    server.add_chat(uuid, title, f"words of {uuid}", project=SOURCE, created_at=created_at)


def _list_backwards(server) -> None:
    server.docs[SOURCE].reverse()
    server.conversations = dict(reversed(server.conversations.items()))


# --------------------------------------------------------------- what is sent


def test_migrate_copies_the_docs_description_instructions_and_memory(server, client):
    server.projects[SOURCE].update(description="what it is", prompt_template="how to behave")
    server.memories[SOURCE] = "what it remembers"
    _add_doc(server, "d1", "notes.md", "first text")
    _add_doc(server, "d2", "other.md", "second text")

    result = _migrate(client)

    assert _docs(server) == [
        (MEMORY_DOC, "what it remembers"),
        ("notes.md", "first text"),
        ("other.md", "second text"),
    ]
    assert server.projects[DEST]["description"] == "what it is"
    assert server.projects[DEST]["prompt_template"] == "how to behave"
    assert result == {"docs": 2, "conversations": 0, "memory": 1}
    assert result.not_saved == []


@pytest.mark.parametrize("empty", ["", None])
def test_migrate_leaves_the_project_alone_if_there_is_nothing_to_copy(server, client, empty):
    """The API refuses a PUT that changes nothing, and an empty description is normal."""
    server.projects[SOURCE].update(description=empty, prompt_template=empty)
    server.projects[DEST].update(description="mine", prompt_template="also mine")

    result = _migrate(client)

    assert server.projects[DEST]["description"] == "mine"
    assert server.projects[DEST]["prompt_template"] == "also mine"
    assert result.not_saved == []


@pytest.mark.parametrize(
    ("key", "name", "other"),
    [
        ("description", "description", "prompt_template"),
        ("prompt_template", "instructions", "description"),
    ],
)
def test_migrate_names_a_description_or_instructions_it_did_not_get(
    server, client, key, name, other
):
    server.projects[SOURCE][other] = "kept"
    del server.projects[SOURCE][key]
    server.projects[DEST][key] = "mine"

    result = _migrate(client)

    assert [str(item) for item in result.not_saved] == [
        f"project {name} [{SOURCE}]: content missing"
    ]
    assert server.projects[DEST][key] == "mine"
    assert server.projects[DEST][other] == "kept"


def test_push_sends_the_files_name_and_content(server, client, tmp_path):
    path = tmp_path / "notes.md"
    path.write_text("año\n", encoding="utf-8")

    client.docs.push(DEST, path)

    assert _docs(server) == [("notes.md", "año\n")]


def test_push_sends_windows_line_endings_as_they_are(server, client, tmp_path):
    path = tmp_path / "notes.md"
    path.write_bytes(b"one\r\ntwo\r\n")

    client.docs.push(DEST, path)

    assert _docs(server) == [("notes.md", "one\r\ntwo\r\n")]


def test_update_sends_the_name_description_and_instructions(server, client):
    client.projects.update(DEST, name="New", description="what", instructions="how")

    project = server.projects[DEST]
    assert project["name"] == "New"
    assert project["description"] == "what"
    assert project["prompt_template"] == "how"


# ------------------------------------------------------------- bytes not UTF-8


def test_push_refuses_a_file_that_is_not_utf8(server, client, tmp_path):
    server.add_doc(DEST, "good", "latin.md", content="año")
    path = tmp_path / "latin.md"
    path.write_bytes("año".encode("latin-1"))

    with pytest.raises(UploadError, match=r"latin\.md.*UTF-8"):
        client.docs.push(DEST, path)

    assert server.requested == []
    assert _docs(server) == [("latin.md", "año")]


def test_push_many_goes_on_after_a_file_that_is_not_utf8(server, client, tmp_path):
    bad, good = tmp_path / "bad.md", tmp_path / "good.md"
    bad.write_bytes("año".encode("latin-1"))
    good.write_bytes(b"fine")

    results = client.docs.push_many(DEST, [bad, good])

    assert results == {"bad.md": False, "good.md": True}
    assert _docs(server) == [("good.md", "fine")]


# ------------------------------------------------------------ one name, twice


@pytest.mark.parametrize("untitled", ["", None], ids=["empty", "null"])
def test_migrate_keeps_every_item_that_shares_a_name(server, client, untitled):
    # The newer one of each pair is listed first: the order of a listing must not decide.
    _add_doc(server, "d2", "notes.md", "newer doc", "t2")
    _add_doc(server, "d1", "notes.md", "older doc", "t1")
    _add_chat(server, "c2", "Fix main.py", "t2")
    _add_chat(server, "c1", "Fix main.py", "t1")
    _add_chat(server, "c4", untitled, "t4")
    _add_chat(server, "c3", untitled, "t3")
    expected = sorted(
        [
            ("notes.md", "older doc"),
            ("notes-d2.md", "newer doc"),
            ("Conversation - Fix main.py", _markdown(server, "c1")),
            ("Conversation - Fix main.py-c2", _markdown(server, "c2")),
            ("Conversation - Untitled", _markdown(server, "c3")),
            ("Conversation - Untitled-c4", _markdown(server, "c4")),
        ]
    )

    result = _migrate(client)

    assert _docs(server) == expected
    assert result == {"docs": 2, "conversations": 4, "memory": 0}

    _list_backwards(server)
    _migrate(client)

    assert _docs(server) == expected


def test_a_second_run_finds_the_names_claude_trimmed(server, client):
    server.trims_names = True
    _add_chat(server, "c1", "Plan ", "t1")
    _add_chat(server, "c2", "Plan ", "t2")
    expected = sorted(
        [
            ("Conversation - Plan", _markdown(server, "c1")),
            ("Conversation - Plan -c2", _markdown(server, "c2")),
        ]
    )

    _migrate(client)
    _migrate(client)

    assert _docs(server) == expected


# ------------------------------------------------------------- untitled chats


@pytest.mark.parametrize("untitled", ["", None], ids=["empty", "null"])
def test_migrate_calls_an_untitled_chat_untitled(server, client, untitled):
    _add_chat(server, "c1", untitled)
    expected = [("Conversation - Untitled", _markdown(server, "c1"))]

    _migrate(client)

    assert _docs(server) == expected

    _migrate(client)

    assert _docs(server) == expected


def test_untitled_chats_and_one_titled_untitled_each_get_a_doc(server, client):
    _add_chat(server, "c1", None, "t1")
    _add_chat(server, "c2", "", "t2")
    _add_chat(server, "c3", "Untitled", "t3")
    expected = sorted(
        [
            ("Conversation - Untitled", _markdown(server, "c1")),
            ("Conversation - Untitled-c2", _markdown(server, "c2")),
            ("Conversation - Untitled-c3", _markdown(server, "c3")),
        ]
    )

    _migrate(client)
    _migrate(client)

    assert _docs(server) == expected


# The names an earlier version gave untitled chats: "None" for a null title, nothing for an empty
# one, with the uuid for the second of two, and without the last space if claude.ai trimmed it.
@pytest.mark.parametrize(
    ("untitled", "old_names", "trims"),
    [
        (None, ["Conversation - None"], False),
        ("", ["Conversation - "], False),
        ("", ["Conversation -"], True),
        (None, ["Conversation - None", "Conversation - None-c2"], False),
        ("", ["Conversation - ", "Conversation - -c2"], False),
        ("", ["Conversation -", "Conversation - -c2"], True),
    ],
    ids=["null", "empty", "empty-trimmed", "two-null", "two-empty", "two-empty-trimmed"],
)
def test_migrate_replaces_the_copy_an_earlier_version_left(
    server, client, untitled, old_names, trims
):
    server.trims_names = trims
    expected = []
    for number, old_name in enumerate(old_names, start=1):
        _add_chat(server, f"c{number}", untitled, f"t{number}")
        server.add_doc(DEST, f"old-{number}", old_name, content="as it was")
        expected.append((old_name, _markdown(server, f"c{number}")))

    _migrate(client)

    assert _docs(server) == sorted(expected)

    _migrate(client)

    assert _docs(server) == sorted(expected)


def test_an_untitled_chat_keeps_its_old_doc_even_if_another_has_the_new_name(server, client):
    _add_chat(server, "c1", None)
    server.add_doc(DEST, "old", "Conversation - None", content="as it was")
    server.add_doc(DEST, "other", "Conversation - Untitled", content="left alone")
    expected = [
        ("Conversation - None", _markdown(server, "c1")),
        ("Conversation - Untitled", "left alone"),
    ]

    _migrate(client)

    assert _docs(server) == expected


def _migrated_before_with_one_titled_untitled(server, untitled: str | None) -> None:
    """An older untitled chat and a newer one titled "Untitled", as an earlier version left them."""
    old_name = "Conversation - None" if untitled is None else "Conversation - "
    _add_chat(server, "c1", untitled, "t1")
    _add_chat(server, "c2", "Untitled", "t2")
    server.add_doc(DEST, "old-1", old_name, content="c1 as it was")
    server.add_doc(DEST, "old-2", "Conversation - Untitled", content="c2 as it was")


@pytest.mark.parametrize("untitled", ["", None], ids=["empty", "null"])
def test_migrate_leaves_a_chat_titled_untitled_its_old_doc(server, client, untitled):
    _migrated_before_with_one_titled_untitled(server, untitled)
    old_name = "Conversation - None" if untitled is None else "Conversation - "
    expected = [
        (old_name, _markdown(server, "c1")),
        ("Conversation - Untitled", _markdown(server, "c2")),
    ]

    _migrate(client)

    assert _docs(server) == expected

    _migrate(client)

    assert _docs(server) == expected


@pytest.mark.parametrize("failing_run", [1, 2])
def test_the_copy_of_a_chat_titled_untitled_survives_its_failed_download(
    server, client, failing_run
):
    _migrated_before_with_one_titled_untitled(server, None)
    for _ in range(failing_run - 1):
        _migrate(client)
    before = dict(_docs(server))["Conversation - Untitled"]
    server.faults["chat_conversations/c2"] = status(500)

    result = _migrate(client)

    assert [item.id for item in result.not_saved] == ["c2"]
    assert _docs(server) == [
        ("Conversation - None", _markdown(server, "c1")),
        ("Conversation - Untitled", before),
    ]


@pytest.mark.parametrize("untitled_is_older", [True, False], ids=["older", "newer"])
def test_migrate_tells_an_untitled_chat_from_one_titled_none(server, client, untitled_is_older):
    _add_chat(server, "c1", None if untitled_is_older else "None", "t1")
    _add_chat(server, "c2", "None" if untitled_is_older else None, "t2")
    untitled, named = ("c1", "c2") if untitled_is_older else ("c2", "c1")
    expected = sorted(
        [
            ("Conversation - None", _markdown(server, named)),
            ("Conversation - Untitled", _markdown(server, untitled)),
        ]
    )

    _migrate(client)
    _migrate(client)

    assert _docs(server) == expected


@pytest.mark.parametrize("untitled_is_older", [True, False], ids=["older", "newer"])
def test_migrate_keeps_apart_the_old_copies_of_an_untitled_chat_and_one_titled_none(
    server, client, untitled_is_older
):
    _add_chat(server, "c1", None if untitled_is_older else "None", "t1")
    _add_chat(server, "c2", "None" if untitled_is_older else None, "t2")
    server.add_doc(DEST, "old-1", "Conversation - None", content="as it was")
    server.add_doc(DEST, "old-2", "Conversation - None-c2", content="as it was")
    expected = sorted(
        [
            ("Conversation - None", _markdown(server, "c1")),
            ("Conversation - None-c2", _markdown(server, "c2")),
        ]
    )

    _migrate(client)
    _migrate(client)

    assert _docs(server) == expected


def test_an_untitled_chat_does_not_take_the_doc_of_one_titled_none(server, client):
    _add_chat(server, "c2", "None", "t2")
    _migrate(client)
    _add_chat(server, "c1", None, "t1")
    expected = sorted(
        [
            ("Conversation - None", _markdown(server, "c2")),
            ("Conversation - Untitled", _markdown(server, "c1")),
        ]
    )

    _migrate(client)

    assert _docs(server) == expected


def test_a_clash_that_appears_leaves_the_older_item_its_doc(server, client):
    _add_chat(server, "c1", "Plan", "t1")
    _migrate(client)
    _add_chat(server, "c2", "Plan", "t2")

    _migrate(client)

    assert _docs(server) == [
        ("Conversation - Plan", _markdown(server, "c1")),
        ("Conversation - Plan-c2", _markdown(server, "c2")),
    ]


def test_a_clash_that_disappears_keeps_the_uuid_name(server, client):
    _add_doc(server, "d1", "notes.md", "older", "t1")
    _add_doc(server, "d2", "notes.md", "newer", "t2")
    _migrate(client)
    del server.docs[SOURCE][0]
    server.docs[SOURCE][0]["content"] = "newer, edited"

    _migrate(client)

    assert _docs(server) == [("notes-d2.md", "newer, edited"), ("notes.md", "older")]


def test_two_docs_with_the_name_at_the_destination_are_left_alone(server, client):
    server.add_doc(DEST, "theirs-1", "notes.md", content="theirs, one")
    server.add_doc(DEST, "theirs-2", "notes.md", content="theirs, two")
    _add_doc(server, "d1", "notes.md", "mine")
    expected = [
        ("notes-d1.md", "mine"),
        ("notes.md", "theirs, one"),
        ("notes.md", "theirs, two"),
    ]

    _migrate(client)
    _migrate(client)

    assert _docs(server) == expected


def test_a_replacement_cut_off_before_the_delete_leaves_both_copies_alone(server, client):
    """A new doc is created before the old one is deleted, so this leaves two with one name."""
    _add_doc(server, "d1", "notes.md", "first")
    _migrate(client)
    server.docs[SOURCE][0]["content"] = "edited"
    delete = f"/projects/{DEST}/docs/"  # only a delete asks for one doc of the destination
    server.faults[delete] = status(500)
    with pytest.raises(HTTPError):
        _migrate(client)
    del server.faults[delete]
    both = list(server.docs[DEST])

    _migrate(client)
    _migrate(client)

    assert server.docs[DEST][:2] == both
    assert _docs(server) == [
        ("notes-d1.md", "edited"),
        ("notes.md", "edited"),
        ("notes.md", "first"),
    ]


def test_an_item_that_fails_to_download_still_holds_its_name(server, client):
    _add_chat(server, "c1", "Plan", "t1")
    _add_chat(server, "c2", "Plan", "t2")
    server.add_doc(SOURCE, "d1", "notes.md", content="older", created_at="t1")
    _add_doc(server, "d2", "notes.md", "newer", "t2")
    expected = sorted(
        [
            ("Conversation - Plan", _markdown(server, "c1")),
            ("Conversation - Plan-c2", _markdown(server, "c2")),
            ("notes.md", "older"),
            ("notes-d2.md", "newer"),
        ]
    )
    _migrate(client)
    server.faults["/c1?"] = status(500)
    del server.docs[SOURCE][0]["content"]

    result = _migrate(client)

    assert _docs(server) == expected
    assert len(result.not_saved) == 2


def test_a_doc_and_a_chat_with_one_name_both_arrive(server, client):
    _add_doc(server, "d1", "Conversation - Plan", "a doc", "t2")
    _add_chat(server, "c1", "Plan", "t1")

    _migrate(client)

    assert _docs(server) == [
        ("Conversation - Plan", "a doc"),
        ("Conversation - Plan-c1", _markdown(server, "c1")),
    ]


def test_a_doc_and_the_memory_with_one_name_both_arrive(server, client):
    _add_doc(server, "d1", MEMORY_DOC, "an older copy")
    server.memories[SOURCE] = "the memory"

    _migrate(client)

    assert _docs(server) == [
        (MEMORY_DOC, "an older copy"),
        (f"{MEMORY_DOC}-{SOURCE}", "the memory"),
    ]


def test_a_doc_already_named_like_a_uuid_name_keeps_its_own_text(server, client):
    """What migrating back and forth leaves: a doc called like another one's uuid name."""
    _add_doc(server, "d1", "notes.md", "first", "t1")
    _add_doc(server, "d2", "notes.md", "second", "t2")
    _add_doc(server, "d3", "notes-d2.md", "third", "t0")  # older than both
    expected = [("notes-d2-d3.md", "third"), ("notes-d2.md", "second"), ("notes.md", "first")]

    _migrate(client)
    _migrate(client)

    assert _docs(server) == expected

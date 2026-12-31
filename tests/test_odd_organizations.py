"""An organization that looks different one day must not cost its backup.

`HOME` is always fine and `ODD` is the one that changes. A pull runs once with both fine, and
then again with `ODD` changed.
"""

import json
import logging
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_client import ClaudeClient, NotFoundError, _manifest, cli
from claude_client._org_record import RECORD_NAME

from .fake_claude import ABSENT, FakeClaude, FakeResponse, image, status

HOME, ODD = "org-1", "org-2"
NEVER_CHAT = "org-api"

UNREADABLE = {"missing": ABSENT, "null": None, "text": "chat", "object": {"chat": True}}
WITHOUT_CHAT = {"renamed": ["chat_v2"], "empty": [], "not names": [{"name": "chat"}]}
ODD_VALUES = [
    *(pytest.param(value, "malformed (capabilities)", id=k) for k, value in UNREADABLE.items()),
    *(pytest.param(value, "listing gone (no chat)", id=k) for k, value in WITHOUT_CHAT.items()),
]
ONE_OF_EACH = [
    pytest.param(ABSENT, id="missing"),
    pytest.param(["chat_v2"], id="renamed"),
]


@pytest.fixture()
def server():
    with FakeClaude().serve() as fake:
        fake.orgs = [HOME, ODD]
        fake.memory[ODD] = {}
        yield fake


class Projects:
    """`pull_all`: an item is a project with a doc."""

    @staticmethod
    def add(server: FakeClaude, uuid: str, org: str) -> None:
        server.add_project(uuid, uuid, org=org)
        server.add_doc(uuid, f"doc-{uuid}", "notes.md", content=f"words of {uuid}")

    @staticmethod
    def remove(server: FakeClaude, uuid: str) -> None:
        del server.projects[uuid]

    @staticmethod
    def pull(out: Path, **options: bool):
        # A new client every time: it caches the organizations.
        return ClaudeClient("synthetic-token").projects.pull_all(out, **options)

    @staticmethod
    def on_disk(out: Path) -> set[str]:
        return {path.parent.parent.name for path in out.glob("*/docs/notes.md")}


class Standalone:
    """`pull_standalone`: an item is a chat outside of any project."""

    @staticmethod
    def add(server: FakeClaude, uuid: str, org: str) -> None:
        server.add_chat(uuid, "chat", org=org)

    @staticmethod
    def remove(server: FakeClaude, uuid: str) -> None:
        del server.conversations[uuid]

    @staticmethod
    def pull(out: Path, **options: bool):
        return ClaudeClient("synthetic-token").conversations.pull_standalone(out, **options)

    @staticmethod
    def on_disk(out: Path) -> set[str]:
        return {path.stem.removeprefix("chat-") for path in out.glob("*.md")}


@pytest.fixture(params=[Projects, Standalone], ids=["pull_all", "pull_standalone"])
def items(request):
    """The two pulls that keep several organizations in one folder."""
    return request.param


@pytest.fixture()
def mirror(server, items, tmp_path) -> Path:
    """A backup made while both organizations were fine, with two items of each."""
    for uuid, org in (("h1", HOME), ("h2", HOME), ("o1", ODD), ("o2", ODD)):
        items.add(server, uuid, org)
    items.pull(tmp_path, prune=True)
    assert items.on_disk(tmp_path) == {"h1", "h2", "o1", "o2"}
    return tmp_path


def _everything(directory: Path) -> dict[str, bytes]:
    return {str(path): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _reported(result) -> list[str]:
    return [str(item) for item in result.not_saved]


def _warnings(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def _record(directory: Path) -> dict[str, list[str]]:
    return json.loads((directory / RECORD_NAME).read_text())


# ------------------------------------------------------------- the odd organization is kept


@pytest.mark.parametrize(("capabilities", "reason"), ODD_VALUES)
def test_an_odd_organization_is_kept_and_reported_while_the_rest_is_pulled_and_pruned(
    server, items, mirror, capabilities, reason
):
    server.capabilities[ODD] = capabilities
    items.add(server, "h3", HOME)
    items.remove(server, "h1")

    result = items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h2", "h3", "o1", "o2"}
    assert _reported(result) == [f"organization {ODD}: {reason}"]


@pytest.mark.parametrize(("capabilities", "reason"), ODD_VALUES)
def test_an_odd_organization_is_reported_every_night_with_or_without_prune(
    server, items, mirror, capabilities, reason
):
    server.capabilities[ODD] = capabilities

    nights = [items.pull(mirror, prune=prune) for prune in (True, False, True)]

    assert [_reported(night) for night in nights] == [[f"organization {ODD}: {reason}"]] * 3
    assert items.on_disk(mirror) == {"h1", "h2", "o1", "o2"}


@pytest.mark.parametrize("capabilities", ONE_OF_EACH)
def test_what_was_deleted_meanwhile_goes_once_the_organization_looks_normal_again(
    server, items, mirror, capabilities
):
    server.capabilities[ODD] = capabilities
    items.remove(server, "o1")
    items.pull(mirror, prune=True)
    assert "o1" in items.on_disk(mirror)
    del server.capabilities[ODD]

    result = items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h1", "h2", "o2"}
    assert _reported(result) == []


@pytest.mark.parametrize("capabilities", ONE_OF_EACH)
def test_an_odd_organization_is_not_asked_for_anything(server, items, mirror, capabilities):
    server.capabilities[ODD] = capabilities
    server.requested.clear()

    items.pull(mirror, prune=True)

    assert any(f"/{HOME}/" in url for url in server.requested)
    assert not [url for url in server.requested if f"/{ODD}/" in url]


@pytest.mark.parametrize("capabilities", ONE_OF_EACH)
def test_the_images_of_an_odd_organization_stay_though_its_chat_was_deleted_by_hand(
    server, tmp_path, capabilities
):
    server.add_chat("h1", "chat", org=HOME)
    server.add_chat("o1", "chat", org=ODD, files=[image("f1")])
    Standalone.pull(tmp_path)
    (tmp_path / "chat-o1.md").unlink()
    server.capabilities[ODD] = capabilities

    Standalone.pull(tmp_path, prune=True)

    assert len(list((tmp_path / "attachments" / "o1").iterdir())) == 1


def test_an_odd_organization_without_items_here_is_reported_too(server, items, tmp_path):
    """The nightly backup only reads the standalone report, so it can't depend on having chats."""
    items.add(server, "h1", HOME)
    items.pull(tmp_path)
    server.capabilities[ODD] = ["chat_v2"]

    nights = [items.pull(tmp_path, prune=True) for _ in range(2)]

    assert [_reported(night) for night in nights] == [
        [f"organization {ODD}: listing gone (no chat)"]
    ] * 2


# ------------------------------------------------------------- pruning is not off for good


def test_an_organization_that_never_had_chat_is_silent_and_does_not_stop_pruning(
    server, items, tmp_path
):
    """Even if it refuses everything, since it's never asked."""
    server.orgs.append(NEVER_CHAT)
    server.capabilities[NEVER_CHAT] = ["api"]
    server.faults[f"/{NEVER_CHAT}/"] = status(403)
    for uuid in ("h1", "h2"):
        items.add(server, uuid, HOME)
    items.pull(tmp_path, prune=True)
    items.remove(server, "h1")

    result = items.pull(tmp_path, prune=True)

    assert items.on_disk(tmp_path) == {"h2"}
    assert _reported(result) == []
    assert NEVER_CHAT not in _record(tmp_path)


def test_an_organization_no_longer_on_the_account_is_deleted(server, items, mirror):
    server.orgs.remove(ODD)

    result = items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h1", "h2"}
    assert _reported(result) == []


def test_an_organization_that_left_without_prune_is_still_known_when_it_comes_back_odd(
    server, items, mirror
):
    server.orgs.remove(ODD)
    items.pull(mirror)
    server.orgs.append(ODD)
    server.capabilities[ODD] = ["chat_v2"]

    result = items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h1", "h2", "o1", "o2"}
    assert _reported(result) == [f"organization {ODD}: listing gone (no chat)"]


def test_an_item_that_moved_belongs_to_the_organization_that_listed_it_last(server, items, mirror):
    """Then "h1" is kept while its new one is odd, and "o1" isn't, though its old one is."""
    listed = server.projects if items is Projects else server.conversations
    listed["h1"]["org"], listed["o1"]["org"] = ODD, HOME
    items.pull(mirror)
    server.capabilities[ODD] = ["chat_v2"]
    items.remove(server, "o1")

    items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h1", "h2", "o2"}


# -------------------------------------------------------- mirrors without a usable record


DAMAGED = {
    "cut": b'{"org-1": ["h',
    "not UTF-8": b"\xff\xfe",
    "a list": b"[]",
    "ids not in a list": b'{"org-1": "h1"}',
    "ids that are not text": b'{"org-1": [["h1"]], "org-2": ["o1", "o2"]}',
}


@pytest.mark.parametrize("record", [None, *DAMAGED.values()], ids=["no record", *DAMAGED])
@pytest.mark.parametrize("capabilities", ONE_OF_EACH)
def test_without_a_record_nothing_that_may_be_the_odd_ones_is_deleted(
    server, items, mirror, caplog, capabilities, record
):
    (mirror / RECORD_NAME).unlink()
    if record is not None:
        (mirror / RECORD_NAME).write_bytes(record)
    server.capabilities[ODD] = capabilities
    items.remove(server, "h1")

    for _night in range(2):
        items.pull(mirror, prune=True)

    # Nothing says that "h1" was from the healthy one, so it's kept too.
    assert items.on_disk(mirror) == {"h1", "h2", "o1", "o2"}
    assert "3 item(s)" in _warnings(caplog)
    assert _record(mirror)[HOME] == ["h2"]


def test_without_a_record_and_with_every_organization_fine_pruning_is_as_before(
    server, items, mirror
):
    (mirror / RECORD_NAME).unlink()
    items.remove(server, "h1")
    items.remove(server, "o1")

    items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h2", "o2"}


def test_without_prune_nothing_is_said_about_items_of_unknown_origin(server, items, mirror, caplog):
    (mirror / RECORD_NAME).unlink()
    server.capabilities[ODD] = ["chat_v2"]

    items.pull(mirror)

    assert "Keeping" not in _warnings(caplog)


def test_deleting_the_record_is_the_way_to_forget_an_organization_that_lost_chat(
    server, items, mirror
):
    server.capabilities[ODD] = ["chat_v2"]
    (mirror / RECORD_NAME).unlink()

    result = items.pull(mirror, prune=True)

    assert _reported(result) == []
    assert items.on_disk(mirror) == {"h1", "h2", "o1", "o2"}


def test_a_run_cut_off_before_saving_the_manifest_leaves_an_odd_organization_alone(
    server, items, mirror
):
    """The record is saved first, so it knows at least what the manifest knows."""
    items.add(server, "o3", ODD)
    save = _manifest.save

    def cut_off(directory: Path, entries: dict) -> None:
        if directory == mirror:  # each project saves manifests of its own
            raise KeyboardInterrupt
        save(directory, entries)

    with patch.object(_manifest, "save", cut_off), pytest.raises(KeyboardInterrupt):
        items.pull(mirror, prune=True)
    assert "o3" in _record(mirror)[ODD]
    assert "o3" not in _manifest.load(mirror)
    server.capabilities[ODD] = ["chat_v2"]

    result = items.pull(mirror, prune=True)

    assert items.on_disk(mirror) == {"h1", "h2", "o1", "o2", "o3"}
    assert _reported(result) == [f"organization {ODD}: listing gone (no chat)"]


# --------------------------------------------------------------- no healthy organization


@pytest.mark.parametrize("capabilities", ONE_OF_EACH)
def test_with_only_odd_organizations_a_backup_is_left_alone(server, items, mirror, capabilities):
    server.capabilities = {HOME: capabilities, ODD: capabilities}
    before = _everything(mirror)

    with pytest.raises(NotFoundError, match="organization"):
        items.pull(mirror, prune=True)

    assert _everything(mirror) == before


def test_with_only_unreadable_organizations_a_new_folder_reports_them(server, items, tmp_path):
    server.capabilities = {HOME: ABSENT, ODD: ABSENT}

    result = items.pull(tmp_path / "new")

    assert _reported(result) == [
        f"organization {HOME}: malformed (capabilities)",
        f"organization {ODD}: malformed (capabilities)",
    ]
    assert not (tmp_path / "new").exists()


def test_the_only_organization_losing_chat_is_reported_over_a_pull_that_found_nothing(
    server, items, tmp_path
):
    server.orgs = [HOME]
    items.pull(tmp_path)
    server.capabilities[HOME] = ["chat_v2"]

    result = items.pull(tmp_path, prune=True)

    assert _reported(result) == [f"organization {HOME}: listing gone (no chat)"]


# ----------------------------------------------------------------- what a normal run costs


def test_a_normal_run_asks_for_the_organizations_once_and_changes_no_file(server, items, mirror):
    before = _everything(mirror)
    server.requested.clear()

    items.pull(mirror, prune=True)

    assert [url for url in server.requested if url.endswith("/organizations")] == [
        "https://claude.ai/api/organizations"
    ]
    assert _everything(mirror) == before
    assert _record(mirror) == {HOME: ["h1", "h2"], ODD: ["o1", "o2"]}


def test_the_manifest_gets_no_new_fields(items, mirror):
    """An older client would read it as corrupt."""
    known = {"filename", "updated_at", "attachments", "render_version"}
    entries = json.loads((mirror / _manifest.MANIFEST_NAME).read_text())

    assert set(entries) == {"h1", "h2", "o1", "o2"}
    assert {field for entry in entries.values() for field in entry} <= known


def test_a_pruned_item_leaves_the_record_by_the_next_run(server, items, mirror):
    items.remove(server, "o1")

    for _night in range(2):
        items.pull(mirror, prune=True)

    assert _record(mirror) == {HOME: ["h1", "h2"], ODD: ["o2"]}


# ------------------------------------------------------------------------------- memory


@pytest.fixture()
def memory_mirror(server, tmp_path) -> Path:
    server.memory = {org: {"/profile.md": ("v1", f"words of {org}")} for org in (HOME, ODD)}
    ClaudeClient("synthetic-token").memory.pull(tmp_path, prune=True)
    return tmp_path


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize(("capabilities", "reason"), ODD_VALUES)
def test_the_memory_of_an_odd_organization_is_kept_and_reported(
    server, memory_mirror, capabilities, reason, prune
):
    server.capabilities[ODD] = capabilities
    server.memory[HOME] = {"/new.md": ("v1", "new words")}
    before = _everything(memory_mirror / ODD)

    result = ClaudeClient("synthetic-token").memory.pull(memory_mirror, prune=prune)

    assert _reported(result) == [f"organization {ODD}: {reason}"]
    assert _everything(memory_mirror / ODD) == before
    assert (memory_mirror / HOME / "new.md").read_text() == "new words"
    assert (memory_mirror / HOME / "profile.md").exists() is not prune


def test_a_damaged_memory_manifest_of_an_odd_organization_is_reported_and_left_alone(
    server, memory_mirror
):
    (memory_mirror / ODD / _manifest.MANIFEST_NAME).write_text("not json")
    server.capabilities[ODD] = ["chat_v2"]
    before = _everything(memory_mirror / ODD)

    result = ClaudeClient("synthetic-token").memory.pull(memory_mirror, prune=True)

    assert _reported(result) == [f"organization {ODD}: listing gone (no chat)"]
    assert _everything(memory_mirror / ODD) == before


def test_an_organization_without_chat_or_memory_here_is_silent(server, tmp_path):
    server.orgs.append(NEVER_CHAT)
    server.capabilities[NEVER_CHAT] = ["api"]

    assert _reported(ClaudeClient("synthetic-token").memory.pull(tmp_path)) == []


def test_deleting_its_memory_folder_is_the_way_to_forget_an_organization(server, memory_mirror):
    server.capabilities[ODD] = ["chat_v2"]
    shutil.rmtree(memory_mirror / ODD)

    assert _reported(ClaudeClient("synthetic-token").memory.pull(memory_mirror)) == []


# -------------------------------------------- a list of organizations that can't be read


# After a healthy entry, so that a check of the first one only would miss them.
NOT_OBJECTS = [
    pytest.param([{"uuid": HOME, "capabilities": ["chat"]}, entry], id=f"an entry that is {name}")
    for name, entry in (("text", "x"), ("null", None), ("a list", ["a"]))
]


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({}, id="object"),
        pytest.param(None, id="null"),
        pytest.param("", id="text"),
        pytest.param([{"name": "no id", "capabilities": ["chat"]}], id="an entry without an id"),
        *NOT_OBJECTS,
    ],
)
def test_organizations_that_cannot_be_read_stop_the_pull_and_delete_nothing(
    server, items, mirror, answer
):
    before = _everything(mirror)
    server.faults["/organizations"] = FakeResponse.of(answer)

    with pytest.raises(ValueError, match=r"claude\.ai (sent|listed)"):
        items.pull(mirror, prune=True)

    assert _everything(mirror) == before


def test_listing_projects_warns_about_an_unreadable_organization(server, caplog):
    server.add_project("h1", org=HOME)
    server.capabilities[ODD] = ABSENT

    projects = ClaudeClient("synthetic-token").projects.list()

    assert [project["uuid"] for _, project in projects] == ["h1"]
    assert ODD in _warnings(caplog)


ASKS_FOR_THE_ORGANIZATIONS = {
    "orgs.list": lambda client: client.orgs.list(),
    "chat_capable_ids": lambda client: client.orgs.chat_capable_ids(),
    "unreadable_ids": lambda client: client.orgs.unreadable_ids(),
    "org_id": lambda client: client.org_id,
    "find_org": lambda client: client.projects.find_org("h1"),
}


@pytest.mark.parametrize("ask", ASKS_FOR_THE_ORGANIZATIONS.values(), ids=ASKS_FOR_THE_ORGANIZATIONS)
@pytest.mark.parametrize("answer", NOT_OBJECTS)
def test_an_entry_that_is_not_an_object_is_refused_like_any_unreadable_answer(server, ask, answer):
    server.faults["/organizations"] = FakeResponse.of(answer)

    with pytest.raises(ValueError, match="one isn't an object"):
        ask(ClaudeClient("synthetic-token"))


@pytest.mark.parametrize("capabilities", UNREADABLE.values(), ids=UNREADABLE)
def test_unreadable_ids_names_the_organization_that_could_not_be_read(server, capabilities):
    server.capabilities[ODD] = capabilities
    client = ClaudeClient("synthetic-token")

    assert client.orgs.chat_capable_ids() == [HOME]
    assert client.orgs.unreadable_ids() == [ODD]
    assert server.requested == ["https://claude.ai/api/organizations"]


@pytest.mark.parametrize("capabilities", WITHOUT_CHAT.values(), ids=WITHOUT_CHAT)
def test_an_organization_without_chat_is_not_unreadable(server, capabilities):
    server.capabilities[ODD] = capabilities

    assert ClaudeClient("synthetic-token").orgs.unreadable_ids() == []


def test_org_id_names_the_organization_that_could_not_be_read(server):
    server.orgs = [ODD]
    server.capabilities[ODD] = ABSENT

    with pytest.raises(ValueError, match=f"couldn't be read: {ODD}"):
        _ = ClaudeClient("synthetic-token").org_id


def test_org_id_says_as_before_that_an_account_has_no_chats(server):
    server.capabilities = {HOME: ["api"], ODD: []}

    with pytest.raises(ValueError, match="capabilities") as error:
        _ = ClaudeClient("synthetic-token").org_id

    assert str(error.value) == "No org found with 'chat' or 'claude_pro' capabilities."


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        pytest.param([{"uuid": ODD}], f"couldn't be read: {ODD}", id="unreadable"),
        pytest.param(
            [{"uuid": HOME, "capabilities": ["chat"]}, "x"],
            "one isn't an object",
            id="not an object",
        ),
        pytest.param({}, "the organizations, but not as a list", id="not a list"),
    ],
)
def test_push_many_raises_rather_than_blame_each_file_for_the_organizations(
    server, tmp_path, answer, problem
):
    server.faults["/organizations"] = FakeResponse.of(answer)
    (tmp_path / "notes.md").write_text("words")

    with pytest.raises(ValueError, match=problem):
        ClaudeClient("synthetic-token").docs.push_many("h1", [tmp_path / "notes.md"])


def test_over_a_backup_the_error_names_the_organization_that_could_not_be_read(
    server, items, mirror
):
    server.capabilities = {HOME: ["api"], ODD: ABSENT}

    with pytest.raises(NotFoundError) as error:
        items.pull(mirror, prune=True)

    # claude-web-backup looks for the first words.
    assert "no organization with chats" in str(error.value)
    assert f"couldn't read: {ODD}" in str(error.value)


# ---------------------------------------------------------------------------------- CLI


@pytest.mark.parametrize("command", ["pull", "pull-conversations", "pull-memory"])
def test_the_commands_name_the_odd_organization_and_exit_1(
    server, tmp_path, monkeypatch, capsys, command
):
    server.capabilities[ODD] = ABSENT
    monkeypatch.setenv("CLAUDE_SESSION_TOKEN", "synthetic-token")
    monkeypatch.setattr(sys, "argv", ["claude-client", "account", command, str(tmp_path)])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1
    assert f"organization {ODD}: malformed (capabilities)" in capsys.readouterr().err

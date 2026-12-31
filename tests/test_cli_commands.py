"""
Every command of the CLI, run through `main()` as a shell runs it: what reaches claude.ai, what
lands on disk and what is printed. Only the HTTP layer is faked, so an argument that gets lost
between the command line and the client shows here.
"""

import sys
from collections.abc import Callable

import pytest

from claude_client import cli
from tests.fake_claude import ABSENT, ORG, FakeClaude

PROJECT = "00000000-0000-4000-8000-00000000000a"
DEST = "00000000-0000-4000-8000-00000000000b"
OTHER_ORG = "org-2"
CHAT = "chat0001-0000-4000-8000-000000000000"
CHAT_FILE = "chat-chat0001.md"
ENV_TOKEN = "env-token"

type Run = Callable[..., list[str]]


@pytest.fixture
def server():
    fake = FakeClaude()
    fake.add_project(PROJECT, "Alpha")
    fake.add_doc(PROJECT, "doc-1", "notes.md", content="from the web")
    fake.add_chat(CHAT, project=PROJECT)
    with fake.serve():
        yield fake


@pytest.fixture
def run(monkeypatch, capsys) -> Run:
    """Run one command line, and return the lines it printed."""
    monkeypatch.setattr("claude_client.cli.init_logging", lambda: None)
    monkeypatch.setenv("CLAUDE_SESSION_TOKEN", ENV_TOKEN)

    def run_command(*argv: str) -> list[str]:
        monkeypatch.setattr(sys, "argv", ["claude-client", *argv])
        capsys.readouterr()
        cli.main()
        return capsys.readouterr().out.splitlines()

    return run_command


def _report(lines: list[str]) -> list[str]:
    """A pull's own lines, without the progress bars."""
    return [line for line in lines if line.startswith(("  [", "Pulled"))]


def _cookies(token: str) -> set[str]:
    return {f"sessionKey={token}"}


# ------------------------------------------------------------- listing and reading


def test_project_list_prints_every_project(server, run):
    assert run("project", "list") == [f"{ORG}  {PROJECT}  Alpha"]


# The same words as a pull: the uuid for a project claude.ai sent no name for, "Untitled" for a
# chat. An empty name stays empty.
NAMELESS = [({"name": None}, PROJECT), ({}, PROJECT), ({"name": ""}, "")]
NAMELESS_IDS = ["null", "missing", "empty"]


@pytest.mark.parametrize(("name", "shown"), NAMELESS, ids=NAMELESS_IDS)
def test_project_list_names_a_project_without_a_name_like_a_pull(server, run, name, shown):
    del server.projects[PROJECT]["name"]
    server.projects[PROJECT].update(name)

    assert run("project", "list") == [f"{ORG}  {PROJECT}  {shown}"]


@pytest.mark.parametrize(("name", "shown"), NAMELESS, ids=NAMELESS_IDS)
def test_project_show_names_a_project_without_a_name_like_a_pull(server, run, name, shown):
    del server.projects[PROJECT]["name"]
    server.projects[PROJECT].update(name)

    assert run("project", "show", PROJECT)[0] == f"Name: {shown}"


def test_project_list_says_when_there_are_none(server, run):
    server.projects.clear()

    assert run("project", "list") == ["No projects found."]


def test_project_list_exits_1_and_names_the_organization_it_could_not_read(server, run, capsys):
    server.orgs = [ORG, OTHER_ORG]
    server.capabilities[OTHER_ORG] = ABSENT

    with pytest.raises(SystemExit) as exit_info:
        run("project", "list")

    printed = capsys.readouterr()
    assert exit_info.value.code == 1
    assert printed.out.splitlines() == [f"{ORG}  {PROJECT}  Alpha"]
    assert f"Could not read organization {OTHER_ORG}, so its projects aren't listed." in printed.err


def test_project_list_does_not_say_there_are_none_if_it_could_not_read(server, run, capsys):
    server.capabilities[ORG] = ABSENT

    with pytest.raises(SystemExit) as exit_info:
        run("project", "list")

    printed = capsys.readouterr()
    assert exit_info.value.code == 1
    assert printed.out == ""
    assert f"Could not read organization {ORG}" in printed.err


def test_a_command_says_that_the_organization_could_not_be_read(server, run):
    server.capabilities[ORG] = ABSENT

    with pytest.raises(SystemExit, match=f"Error: .*couldn't be read: {ORG}"):
        run("scheduled-task", "run", "trig_1")

    assert not [url for url in server.requested if "scheduled_tasks" in url]


def test_project_show_prints_the_metadata(server, run):
    server.projects[PROJECT] |= {"description": "D", "prompt_template": "I"}

    assert run("project", "show", PROJECT) == ["Name: Alpha", "Description: D", "Instructions: I"]


@pytest.mark.parametrize("target", ["out.md", "."])
def test_project_export_writes_one_file(server, run, tmp_path, monkeypatch, target):
    monkeypatch.chdir(tmp_path)
    written = "out.md" if target == "out.md" else f"{PROJECT}.md"

    lines = run("project", "export", PROJECT, target)

    assert lines[-1] == f"Exported to {written}"
    assert "from the web" in (tmp_path / written).read_text(encoding="utf-8")


def test_docs_list_prints_each_doc(server, run):
    assert run("docs", "list", PROJECT) == ["doc-1  notes.md"]


def test_docs_list_says_when_there_are_none(server, run):
    server.docs[PROJECT] = []

    assert run("docs", "list", PROJECT) == ["No docs found."]


def test_docs_get_prints_the_content(server, run):
    assert run("docs", "get", PROJECT, "doc-1") == ["from the web"]


def test_conversations_list_prints_each_conversation(server, run):
    assert run("conversations", "list", PROJECT) == [f"{CHAT}  Chat"]


@pytest.mark.parametrize(
    ("name", "shown"),
    [({"name": None}, "Untitled"), ({}, "Untitled"), ({"name": ""}, "")],
    ids=["null", "missing", "empty"],
)
def test_conversations_list_names_a_chat_without_a_title_like_a_pull(server, run, name, shown):
    del server.conversations[CHAT]["name"]
    server.conversations[CHAT].update(name)

    assert run("conversations", "list", PROJECT) == [f"{CHAT}  {shown}"]


def test_conversations_list_says_when_there_are_none(server, run):
    server.conversations.clear()

    assert run("conversations", "list", PROJECT) == ["No conversations found."]


def test_conversations_get_prints_the_markdown(server, run):
    lines = run("conversations", "get", PROJECT, CHAT)

    assert lines[0] == "### Chat"
    assert "hello" in lines


def test_scheduled_task_run_triggers_that_task(server, run):
    assert run("scheduled-task", "run", "trig_1") == ["Triggered scheduled task trig_1"]
    assert server.requested[-1].endswith(f"/organizations/{ORG}/cowork/scheduled_tasks/trig_1/run")


# ------------------------------------------------------------------------- writing


@pytest.mark.parametrize(
    ("options", "name"),
    [((), "new.md"), (("--name", "other.md"), "other.md")],
)
def test_docs_push_uploads_the_file_under_its_name(server, run, tmp_path, options, name):
    (tmp_path / "new.md").write_text("fresh", encoding="utf-8")

    [line] = run("docs", "push", PROJECT, str(tmp_path / "new.md"), *options)

    assert line.startswith(f"Pushed: {name}  (")
    assert {d["file_name"]: d["content"] for d in server.docs[PROJECT]}[name] == "fresh"


def test_docs_push_of_a_missing_file_exits_with_an_error(server, run, tmp_path):
    with pytest.raises(SystemExit, match="Error: File not found"):
        run("docs", "push", PROJECT, str(tmp_path / "nope.md"))


def test_docs_rm_removes_only_that_doc(server, run):
    server.add_doc(PROJECT, "doc-2", "keep.md", content="x")

    assert run("docs", "rm", PROJECT, "doc-1") == ["Removed doc doc-1"]
    assert [d["uuid"] for d in server.docs[PROJECT]] == ["doc-2"]


@pytest.mark.parametrize("extra", [(), ("doc-1",)])
def test_docs_rm_all_removes_every_doc(server, run, extra):
    server.add_doc(PROJECT, "doc-2", "other.md", content="x")

    assert run("docs", "rm", PROJECT, *extra, "--all") == ["Removed 2 doc(s)"]
    assert server.docs[PROJECT] == []


def test_docs_rm_without_an_id_or_all_removes_nothing(server, run):
    with pytest.raises(SystemExit, match="Error: doc_id is required unless --all is given."):
        run("docs", "rm", PROJECT)

    assert [d["uuid"] for d in server.docs[PROJECT]] == ["doc-1"]


# ------------------------------------------------------------------------- pulling


def test_docs_pull_honours_force_and_prune(server, run, tmp_path):
    out = str(tmp_path / "docs")
    local = tmp_path / "docs" / "notes.md"

    assert _report(run("docs", "pull", PROJECT, out)) == [
        "  [created] notes.md",
        "Pulled 1 file(s).",
    ]
    assert "  [unchanged] notes.md" in run("docs", "pull", PROJECT, out)
    assert "  [updated] notes.md" in run("docs", "pull", PROJECT, out, "--force")

    server.docs[PROJECT] = []
    run("docs", "pull", PROJECT, out)
    assert local.exists()
    assert "  [deleted] notes.md" in run("docs", "pull", PROJECT, out, "--prune")
    assert not local.exists()


# Each command that keeps a chat on disk: its arguments before the folder, and where it goes.
CHAT_PULLS = [
    pytest.param(("conversations", "pull", PROJECT), CHAT_FILE, id="conversations"),
    pytest.param(("project", "pull", PROJECT), f"conversations/{CHAT_FILE}", id="project"),
    pytest.param(("account", "pull"), f"alpha/conversations/{CHAT_FILE}", id="account"),
    pytest.param(("account", "pull-conversations"), CHAT_FILE, id="standalone"),
]


@pytest.mark.parametrize(("command", "saved_as"), CHAT_PULLS)
def test_a_pull_honours_force_and_prune(server, run, tmp_path, command, saved_as):
    if command[1] == "pull-conversations":
        server.conversations[CHAT]["project_uuid"] = None
    out = str(tmp_path / "out")
    local = tmp_path / "out" / saved_as

    run(*command, out)
    pulled = local.read_text(encoding="utf-8")
    local.write_text("edited", encoding="utf-8")
    run(*command, out)
    assert local.read_text(encoding="utf-8") == "edited"
    run(*command, out, "--force")
    assert local.read_text(encoding="utf-8") == pulled

    server.conversations.clear()
    run(*command, out)
    assert local.exists()
    run(*command, out, "--prune")
    assert not local.exists()


def test_project_pull_prints_every_folder(server, run, tmp_path):
    server.add_file(PROJECT, "pdf-1", "report.pdf")

    assert _report(run("project", "pull", PROJECT, str(tmp_path))) == [
        "  [docs/created] notes.md",
        f"  [conversations/created] {CHAT_FILE}",
        "  [files/created] pdf-1-report.pdf",
        f"Pulled to {tmp_path}/",
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pull", ["  [ok] Alpha", "Pulled 1/1 project(s) to ./out//"]),
        (
            "pull-conversations",
            ["  [conversations/created] chat-chat0001.md", "Pulled 1 conversation(s) to ./out//"],
        ),
        (
            "pull-memory",
            [f"  [memory/created] {ORG}/profile.md", "Pulled 1 memory file(s) to ./out//"],
        ),
    ],
)
def test_an_account_pull_prints_the_folder_as_it_was_typed(
    server, run, tmp_path, monkeypatch, command, expected
):
    monkeypatch.chdir(tmp_path)
    server.memory[ORG] = {"/profile.md": ("v1", "me")}
    if command == "pull-conversations":
        server.conversations[CHAT]["project_uuid"] = None

    assert _report(run("account", command, "./out/")) == expected


def test_account_pull_memory_honours_force_and_prune(server, run, tmp_path):
    server.memory[ORG] = {"/profile.md": ("v1", "me")}
    out = str(tmp_path)
    local = tmp_path / ORG / "profile.md"

    run("account", "pull-memory", out)
    local.write_text("edited", encoding="utf-8")
    run("account", "pull-memory", out)
    assert local.read_text(encoding="utf-8") == "edited"
    run("account", "pull-memory", out, "--force")
    assert local.read_text(encoding="utf-8") == "me"

    server.memory[ORG] = {}
    run("account", "pull-memory", out)
    assert local.exists()
    run("account", "pull-memory", out, "--prune")
    assert not local.exists()


# ------------------------------------------------------------------------- migrate

SOURCE_URL = f"https://claude.ai/project/{PROJECT}"


@pytest.fixture
def two_accounts(server):
    server.add_project(DEST, "Beta")
    server.memories[PROJECT] = "remembered"
    return server


def _migrate(run: Run, *options: str) -> list[str]:
    return run("project", "migrate", SOURCE_URL, DEST, "--dest-token", "dest-token", *options)


def _cookies_for(server: FakeClaude, project: str) -> set[str]:
    sent = zip(server.requested, server.cookies, strict=True)
    return {cookie for url, cookie in sent if project in url}


@pytest.mark.parametrize(
    ("options", "source_token"),
    [((), ENV_TOKEN), (("--source-token", "source-token"), "source-token")],
)
def test_migrate_uses_each_accounts_token(two_accounts, run, options, source_token):
    lines = _migrate(run, *options)

    assert lines[-1] == (
        f"Migrated 1 doc(s), 1 conversation(s), 1 memory snapshot(s) to project {DEST}."
    )
    assert _cookies_for(two_accounts, PROJECT) == _cookies(source_token)
    assert _cookies_for(two_accounts, DEST) == _cookies("dest-token")


def test_migrate_does_not_take_the_root_token(two_accounts, run):
    run("--token", "root-token", "project", "migrate", PROJECT, DEST, "--dest-token", "dest-token")

    assert _cookies_for(two_accounts, PROJECT) == _cookies(ENV_TOKEN)


@pytest.mark.parametrize(
    ("option", "counts"),
    [
        ("--no-conversations", "1 doc(s), 0 conversation(s), 1 memory snapshot(s)"),
        ("--no-memory", "1 doc(s), 1 conversation(s), 0 memory snapshot(s)"),
    ],
)
def test_migrate_skips_what_it_is_told_to(two_accounts, run, option, counts):
    assert _migrate(run, option)[-1] == f"Migrated {counts} to project {DEST}."


def test_migrate_takes_the_orgs_it_is_given(two_accounts, run):
    _migrate(run, "--source-org", "source-org", "--dest-org", "dest-org")

    orgs = {url.split("/organizations/")[1].split("/")[0] for url in two_accounts.requested}
    assert orgs == {"source-org", "dest-org"}


@pytest.mark.parametrize(
    ("source", "dest", "token", "error"),
    [
        ("nope", "nope", "", "Error: no source token"),
        ("nope-source", "nope-dest", ENV_TOKEN, "could not parse a project id from 'nope-source'"),
        (PROJECT, "nope-dest", ENV_TOKEN, "could not parse a project id from 'nope-dest'"),
    ],
)
def test_migrate_refuses_bad_input_before_asking_anything(
    server, run, monkeypatch, source, dest, token, error
):
    monkeypatch.setenv("CLAUDE_SESSION_TOKEN", token)

    with pytest.raises(SystemExit, match=error):
        run("project", "migrate", source, dest, "--dest-token", "dest-token")

    assert server.requested == []


# ----------------------------------------------------------- token and organization

# A command line for each command that takes the root token. {out} is a folder for it.
PROJECT_COMMANDS = [
    ("project", "show", PROJECT),
    ("project", "export", PROJECT, "{out}"),
    ("project", "pull", PROJECT, "{out}"),
    ("docs", "list", PROJECT),
    ("docs", "get", PROJECT, "doc-1"),
    ("docs", "push", PROJECT, "{file}"),
    ("docs", "rm", PROJECT, "doc-1"),
    ("docs", "pull", PROJECT, "{out}"),
    ("conversations", "list", PROJECT),
    ("conversations", "get", PROJECT, CHAT),
    ("conversations", "pull", PROJECT, "{out}"),
]
ACCOUNT_COMMANDS = [
    ("project", "list"),
    ("scheduled-task", "run", "trig_1"),
    ("account", "pull", "{out}"),
    ("account", "pull-conversations", "{out}"),
    ("account", "pull-memory", "{out}"),
]


def _filled(command: tuple[str, ...], folder) -> list[str]:
    (folder / "new.md").write_text("fresh", encoding="utf-8")
    return [part.format(out=folder, file=folder / "new.md") for part in command]


@pytest.mark.parametrize("command", PROJECT_COMMANDS + ACCOUNT_COMMANDS, ids=" ".join)
def test_the_root_token_wins_over_the_environment(server, run, tmp_path, command):
    run("--token", "root-token", *_filled(command, tmp_path))

    assert set(server.cookies) == _cookies("root-token")


@pytest.mark.parametrize("command", PROJECT_COMMANDS + ACCOUNT_COMMANDS, ids=" ".join)
def test_without_a_token_nothing_is_asked(server, run, tmp_path, monkeypatch, command):
    monkeypatch.delenv("CLAUDE_SESSION_TOKEN")

    with pytest.raises(SystemExit, match="Error: CLAUDE_SESSION_TOKEN not set"):
        run(*_filled(command, tmp_path))

    assert server.requested == []


@pytest.mark.parametrize("command", PROJECT_COMMANDS, ids=" ".join)
def test_a_project_command_asks_the_org_that_owns_the_project(server, run, tmp_path, command):
    server.orgs = [OTHER_ORG, ORG]
    server.memory[OTHER_ORG] = {}

    run(*_filled(command, tmp_path))

    asked = [url for url in server.requested if PROJECT in url or "/chat_conv" in url]
    assert asked
    assert all(f"/organizations/{ORG}/" in url for url in asked)

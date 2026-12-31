"""Command-line interface for claude-client."""

import argparse
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from logger import init_logging
from rich.progress import Progress, SpinnerColumn, TextColumn

from ._answers import RefusedAnswerError
from ._outcome import SAVED_STATUSES, NotSaved, PullReport, printable
from .client import ClaudeClient
from .exceptions import AuthError, NotFoundError, UploadError
from .migrate import migrate_project
from .models import AccountPullResult, ProjectSyncResult, is_archived
from .render import conversation_title, conversation_to_markdown, render_project
from .resources.projects import project_name

_PROJECT_URL_RE = re.compile(r"([0-9a-f-]{36})/?$", re.IGNORECASE)


def _client(token: str, project_id: str | None = None) -> ClaudeClient:
    """
    Build a client for this command.

    `org_id` defaults to the first chat-capable org on the account, which isn't
    necessarily the org that owns `project_id` on a multi-org account. When a
    project id is given and the account has more than one chat-capable org, resolve
    and pin the owning org so project-scoped requests don't 404 against the wrong
    org. Single-org accounts skip the extra lookup — there's no ambiguity to resolve.
    """
    client = ClaudeClient(token)
    if project_id is None:
        return client

    org_ids = client.orgs.chat_capable_ids()
    if len(org_ids) <= 1:
        return client
    return client.for_project(project_id)


def _parse_project_id(value: str) -> str:
    """Accept either a bare project uuid or a full claude.ai project URL."""
    match = _PROJECT_URL_RE.search(value)
    if not match:
        sys.exit(f"Error: could not parse a project id from '{value}'.")
    return match.group(1)


def _print_pull_results(results: dict[str, str], label: str = "") -> None:
    prefix = f"{label}/" if label else ""
    for name, status in results.items():
        print(printable(f"  [{prefix}{status}] {name}"))


def _count_saved(results: dict[str, str], suffix: str = "") -> int:
    """How many results are on disk and up to date, among the names ending in `suffix`."""
    return sum(
        status in SAVED_STATUSES and name.endswith(suffix) for name, status in results.items()
    )


def _report_gaps(result: PullReport | ProjectSyncResult | AccountPullResult) -> None:
    """
    End a pull command: list what isn't fully in the files, and exit 1 if anything wasn't
    saved. What claude.ai has no way to give, or is shown out of place, isn't a failure.
    """
    if result.unrendered:
        print("Incomplete or out of place (not a failure):", file=sys.stderr)
        for item in result.unrendered:
            print(f"  {item}", file=sys.stderr)
    _exit_if_not_saved(result.not_saved)


def _exit_if_not_saved(not_saved: list[NotSaved]) -> None:
    if not_saved:
        print(f"{len(not_saved)} item(s) not saved:", file=sys.stderr)
        for item in not_saved:
            print(f"  {item}", file=sys.stderr)
        sys.exit(1)


# ------------------------------------------------------------------- options
#
# Each command takes its own frozen options, built once from the command line. Only
# `from_args` (and `_token`, for it) reads `args`, and it asks nothing of claude.ai. A token
# is kept out of the repr, so it can't be printed by accident.


def _token(args: argparse.Namespace) -> str:
    token = args.token or os.getenv("CLAUDE_SESSION_TOKEN")
    if not token:
        sys.exit("Error: CLAUDE_SESSION_TOKEN not set. Pass --token or export the env var.")
    return token


@dataclass(frozen=True, slots=True)
class _AccountOptions:
    token: str = field(repr=False)

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(token=_token(args))


@dataclass(frozen=True, slots=True)
class _ProjectOptions:
    token: str = field(repr=False)
    project_id: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(token=_token(args), project_id=args.project_id)


@dataclass(frozen=True, slots=True)
class _ExportOptions:
    token: str = field(repr=False)
    project_id: str
    output_file: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(token=_token(args), project_id=args.project_id, output_file=args.output_file)


@dataclass(frozen=True, slots=True)
class _PullOptions:
    """A pull of one project's content into a folder."""

    token: str = field(repr=False)
    project_id: str
    output_dir: str
    force: bool
    prune: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(
            token=_token(args),
            project_id=args.project_id,
            output_dir=args.output_dir,
            force=args.force,
            prune=args.prune,
        )


@dataclass(frozen=True, slots=True)
class _AccountPullOptions:
    """A pull of something account-wide into a folder."""

    token: str = field(repr=False)
    output_dir: str
    force: bool
    prune: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(
            token=_token(args), output_dir=args.output_dir, force=args.force, prune=args.prune
        )


@dataclass(frozen=True, slots=True)
class _MigrateOptions:
    """Each side has its own account, so the root `--token` isn't used."""

    source_token: str = field(repr=False)
    dest_token: str = field(repr=False)
    source_project_id: str
    dest_project_id: str
    source_org: str | None
    dest_org: str | None
    include_conversations: bool
    include_memory: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        source_token = args.source_token or os.getenv("CLAUDE_SESSION_TOKEN")
        if not source_token:
            sys.exit("Error: no source token. Pass --source-token or export CLAUDE_SESSION_TOKEN.")
        return cls(
            source_token=source_token,
            dest_token=args.dest_token,
            source_project_id=_parse_project_id(args.source),
            dest_project_id=_parse_project_id(args.dest),
            source_org=args.source_org,
            dest_org=args.dest_org,
            include_conversations=not args.no_conversations,
            include_memory=not args.no_memory,
        )


@dataclass(frozen=True, slots=True)
class _ScheduledTaskOptions:
    token: str = field(repr=False)
    task_id: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(token=_token(args), task_id=args.task_id)


@dataclass(frozen=True, slots=True)
class _DocOptions:
    token: str = field(repr=False)
    project_id: str
    doc_id: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(token=_token(args), project_id=args.project_id, doc_id=args.doc_id)


@dataclass(frozen=True, slots=True)
class _DocsPushOptions:
    token: str = field(repr=False)
    project_id: str
    file: str
    name: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(token=_token(args), project_id=args.project_id, file=args.file, name=args.name)


@dataclass(frozen=True, slots=True)
class _DocsRmOptions:
    """`remove_all` has its own field, so that a missing `doc_id` never means every doc."""

    token: str = field(repr=False)
    project_id: str
    doc_id: str | None
    remove_all: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(
            token=_token(args),
            project_id=args.project_id,
            doc_id=args.doc_id,
            remove_all=args.all,
        )


@dataclass(frozen=True, slots=True)
class _ConversationOptions:
    token: str = field(repr=False)
    project_id: str
    conversation_id: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Self:
        return cls(
            token=_token(args), project_id=args.project_id, conversation_id=args.conversation_id
        )


# ------------------------------------------------------------------- project


def _project_list(options: _AccountOptions) -> None:
    client = _client(options.token)
    projects = client.projects.list()
    unreadable = client.orgs.unreadable_ids()
    if not projects and not unreadable:
        print("No projects found.")
        return
    for org_id, p in projects:
        suffix = "  archived" if is_archived(p) else ""
        print(f"{org_id}  {p['uuid']}  {project_name(p, p['uuid'])}{suffix}")
    for org_id in unreadable:
        print(
            f"Could not read organization {org_id}, so its projects aren't listed.",
            file=sys.stderr,
        )
    if unreadable:
        sys.exit(1)


def _project_show(options: _ProjectOptions) -> None:
    client = _client(options.token, options.project_id)
    project = client.projects.get(options.project_id)
    print(f"Name: {project_name(project, options.project_id)}")
    print(f"Description: {project.get('description', '')}")
    print(f"Instructions: {project.get('prompt_template', '')}")
    if is_archived(project):
        print(f"Archived: {project.get('archived_at')}")


def _project_export(options: _ExportOptions) -> None:
    client = _client(options.token, options.project_id)
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), transient=True) as progress:
        progress.add_task("Exporting project…")
        data = client.projects.export_data(options.project_id)
    out = Path(options.output_file)
    if out.is_dir():
        out = out / f"{options.project_id}.md"
    out.write_text(printable(render_project(data)), encoding="utf-8")
    print(f"Exported to {out}")
    _exit_if_not_saved(data.not_saved)


def _project_pull(options: _PullOptions) -> None:
    client = _client(options.token, options.project_id)
    result = client.projects.pull(
        options.project_id, options.output_dir, force=options.force, prune=options.prune
    )
    _print_pull_results(result.docs, "docs")
    _print_pull_results(result.conversations, "conversations")
    _print_pull_results(result.files, "files")
    print(f"Pulled to {result.path}/")
    _report_gaps(result)


def _project_migrate(options: _MigrateOptions) -> None:
    source = ClaudeClient(options.source_token)
    dest = ClaudeClient(options.dest_token)

    source_org = options.source_org or source.projects.find_org(options.source_project_id)
    dest_org = options.dest_org or dest.projects.find_org(options.dest_project_id)
    source = source.scoped(source_org)
    dest = dest.scoped(dest_org)

    counts = migrate_project(
        source,
        options.source_project_id,
        dest,
        options.dest_project_id,
        include_conversations=options.include_conversations,
        include_memory=options.include_memory,
    )
    print(
        f"Migrated {counts['docs']} doc(s), {counts['conversations']} conversation(s), "
        f"{counts['memory']} memory snapshot(s) to project {options.dest_project_id}."
    )
    _exit_if_not_saved(counts.not_saved)


# -------------------------------------------------------------- scheduled task


def _scheduled_task_run(options: _ScheduledTaskOptions) -> None:
    client = _client(options.token)
    client.scheduled_tasks.run(options.task_id)
    print(f"Triggered scheduled task {options.task_id}")


# ---------------------------------------------------------------------- docs


def _docs_list(options: _ProjectOptions) -> None:
    client = _client(options.token, options.project_id)
    docs = client.docs.list(options.project_id)
    if not docs:
        print("No docs found.")
        return
    for d in docs:
        print(f"{d['uuid']}  {d['file_name']}")


def _docs_get(options: _DocOptions) -> None:
    client = _client(options.token, options.project_id)
    doc = client.docs.get(options.project_id, options.doc_id)
    print(doc.get("content", ""))


def _docs_push(options: _DocsPushOptions) -> None:
    client = _client(options.token, options.project_id)
    try:
        doc = client.docs.push(options.project_id, options.file, name=options.name)
        print(f"Pushed: {doc['file_name']}  ({doc['uuid']})")
    except (FileNotFoundError, UploadError) as exc:
        sys.exit(f"Error: {exc}")


def _docs_rm(options: _DocsRmOptions) -> None:
    client = _client(options.token, options.project_id)
    if options.remove_all:
        count = client.docs.rm_all(options.project_id)
        print(f"Removed {count} doc(s)")
        return
    if not options.doc_id:
        sys.exit("Error: doc_id is required unless --all is given.")
    client.docs.rm(options.project_id, options.doc_id)
    print(f"Removed doc {options.doc_id}")


def _docs_pull(options: _PullOptions) -> None:
    client = _client(options.token, options.project_id)
    results = client.docs.pull(
        options.project_id, options.output_dir, force=options.force, prune=options.prune
    )
    _print_pull_results(results)
    print(f"Pulled {_count_saved(results)} file(s).")
    _report_gaps(results)


# --------------------------------------------------------------------- account


def _account_pull(options: _AccountPullOptions) -> None:
    client = _client(options.token)
    results = client.projects.pull_all(options.output_dir, force=options.force, prune=options.prune)
    # A deleted project's folder that stayed isn't a project pulled: it's in the gaps.
    pulled = [project for project in results.projects if not project.deleted_on_web]
    for project in pulled:
        print(printable(f"  [{'ok' if project.ok else 'FAILED'}] {project.name}"))
    succeeded = sum(project.ok for project in pulled)
    print(f"Pulled {succeeded}/{len(pulled)} project(s) to {options.output_dir}/")
    _report_gaps(results)


def _account_pull_conversations(options: _AccountPullOptions) -> None:
    client = _client(options.token)
    results = client.conversations.pull_standalone(
        options.output_dir, force=options.force, prune=options.prune
    )
    _print_pull_results(results, "conversations")
    # results also carries attachment paths (attachments/...); count only conversations
    print(f"Pulled {_count_saved(results, '.md')} conversation(s) to {options.output_dir}/")
    _report_gaps(results)


def _account_pull_memory(options: _AccountPullOptions) -> None:
    client = _client(options.token)
    results = client.memory.pull(options.output_dir, force=options.force, prune=options.prune)
    _print_pull_results(results, "memory")
    print(f"Pulled {_count_saved(results)} memory file(s) to {options.output_dir}/")
    _report_gaps(results)


# --------------------------------------------------------------- conversations


def _conversations_list(options: _ProjectOptions) -> None:
    client = _client(options.token, options.project_id)
    convs = client.conversations.list(options.project_id)
    if not convs:
        print("No conversations found.")
        return
    for c in convs:
        print(f"{c['uuid']}  {conversation_title(c)}")


def _conversations_get(options: _ConversationOptions) -> None:
    client = _client(options.token, options.project_id)
    conv = client.conversations.get(options.conversation_id)
    print(printable(conversation_to_markdown(conv)))


def _conversations_pull(options: _PullOptions) -> None:
    client = _client(options.token, options.project_id)
    results = client.conversations.pull(
        options.project_id, options.output_dir, force=options.force, prune=options.prune
    )
    _print_pull_results(results)
    print(f"Pulled {_count_saved(results)} file(s).")
    _report_gaps(results)


# ---------------------------------------------------------------- arg parsing


def _add_force_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rewrite every file unconditionally, instead of skipping unchanged ones",
    )


def _add_prune_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Delete local files/directories removed on the web (off by default)",
    )


def _set_command[T](
    parser: argparse.ArgumentParser,
    options_of: Callable[[argparse.Namespace], T],
    run: Callable[[T], None],
) -> None:
    """Make `parser` run `run` with its options, so a type checker sees that they match."""
    parser.set_defaults(func=lambda args: run(options_of(args)))


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="claude-client",
        description="Interact with Claude.ai projects via the unofficial web API.",
    )
    root.add_argument("--token", metavar="TOKEN", help="Override CLAUDE_SESSION_TOKEN")

    sub = root.add_subparsers(dest="group", metavar="<command>")
    sub.required = True

    # ---- project ----
    project = sub.add_parser("project", help="Project operations")
    prsub = project.add_subparsers(dest="action", metavar="<action>")
    prsub.required = True

    pr_list = prsub.add_parser("list", help="List projects across every chat-capable org")
    _set_command(pr_list, _AccountOptions.from_args, _project_list)

    pr_show = prsub.add_parser("show", help="Show a project's metadata")
    pr_show.add_argument("project_id")
    _set_command(pr_show, _ProjectOptions.from_args, _project_show)

    pr_export = prsub.add_parser("export", help="Export full project to a single markdown file")
    pr_export.add_argument("project_id")
    pr_export.add_argument("output_file")
    _set_command(pr_export, _ExportOptions.from_args, _project_export)

    pr_pull = prsub.add_parser(
        "pull", help="Pull project to a directory (project.md, docs/, conversations/, files/)"
    )
    pr_pull.add_argument("project_id")
    pr_pull.add_argument("output_dir")
    _add_force_flag(pr_pull)
    _add_prune_flag(pr_pull)
    _set_command(pr_pull, _PullOptions.from_args, _project_pull)

    pr_migrate = prsub.add_parser(
        "migrate", help="Migrate a project's docs/conversations/memory to another project"
    )
    pr_migrate.add_argument("source", help="Source project id or claude.ai project URL")
    pr_migrate.add_argument("dest", help="Destination project id or claude.ai project URL")
    pr_migrate.add_argument("--source-token", metavar="TOKEN", help="Source account session token")
    pr_migrate.add_argument(
        "--dest-token", metavar="TOKEN", required=True, help="Destination account session token"
    )
    pr_migrate.add_argument("--source-org", metavar="ORG_ID", help="Override source org id")
    pr_migrate.add_argument("--dest-org", metavar="ORG_ID", help="Override destination org id")
    pr_migrate.add_argument(
        "--no-conversations", action="store_true", help="Skip migrating conversations"
    )
    pr_migrate.add_argument("--no-memory", action="store_true", help="Skip migrating memory")
    _set_command(pr_migrate, _MigrateOptions.from_args, _project_migrate)

    # ---- scheduled-task ----
    scheduled_task = sub.add_parser(
        "scheduled-task", help="Claude Projects/Cowork scheduled task operations"
    )
    stsub = scheduled_task.add_subparsers(dest="action", metavar="<action>")
    stsub.required = True

    st_run = stsub.add_parser("run", help="Run a scheduled task immediately")
    st_run.add_argument("task_id", help="trig_... id from claude.ai/scheduled-task/trig_...")
    _set_command(st_run, _ScheduledTaskOptions.from_args, _scheduled_task_run)

    # ---- docs ----
    docs = sub.add_parser("docs", help="Knowledge doc operations")
    dsub = docs.add_subparsers(dest="action", metavar="<action>")
    dsub.required = True

    d_list = dsub.add_parser("list", help="List docs in a project")
    d_list.add_argument("project_id")
    _set_command(d_list, _ProjectOptions.from_args, _docs_list)

    d_get = dsub.add_parser("get", help="Print a doc's content")
    d_get.add_argument("project_id")
    d_get.add_argument("doc_id")
    _set_command(d_get, _DocOptions.from_args, _docs_get)

    d_push = dsub.add_parser("push", help="Push a file to a project (upserts by name)")
    d_push.add_argument("project_id")
    d_push.add_argument("file")
    d_push.add_argument("--name", metavar="NAME", help="Override the file name in Claude")
    _set_command(d_push, _DocsPushOptions.from_args, _docs_push)

    d_rm = dsub.add_parser("rm", help="Remove a doc from a project")
    d_rm.add_argument("project_id")
    d_rm.add_argument("doc_id", nargs="?", help="Omit when using --all")
    d_rm.add_argument("--all", action="store_true", help="Remove every doc in the project")
    _set_command(d_rm, _DocsRmOptions.from_args, _docs_rm)

    d_pull = dsub.add_parser("pull", help="Pull web docs → local folder (web wins)")
    d_pull.add_argument("project_id")
    d_pull.add_argument("output_dir", metavar="local_dir")
    _add_force_flag(d_pull)
    _add_prune_flag(d_pull)
    _set_command(d_pull, _PullOptions.from_args, _docs_pull)

    # ---- account ----
    account = sub.add_parser("account", help="Account-wide operations (across all orgs)")
    asub = account.add_subparsers(dest="action", metavar="<action>")
    asub.required = True

    a_pull = asub.add_parser(
        "pull", help="Pull every project across all chat-capable orgs to a directory"
    )
    a_pull.add_argument("output_dir")
    _add_force_flag(a_pull)
    _add_prune_flag(a_pull)
    _set_command(a_pull, _AccountPullOptions.from_args, _account_pull)

    a_pull_conv = asub.add_parser(
        "pull-conversations",
        help="Pull every standalone (non-project) conversation to a directory",
    )
    a_pull_conv.add_argument("output_dir")
    _add_force_flag(a_pull_conv)
    _add_prune_flag(a_pull_conv)
    _set_command(a_pull_conv, _AccountPullOptions.from_args, _account_pull_conversations)

    a_pull_mem = asub.add_parser(
        "pull-memory",
        help="Pull every org's melange memory files to a directory ({dir}/{org_id}/<path>)",
    )
    a_pull_mem.add_argument("output_dir")
    _add_force_flag(a_pull_mem)
    _add_prune_flag(a_pull_mem)
    _set_command(a_pull_mem, _AccountPullOptions.from_args, _account_pull_memory)

    # ---- conversations ----
    conversations = sub.add_parser("conversations", help="Conversation operations")
    csub = conversations.add_subparsers(dest="action", metavar="<action>")
    csub.required = True

    c_list = csub.add_parser("list", help="List conversations in a project")
    c_list.add_argument("project_id")
    _set_command(c_list, _ProjectOptions.from_args, _conversations_list)

    c_get = csub.add_parser("get", help="Print a conversation as markdown")
    c_get.add_argument("project_id")
    c_get.add_argument("conversation_id")
    _set_command(c_get, _ConversationOptions.from_args, _conversations_get)

    c_pull = csub.add_parser(
        "pull", help="Pull web conversations → local folder (skips unchanged, web wins if changed)"
    )
    c_pull.add_argument("project_id")
    c_pull.add_argument("output_dir", metavar="local_dir")
    _add_force_flag(c_pull)
    _add_prune_flag(c_pull)
    _set_command(c_pull, _PullOptions.from_args, _conversations_pull)

    return root


def main() -> None:
    init_logging()
    parser = _build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except AuthError as exc:
        sys.exit(f"Auth error: {exc}")
    except NotFoundError as exc:
        sys.exit(f"Not found: {exc}")
    except RefusedAnswerError as exc:
        sys.exit(f"Error: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)

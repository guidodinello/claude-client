import builtins
import shutil
import unicodedata
from collections import Counter
from dataclasses import replace
from pathlib import Path

from logger import get_logger
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn

from .. import _manifest, _org_record
from .._answers import must_be_list, must_have
from .._files import is_there, save_text
from .._outcome import (
    FailureCause,
    ItemKind,
    NotSaved,
    PullReport,
    PullStatus,
    item_failure,
    listed_id,
    printable,
    stops_run,
)
from .._transport import BASE_URL, Transport
from ..exceptions import NotFoundError
from ..models import (
    AccountPullResult,
    MemoryDict,
    ProjectDict,
    ProjectExport,
    ProjectPullResult,
    ProjectSyncResult,
)
from ..render import conversation_filename, render_project, render_project_metadata, slugify
from .conversations import ConversationsResource
from .docs import DocsResource
from .files import FilesResource
from .memory import MemoryResource

logger = get_logger(__name__)

_PROJECT_FILE = "project.md"
_LISTING = "the projects"  # what a listing that can't be read is called


def _memory_is_frozen(memory_data: MemoryDict) -> bool:
    """True once the project's memory moved to melange, leaving the legacy blob frozen."""
    # `project_import` is present but null for projects that were never migrated.
    project_import = memory_data.get("project_import") or {}
    return project_import.get("status") == "migrated"


def _project_metadata(
    project_id: str, name: str | None, project: ProjectDict, memory_data: MemoryDict
) -> ProjectExport:
    """
    What a project.md holds: a project without its docs and conversations.

    Raises if claude.ai left out one of its sections. Read as empty, it would disappear from
    the file.
    """
    details, memory = "the project's details", "the project's memory"
    return ProjectExport(
        uuid=project_id,
        name=name,
        description=must_have(project, "description", details),
        instructions=must_have(project, "prompt_template", details),
        archived_at=project.get("archived_at"),
        memory=must_have(memory_data, "memory", memory),
        memory_frozen=_memory_is_frozen(memory_data),
        controls=must_have(memory_data, "controls", memory),
    )


def project_name(project: ProjectDict, uuid: str) -> str:
    """The project's name, or its uuid if claude.ai sent none. An empty name stays empty."""
    name = project.get("name")
    return name if isinstance(name, str) else uuid


def _folded(name: str) -> str:
    """
    What two names share if a disk may take them for one, as macOS's does with "Straße" and
    "strasse": their case folded, whichever way their letters are composed.
    """
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _resolve_project_slugs(
    projects: list[tuple[str, ProjectDict]],
    previous: dict[str, _manifest.ManifestEntry],
    out_root: Path,
) -> dict[str, str]:
    """
    Disambiguate slugify(name) collisions across every chat-capable org's projects.

    Two projects with the same (or same-after-slugify) name in different orgs would
    otherwise both write to `out_root / slug`, silently mixing their docs and
    conversations together. Mirrors `docs.py::_resolve_doc_filenames`.

    A uuid already in the manifest keeps its previously-assigned directory rather than
    being re-slugified from scratch every run — otherwise, if a colliding sibling later
    disappeared, the survivor's slug would drop its disambiguating suffix and
    rename-then-prune its own directory for no reason other than a sibling being gone from
    this run's listing. If an older client gave one directory to several of this run's
    projects, under one name or two (see `_folded`), the first in the manifest keeps it.

    The others get the shortest name that no one else has or would get too: the bare slug,
    then with the start of the uuid, then with all of it. Uuids start with the time, so two
    projects made together have the same start. No new name is one that a disk may take
    for another's, also on a disk that wouldn't: the mirror may be copied to one that does.
    """
    names = {(uuid := listed_id(project)): project_name(project, uuid) for _, project in projects}
    resolved: dict[str, str] = {}
    kept: list[tuple[str, tuple[int, int] | None]] = []  # each kept name and its folder
    for uuid, entry in previous.items():
        if uuid not in names:
            continue
        name, here = entry.filename, _manifest.identity(out_root / entry.filename)
        # What's on disk decides, so two folders that a disk keeps apart are never renamed.
        # Only one whose own folder is missing is judged by its name: nothing of it moves.
        if not any(
            _folded(name) == _folded(other) if here is None else here == there
            for other, there in kept
        ):
            resolved[uuid] = name
            kept.append((name, here))
    taken = {_folded(entry.filename) for entry in previous.values()}

    pending = {uuid: slugify(name) for uuid, name in names.items() if uuid not in resolved}
    for with_uuid in ("{slug}", "{slug}-{uuid:.8}"):
        wanted = {uuid: with_uuid.format(slug=slug, uuid=uuid) for uuid, slug in pending.items()}
        counts = Counter(map(_folded, wanted.values()))
        for uuid, name in wanted.items():
            if counts[_folded(name)] == 1 and _folded(name) not in taken:
                resolved[uuid] = name
                del pending[uuid]
        taken.update(map(_folded, resolved.values()))
    return resolved | {uuid: f"{slug}-{uuid}" for uuid, slug in pending.items()}


def _remove_folder(folder: Path) -> OSError | None:
    """
    Delete `folder`, going on past what can't be deleted. Returns the first error if
    something may be left, None if nothing is. Raises one that stops the run.
    """
    errors: list[OSError] = []

    def note(_function: object, _path: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):  # already gone
            return
        if not isinstance(exc, OSError) or stops_run(exc):
            raise exc
        errors.append(exc)

    shutil.rmtree(folder, onexc=note)
    return errors[0] if errors else None


def _not_removed(uuid: str, folder: Path, error: OSError) -> ProjectPullResult:
    """The result that reports the folder of a project gone from the web as still there."""
    failure = item_failure(ItemKind.PROJECT, uuid, folder.name, error)
    report = PullReport()
    report.fail(replace(failure, detail=f"{failure.detail}, folder not removed"))
    return ProjectPullResult(
        ok=True,  # there's nothing to pull again
        uuid=uuid,
        name=folder.name,
        path=folder,
        project=report,
        deleted_on_web=True,
    )


class ProjectsResource:
    """
    Projects, plus the composite operations that pull a project's docs,
    conversations, uploaded files, and memory together (export/pull/pull_all).

    `list`, `find`, and `find_org` span every chat-capable org and are unaffected by
    org pinning. `get` and `update`, plus the composite `export`/`export_data`/`pull`,
    are scoped to the transport's org (`self._t.org_id`) — on a multi-org account with
    no pinned org, that raises `AmbiguousOrgError`; use `ClaudeClient.for_project(project_id)`
    or `.scoped(org_id)` first. `pull_all` is unaffected: it resolves each project's own
    org internally via `_scoped()` before pulling it.
    """

    def __init__(
        self,
        transport: Transport,
        *,
        docs: DocsResource,
        conversations: ConversationsResource,
        files: FilesResource,
        memory: MemoryResource,
    ) -> None:
        self._t = transport
        self._docs = docs
        self._conversations = conversations
        self._files = files
        self._memory = memory

    # --------------------------------------------------------------- lookup

    # `builtins.`: in this class's signatures a plain `list` is this method.
    def list(self, *, org_id: str | None = None) -> builtins.list[tuple[str, ProjectDict]]:
        """
        List projects as (org_id, project) pairs.

        Defaults to every chat-capable org on the account — pass org_id to scope to
        just one. The org is always included in the result because a project id alone
        isn't enough to operate on it again; on a multi-org account you need to know
        which org it lives in.
        """
        org_ids = [org_id] if org_id else self._t.chat_capable_org_ids()
        results: list[tuple[str, ProjectDict]] = []
        for oid in org_ids:
            resp = self._t.get(f"{BASE_URL}/organizations/{oid}/projects")
            results.extend((oid, project) for project in must_be_list(resp.json(), _LISTING))
        return results

    def get(self, project_id: str) -> ProjectDict:
        """Fetch a project's metadata. Scoped to the transport's org — see class docstring."""
        resp = self._t.get(f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}")
        return resp.json()

    def find(self, name: str) -> tuple[str, ProjectDict]:
        """
        Find a project by exact name across every chat-capable org.

        Returns (org_id, project) — same shape as `list()`, and for the same reason: a
        project name alone isn't enough to act on it again on a multi-org account. If
        more than one org has a project with this name, the first match wins and a
        warning is logged; callers who need to disambiguate should use `list()` directly.
        Raises NotFoundError if no org has a matching project.
        """
        matches = [(org_id, p) for org_id, p in self.list() if p.get("name") == name]
        if not matches:
            raise NotFoundError(f"Project '{name}' not found.")
        if len(matches) > 1:
            logger.warning(
                "Project name '%s' matches %d projects across orgs; returning the first (org %s)",
                name,
                len(matches),
                matches[0][0],
            )
        return matches[0]

    def find_org(self, project_id: str) -> str:
        """
        Find which of this account's organizations owns a project.

        Needed because `Transport.org_id` only auto-picks the *first* chat-capable org,
        which isn't necessarily the one a given project lives in (accounts can belong
        to multiple orgs). Raises NotFoundError if no org has this project.
        """
        for org in self._t.list_organizations():
            resp = self._t.get(f"{BASE_URL}/organizations/{org['uuid']}/projects")
            if any(p["uuid"] == project_id for p in must_be_list(resp.json(), _LISTING)):
                return str(org["uuid"])
        raise NotFoundError(f"Project '{project_id}' not found in any organization.")

    def update(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
    ) -> ProjectDict:
        """Update project metadata. Only provided fields are sent. Scoped to the transport's org."""
        payload: dict[str, str] = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if instructions is not None:
            payload["prompt_template"] = instructions
        resp = self._t.put(
            f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}", payload
        )
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------- composite

    def export_data(self, project_id: str) -> ProjectExport:
        """
        Download all project data into a ProjectExport object.

        Includes title, description, instructions, generated memory, controls,
        knowledge docs, and all conversations with their messages. The files uploaded to
        the project aren't included: only `pull` and `pull_all` save them.

        A conversation that can't be fetched is left out and listed in `not_saved`, unless
        the error stops the run (an expired token, a Cloudflare block): then it raises. A doc
        that comes without its content is left out and listed there too. It also raises if the
        description, instructions, memory or controls are missing from claude.ai's answer,
        instead of returning them as empty.
        """
        project = self.get(project_id)
        # docs.list() already returns full content per doc (verified live, same as
        # DocsResource.pull relies on) — no separate per-doc get() needed.
        docs = self._docs.list(project_id)

        export = _project_metadata(
            project_id, project_name(project, project_id), project, self._memory.get(project_id)
        )

        report = PullReport()
        for doc in docs:
            if doc.get("content") is None:
                uuid = listed_id(doc)
                name = doc.get("file_name") or uuid
                report.fail(NotSaved(ItemKind.DOC, uuid, name, FailureCause.CONTENT_MISSING))
            else:
                export.docs.append(doc)

        for conv in self._conversations.list(project_id):
            uuid = conv["uuid"]
            with report.item(ItemKind.CONVERSATION, uuid, conversation_filename(conv)):
                export.conversations.append(self._conversations.get(uuid))
        export.not_saved = report.not_saved
        return export

    def export(self, project_id: str) -> str:
        """
        Render a project to a single markdown string (title, docs, and conversations).

        It has no way to say which conversations or docs it left out, besides the log: use
        `export_data`, which lists them, and `render.render_project`.
        """
        with Progress(
            SpinnerColumn(), TextColumn("{task.description}"), transient=True
        ) as progress:
            progress.add_task("Exporting project…")
            data = self.export_data(project_id)
        return render_project(data)

    def _pull_worker(
        self,
        project_id: str,
        output_dir: str | Path,
        *,
        force: bool,
        prune: bool,
        progress: Progress,
        docs: PullReport,
        conversations: PullReport,
        files: PullReport,
        project_report: PullReport,
    ) -> Exception | None:
        """
        Worker for `pull` — pulls into an already-open, caller-owned `progress` (see
        `pull_all`, which passes its own `Progress` here so every project's docs/
        conversations tasks render in one shared display instead of each project
        opening its own). Fills the caller's reports, so what was done is known even if
        this raises.

        A project.md that can't be saved doesn't cost the rest of the project: its error is
        reported, and returned at the end.
        """
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)

        project = self.get(project_id)
        name = project_name(project, project_id)
        # Progress parses labels as markup and prints them: a name like "[/x]", or one that
        # isn't valid text, would crash the display and with it the whole run.
        label = escape(printable(name))
        project_file_error: Exception | None = None
        try:
            project_report[_PROJECT_FILE] = self._save_project_file(project_id, project, name, out)
        except Exception as exc:  # noqa: BLE001 - project.md only; item_failure re-raises a stop
            project_report.fail(item_failure(ItemKind.PROJECT, project_id, _PROJECT_FILE, exc))
            project_file_error = exc

        self._docs._pull_worker(
            project_id,
            out / "docs",
            force=force,
            prune=prune,
            progress=progress,
            label=f"{label} — docs",
            report=docs,
        )
        self._conversations._pull_into(
            project_id,
            out / "conversations",
            force=force,
            prune=prune,
            progress=progress,
            label=f"{label} — conversations",
            report=conversations,
        )
        self._files._pull_worker(
            project_id,
            out / "files",
            force=force,
            prune=prune,
            progress=progress,
            label=f"{label} — files",
            report=files,
        )
        return project_file_error

    def _save_project_file(
        self, project_id: str, project: ProjectDict, name: str, out: Path
    ) -> PullStatus:
        """
        Write the project.md and return its status. If the memory can't be had, or a section
        is missing from the answers, nothing is written: that would erase what was saved before.
        """
        meta = _project_metadata(project_id, name, project, self._memory.get(project_id))
        return save_text(out / _PROJECT_FILE, render_project_metadata(meta), force=True)

    def pull(
        self,
        project_id: str,
        output_dir: str | Path,
        *,
        force: bool = False,
        prune: bool = False,
    ) -> ProjectSyncResult:
        """
        Pull a project into a directory: project.md, docs/, conversations/, files/.

        project.md (name, description, instructions, memory, controls) is rewritten
        every run — it's small and has no per-file identity to diff against. docs/ and
        conversations/ are pulled incrementally via DocsResource.pull /
        ConversationsResource.pull; pass force=True to make those unconditional too, and
        prune=True to delete local docs/conversations/files removed on the web.

        files/ has what was uploaded to the project, and only exists if something was. A
        file already on disk isn't downloaded again. One that claude.ai offers no download
        for is named in files/index.md and listed in the result's `unrendered`.

        Returns the output directory path plus a per-file status for each folder; its
        `not_saved` lists what couldn't be saved, with the reason. That includes project.md:
        if it fails (or the memory in it), the rest is still pulled and the old one is kept.
        Raises if the project's details, or its docs or conversations listing, can't be had.
        """
        result = ProjectSyncResult(Path(output_dir), PullReport(), PullReport())
        with Progress() as progress:
            self._pull_worker(
                project_id,
                output_dir,
                force=force,
                prune=prune,
                progress=progress,
                docs=result.docs,
                conversations=result.conversations,
                files=result.files,
                project_report=result.project,
            )
        return result

    def pull_all(
        self, out_dir: str | Path, *, force: bool = False, prune: bool = False
    ) -> AccountPullResult:
        """
        Pull every project across every chat-capable org on this account.

        Writes {out_dir}/{project_slug}/{project.md,docs/,conversations/,files/} per
        project (see `pull`). Encapsulates the multi-org scoping so callers don't need their
        own org-to-transport bookkeeping. Returns a map of project name ->
        `ProjectPullResult`; one project failing is logged and skipped, never aborts
        the rest. `ProjectPullResult` is truthy on success (so `if results[name]:`
        keeps working) and carries the exception on failure via `.error`, letting
        callers implement their own per-project retry/backoff instead of the library
        absorbing the failure.

        A project whose project.md was saved and that pulled to the end is truthy even if some
        doc, conversation or file in it failed. If only its project.md failed, it's falsy but
        the rest of it was still pulled. The result's `not_saved` lists all of those, across
        every project. Two projects with the same name share a key in the map, so use
        `projects` to see each project's own result. An expired token, a Cloudflare block or a
        full disk isn't about one project: it raises.

        Pass prune=True to also delete per-project docs/conversations/files removed on
        the web (via `pull`) and to remove local project directories for projects deleted
        on the web. A project directory is only removed once its uuid is confirmed
        absent from the remote project list; a project whose own pull fails is never
        pruned, even with prune=True. One that can't be removed whole stays in the
        manifest, for the next prune to try again, and has a result of its own in
        `projects`, not in the map (see `ProjectPullResult.deleted_on_web`).

        Two projects that would slugify to the same directory name (e.g. same name in
        different orgs) are disambiguated with a uuid suffix so neither's pull overwrites
        the other's mirror.

        An org whose capabilities can't be read, or that was pulled here before and has no chat
        now, isn't pulled. It's in the result's `orgs` and `not_saved`, and nothing of it is
        pruned (see `_org_record`).

        If the account has no chat-capable org, nothing is written or pruned: it raises
        NotFoundError if `out_dir` has a backup already, else it warns and returns no projects.
        """
        out_root = Path(out_dir)
        orgs = self._t.account_orgs
        if not orgs.with_chat:
            _manifest.check_no_orgs(out_root, orgs.unreadable)
        results = AccountPullResult()
        recorded = _org_record.load(out_root)
        _org_record.report_missing(results.orgs, orgs, recorded)
        if not orgs.with_chat:
            return results
        projects = self.list()
        out_root.mkdir(parents=True, exist_ok=True)
        previous = _manifest.load(out_root)
        slugs = _resolve_project_slugs(projects, previous, out_root)
        listed: dict[str, set[str]] = {org_id: set() for org_id in orgs.with_chat}
        for org_id, project in projects:
            listed[org_id].add(project["uuid"])
        _org_record.save(out_root, recorded, listed, orgs, previous.keys())

        scoped: dict[str, ProjectsResource] = {}
        # uuids confirmed present this run — see docs.py::pull for why this is kept
        # separate from what gets saved. Before pruning, it also gets the ones to keep because
        # their organization was skipped, or may have been: they weren't listed, and without
        # them their backup would be pruned.
        entries: dict[str, _manifest.ManifestEntry] = {}
        with Progress() as progress:
            overall = progress.add_task("Pulling projects", total=len(projects))
            for org_id, project in projects:
                resource = scoped.setdefault(org_id, self._scoped(org_id))
                uuid = project["uuid"]
                name = project_name(project, uuid)
                slug = slugs[uuid]
                docs, conversations, files = PullReport(), PullReport(), PullReport()
                project_report = PullReport()
                # Tracked even if its pull fails, and even the first time (its directory was
                # already created), so a later prune can still remove that directory if the
                # project turns out to be gone for good.
                entries[uuid] = _manifest.ManifestEntry(filename=slug, updated_at="")
                try:
                    error = resource._pull_worker(
                        uuid,
                        out_root / slug,
                        force=force,
                        prune=prune,
                        progress=progress,
                        docs=docs,
                        conversations=conversations,
                        files=files,
                        project_report=project_report,
                    )
                except Exception as exc:  # noqa: BLE001 - one project's error; item_failure re-raises
                    project_report.fail(item_failure(ItemKind.PROJECT, uuid, name, exc))
                    error = exc
                results[name] = ProjectPullResult(
                    ok=error is None,
                    error=error,
                    uuid=uuid,
                    name=name,
                    org_id=org_id,
                    path=out_root / slug,
                    docs=docs,
                    conversations=conversations,
                    files=files,
                    project=project_report,
                )
                results.projects.append(results[name])
                progress.advance(overall)

        if prune:
            entries |= _org_record.entries_to_keep(out_root, previous, listed, recorded, orgs)
        to_save = {**previous, **entries}
        if prune:
            # An error that stops the run must not cost the record of what it has pulled.
            _manifest.save(out_root, to_save)

            def held(uuid: str, slug: str, exc: OSError) -> None:
                results.projects.append(_not_removed(uuid, out_root / slug, exc))

            for uuid, slug in _manifest.prune_targets(
                previous, entries, directory=out_root, on_held=held
            ):
                folder = out_root / slug
                error = _remove_folder(folder)
                # Asked even without an error: rmtree says nothing about a link to nothing.
                if is_there(folder):
                    # Its entry stays in the manifest, so the next prune tries again.
                    error = error or OSError("still there")
                    results.projects.append(_not_removed(uuid, folder, error))
                    continue
                if uuid not in entries:
                    to_save.pop(uuid, None)
                results.deleted.append(slug)

        _manifest.save(out_root, to_save)
        return results

    def _scoped(self, org_id: str) -> ProjectsResource:
        """A ProjectsResource (with matching resources for what it pulls) pinned to org_id."""
        transport = self._t.scoped(org_id)
        return ProjectsResource(
            transport,
            docs=DocsResource(transport),
            conversations=ConversationsResource(transport),
            files=FilesResource(transport),
            memory=MemoryResource(transport),
        )

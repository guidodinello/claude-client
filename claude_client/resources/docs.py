import builtins
import re
from collections.abc import Sequence
from http import HTTPStatus
from pathlib import Path

from curl_cffi import requests
from logger import get_logger
from rich.progress import Progress

from .. import _manifest
from .._answers import OrgsRefusedError, RefusedAnswerError, must_be_list
from .._files import save_text, stat_if_there
from .._outcome import (
    FailureCause,
    ItemKind,
    NotSaved,
    PullReport,
    PullStatus,
    item_failure,
    listed_id,
)
from .._transport import BASE_URL, Transport
from ..exceptions import UploadError
from ..models import DocDict

logger = get_logger(__name__)

_UNSAFE_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _safe_md_filename(name: str, fallback: str) -> str:
    name = name.strip()
    name = _UNSAFE_FILENAME_CHARS.sub("-", name)
    name = re.sub(r"-{2,}", "-", name).strip("-")
    name = name or fallback
    return name if name.endswith(".md") else f"{name}.md"


def _resolve_doc_filenames(docs: Sequence[DocDict]) -> dict[str, str]:
    candidates = {}
    for doc in docs:
        uuid = listed_id(doc)
        name = doc.get("file_name")
        candidates[uuid] = _safe_md_filename(name if isinstance(name, str) else "", uuid)
    identity_counts: dict[str, int] = {}
    for name in candidates.values():
        identity = name.casefold()
        identity_counts[identity] = identity_counts.get(identity, 0) + 1

    return {
        doc_id: (
            f"{name.removesuffix('.md')}-{doc_id}.md"
            if identity_counts[name.casefold()] > 1
            else name
        )
        for doc_id, name in candidates.items()
    }


class DocsResource:
    """
    Knowledge docs within a project.

    Every method is scoped to the transport's org (`self._t.org_id`). On a multi-org
    account with no pinned org, `org_id` raises `AmbiguousOrgError` — use
    `ClaudeClient.for_project(project_id)` or `.scoped(org_id)` first.
    """

    def __init__(self, transport: Transport) -> None:
        self._t = transport

    # `builtins.`: in this class's signatures a plain `list` is this method.
    def list(self, project_id: str) -> builtins.list[DocDict]:
        """List a project's docs. Scoped to the transport's org — see class docstring."""
        resp = self._t.get(f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}/docs")
        return must_be_list(resp.json(), "the project's docs")

    def get(self, project_id: str, doc_id: str) -> DocDict:
        """Fetch a single doc with its full content. Scoped to the transport's org."""
        resp = self._t.get(
            f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}/docs/{doc_id}"
        )
        return resp.json()

    def rm(self, project_id: str, doc_id: str) -> None:
        """Delete a single doc. Scoped to the transport's org."""
        self._t.delete(
            f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}/docs/{doc_id}"
        )

    def rm_all(self, project_id: str) -> int:
        """Delete every doc in a project. Returns the count deleted."""
        docs = self.list(project_id)
        for doc in docs:
            self.rm(project_id, doc["uuid"])
        return len(docs)

    # ----------------------------------------------------------------- push

    def create(self, project_id: str, content: str, name: str) -> DocDict:
        """
        Create a new doc with a single POST. Scoped to the transport's org.

        It never lists, replaces or deletes the project's docs, so two docs can end up
        with the same name. Use `push_content` to replace by name; it replaces only the
        first doc with that name, so any other one stays (remove it with `rm`).

        Raises `UploadError` if the answer is a 2xx other than 201, or a 201 whose body
        can't be read. The doc may already exist then, so creating it again can leave
        two.
        """
        url = f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}/docs"
        resp = self._t.post(url, {"file_name": name, "content": content})
        # The response body stays out of both messages: it can echo the content sent.
        if resp.status_code != HTTPStatus.CREATED:
            raise UploadError(
                f"Upload of '{name}' failed with status {resp.status_code}; "
                "the doc may already exist"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise UploadError(
                f"Upload of '{name}' answered {resp.status_code} with an unreadable body; "
                "the doc may already exist"
            ) from exc

    def push_content(self, project_id: str, content: str, name: str) -> DocDict:
        """
        Upsert doc content by name: replaces any existing doc with the same name.

        Creates the new doc before deleting the old one, so a failed create leaves the
        original untouched instead of losing it. The API tolerates two docs sharing a
        file_name for the moment they briefly coexist. Always upserts (never creates a
        duplicate on re-push) — the doc/file distinction that mattered for the old
        upload/upsert split doesn't apply here, since content is already in hand
        either way.
        """
        existing = next((d for d in self.list(project_id) if d.get("file_name") == name), None)
        new_doc = self.create(project_id, content, name)
        if existing is not None:
            self.rm(project_id, existing["uuid"])
        return new_doc

    def push(self, project_id: str, file_path: str | Path, *, name: str | None = None) -> DocDict:
        """
        Upsert a doc from a local file, with its text exactly as it is, line endings included.

        Raises `UploadError` if the file isn't UTF-8, before anything is sent: leaving the
        other bytes out would replace a good doc with damaged text.
        """
        path = Path(file_path)
        if stat_if_there(path) is None:
            raise FileNotFoundError(f"File not found: {file_path}")
        try:
            content = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UploadError(
                f"'{path.name}' isn't UTF-8 (at byte {exc.start}), so it wasn't uploaded"
            ) from exc
        return self.push_content(project_id, content, name or path.name)

    def push_many(
        self, project_id: str, file_paths: Sequence[str | Path], *, name_prefix: str = ""
    ) -> dict[str, bool]:
        """Upsert multiple local files. Returns a dict mapping file names to success."""
        results: dict[str, bool] = {}
        for fp in file_paths:
            path = Path(fp)
            name = f"{name_prefix}{path.name}" if name_prefix else path.name
            try:
                self.push(project_id, path, name=name)
                results[name] = True
            except OrgsRefusedError:
                raise
            except (
                UploadError,
                FileNotFoundError,
                RefusedAnswerError,
                requests.exceptions.RequestException,
            ) as exc:
                results[name] = False
                logger.warning("Failed to push '%s': %s", name, exc)
        return results

    # ----------------------------------------------------------------- pull

    def _pull_worker(
        self,
        project_id: str,
        output_dir: str | Path,
        *,
        force: bool,
        prune: bool,
        progress: Progress,
        label: str,
        report: PullReport,
    ) -> None:
        """
        Worker for `pull` — does the actual fetch/render/skip, into an already-open,
        caller-owned `progress` (see `ProjectsResource.pull`/`pull_all`, which pass
        their own `Progress` here to render one shared display per project pull).
        Fills the caller's `report`, so what was done is known even if this raises.
        """
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)

        previous = _manifest.load(out)
        docs_meta = self.list(project_id)
        filenames = _resolve_doc_filenames(docs_meta)

        # uuids confirmed present this run — used to detect deletions/renames. Kept
        # separate from what gets saved: a uuid absent from the remote list entirely
        # must NOT lose its manifest entry just because a non-prune run doesn't touch
        # it, or a later --prune run would have nothing left to prune it with.
        entries: dict[str, _manifest.ManifestEntry] = {}
        task_id = progress.add_task(label, total=len(docs_meta))
        for doc in docs_meta:
            uuid = doc["uuid"]
            name = filenames[uuid]
            if uuid in previous:  # until it's saved below, so a failed doc is never pruned
                entries[uuid] = previous[uuid]
            content = doc.get("content")
            if content is None:
                missing = NotSaved(ItemKind.DOC, uuid, name, FailureCause.CONTENT_MISSING)
                report.fail(missing, status=PullStatus.CONTENT_MISSING)
            else:
                with report.item(ItemKind.DOC, uuid, name):
                    report[name] = save_text(out / name, content, force=force)
                    entries[uuid] = _manifest.ManifestEntry(filename=name, updated_at="")
            progress.advance(task_id)

        to_save = {**previous, **entries}
        if prune:

            def held(uuid: str, filename: str, exc: OSError) -> None:
                report.fail(item_failure(ItemKind.DOC, uuid, filename, exc))
                to_save[uuid] = previous[uuid]  # under its old name, for a later prune

            for uuid, filename in _manifest.prune_targets(
                previous, entries, filenames, directory=out, on_held=held
            ):
                (out / filename).unlink(missing_ok=True)
                report[filename] = PullStatus.DELETED
                if uuid not in entries:  # else it was renamed, and has its new entry
                    to_save.pop(uuid, None)

        _manifest.save(out, to_save)

    def pull(
        self,
        project_id: str,
        output_dir: str | Path,
        *,
        force: bool = False,
        prune: bool = False,
    ) -> PullReport:
        """
        Pull knowledge docs from the web project into a local directory.

        The docs list endpoint returns full content for every doc in one call (verified
        against the live API — there's no truncation and no separate fetch needed), so
        this never calls `get()` per doc; the old per-doc round trip is gone.

        Incremental by content: a doc whose content already matches the local file is
        left untouched and reported "unchanged". Pass force=True to always rewrite
        every file regardless of content (e.g. to recover from local edits).

        Remote names are converted to safer local .md filenames. Names that would
        collide on a case-insensitive filesystem receive the document UUID as a suffix.
        Pass prune=True to delete local files for docs removed on the web, including
        stale files left behind by a rename (reported "deleted"); default is off so
        ad-hoc pulls never delete anything. The original remote name is not retained
        for a later push — pass name explicitly when pushing if it must be preserved.

        Web is always the source of truth — this never writes back to claude.ai.
        Returns a dict mapping each filename to "created", "updated", "unchanged",
        "deleted", "content_missing" (the list response omitted the doc's content), or
        "not_saved" (anything else went wrong with that doc). Its `not_saved` list has
        the reason for the last two; any previous local copy is kept.
        """
        report = PullReport()
        with Progress() as progress:
            self._pull_worker(
                project_id,
                output_dir,
                force=force,
                prune=prune,
                progress=progress,
                label="Pulling docs…",
                report=report,
            )
        return report

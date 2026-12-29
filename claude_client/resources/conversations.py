from __future__ import annotations

import shutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path

from rich.progress import Progress

from .. import _manifest
from .._files import media_type, save_download, save_text, suffix_for
from .._outcome import (
    ItemKind,
    NotSaved,
    PullReport,
    Unrendered,
    UnrenderedPart,
    is_refused_for_good,
    item_failure,
    listed_id,
    stops_run,
)
from .._transport import BASE_URL, CLAUDE_ORIGIN, Transport
from ..models import (
    ChatFileDict,
    ConversationDetailDict,
    ConversationDict,
    Page,
    ToolResultItemDict,
)
from ..render import (
    RENDER_VERSION,
    UnrenderedCounts,
    conversation_filename,
    is_downloadable,
    render_conversation,
    slugify,
    tool_images,
    uploaded_images,
)

_PAGE_LIMIT = 30
_STANDALONE_PAGE_LIMIT = 200  # this endpoint tolerates far larger pages than conversations_v2
# Conservative: this endpoint isn't documented as rate-limited, but the impersonated-browser
# fingerprint in _transport.py is itself evidence claude.ai is bot-detection sensitive.
_MAX_CONVERSATION_FETCH_WORKERS = 5

# Images live under {out}/attachments/{conversation_uuid}/ — keyed by the conversation's
# uuid rather than its filename slug, so a renamed conversation keeps its images (and its
# links stay valid) and the directory is owned by exactly one conversation for pruning.
ATTACHMENTS_DIR = "attachments"
_IMAGE_TYPE = "image"
_IMAGE_MEDIA_PREFIX = "image/"


def _attachment_stem(conv_uuid: str, image: ChatFileDict | ToolResultItemDict) -> str:
    """
    Relative path (to the pulled dir) of a saved image, minus its extension.

    Uses the FULL file_uuid: file uuids are UUIDv7 (time-ordered), so a prefix is a
    timestamp bucket, not an id — two images uploaded close together share it, and with
    the same name would collide and the second be skipped as "already on disk".
    """
    # An image inside a tool result has no name.
    name = slugify(Path(image.get("file_name") or "").stem, fallback="image")
    return f"{ATTACHMENTS_DIR}/{conv_uuid}/{image['file_uuid']}-{name}"


def _existing_attachment(out: Path, stem: str) -> str | None:
    """The already-saved file for `stem`, whatever extension it was saved with."""
    stem_path = out / stem
    # The extension comes from the download's content-type, so it isn't known up front.
    # In-progress downloads are dot-prefixed (see `save_download`), so never match.
    match = next(stem_path.parent.glob(f"{stem_path.name}.*"), None)
    return f"{Path(stem).parent.as_posix()}/{match.name}" if match else None


def _add_page(listed: dict[str, ConversationDict], page: list[ConversationDict]) -> bool:
    """
    Add a listing's page to what's listed so far, by uuid. True if it had anything new.

    A conversation updated while the listing is read moves the others, so one can come twice.
    """
    known = len(listed)
    listed.update({listed_id(conv): conv for conv in page})
    return len(listed) > known


@dataclass(slots=True)
class _FetchedConversation:
    """A conversation plus the outcome of backing up its images (see `_fetch`)."""

    conv: ConversationDetailDict
    saved: dict[str, str] = field(default_factory=dict)  # file_uuid -> relpath on disk
    downloaded: list[str] = field(default_factory=list)  # relpaths written this run
    failed: list[NotSaved] = field(default_factory=list)  # images, named by their stem
    # Images there is no point in asking for again.
    unrendered: UnrenderedCounts = field(default_factory=Counter)


class ConversationsResource:
    """
    Conversations within a project, plus account-wide standalone (non-project) chats.

    `list`, `get`, and `pull` are scoped to the transport's org (`self._t.org_id`). On a
    multi-org account with no pinned org, `org_id` raises `AmbiguousOrgError` — use
    `ClaudeClient.for_project(project_id)` or `.scoped(org_id)` first. `pull_standalone` is
    the exception: like `ProjectsResource.pull_all`, it fans out over every chat-capable org
    itself via `.scoped()`, so it's unaffected by org pinning and should be called unscoped.
    """

    def __init__(self, transport: Transport) -> None:
        self._t = transport

    def _list_page(self, project_id: str, *, limit: int, offset: int) -> Page[ConversationDict]:
        """Fetch one page of conversations. Scoped to the transport's org."""
        resp = self._t.get(
            f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}/conversations_v2"
            f"?limit={limit}&offset={offset}"
        )
        raw = resp.json()
        return Page(data=raw["data"], pagination=raw["pagination"])

    def list(self, project_id: str) -> list[ConversationDict]:
        """
        Fetch every conversation in a project, handling pagination internally.

        Raises if claude.ai says there are more but sends no new ones: read as the end of
        the list, that would let a prune delete the ones that weren't seen.
        """
        listed: dict[str, ConversationDict] = {}
        offset = 0
        while True:
            page = self._list_page(project_id, limit=_PAGE_LIMIT, offset=offset)
            has_new = _add_page(listed, page.data)
            if not page.pagination["has_more"]:
                return list(listed.values())
            if not has_new:
                raise ValueError("claude.ai listed only some of the project's conversations")
            offset += len(page.data)

    def get(self, conversation_id: str) -> ConversationDetailDict:
        """
        Fetch a single conversation with full message content.

        Conversation ids are unique within an org, so this doesn't need a project id —
        unlike `list`, which lists within one project's scope. Still scoped to the
        transport's org, though: there's no project id here to resolve it from, so a
        multi-org caller must pin the org up front (e.g. via `ClaudeClient.scoped`).
        """
        resp = self._t.get(
            f"{BASE_URL}/organizations/{self._t.org_id}/chat_conversations/{conversation_id}"
            f"?tree=True&rendering_mode=messages&render_all_tools=true&consistency=eventual"
        )
        return resp.json()

    def _download_attachment(
        self, image: ChatFileDict | ToolResultItemDict, out: Path, stem: str
    ) -> str:
        """
        Download an image's preview and save it as `stem` + an extension from the
        response's content-type. Returns the saved relative path. Raises for an answer that
        isn't an image, like an error page served as a success.

        Only the compressed preview is fetched (a webp, verified live): no endpoint for
        the original upload is known.
        """
        # Only called for an image that `is_downloadable`: the session cookie goes with this
        # request, so a preview_url that isn't a claude.ai path must never get here.
        resp = self._t.download(CLAUDE_ORIGIN + image["preview_url"])
        content_type = resp.headers.get("content-type", "")
        if not resp.content or not media_type(content_type).startswith(_IMAGE_MEDIA_PREFIX):
            raise ValueError("claude.ai answered with something that isn't the image")
        relpath = stem + suffix_for(content_type)
        save_download(out / relpath, resp.content)
        return relpath

    def _fetch(self, conversation_id: str, out: Path) -> _FetchedConversation:
        """
        `get()` a conversation, then save each of its images not already on disk.

        Runs in a pool worker. A failed image download is recorded in `failed` rather
        than raised, so one bad image never costs the whole conversation; only a failure
        of the conversation itself, or one that stops the run, propagates.

        An image that can't be had at all is counted in `unrendered` instead, so it isn't
        asked for on every run: one without a usable preview, or one inside a tool result
        that claude.ai refuses for good (`is_refused_for_good`). An uploaded image that is
        refused still counts as failed.
        """
        fetched = _FetchedConversation(self.get(conversation_id))
        messages = fetched.conv.get("chat_messages", [])
        # Uploads first: they have a name to save the file under, and a tool can return
        # the same image.
        images = [
            *((image, True) for msg in messages for image in uploaded_images(msg)),
            *((image, False) for msg in messages for image in tool_images(msg)),
        ]
        tried: set[str] = set()
        for image, uploaded in images:
            file_uuid = image.get("file_uuid")
            if not is_downloadable(image) or file_uuid in tried:
                continue
            tried.add(file_uuid)
            stem = f"{ATTACHMENTS_DIR}/{conversation_id}/{file_uuid}"
            try:
                stem = _attachment_stem(conversation_id, image)
                existing = _existing_attachment(out, stem)
                if existing:
                    fetched.saved[file_uuid] = existing
                    continue
                relpath = self._download_attachment(image, out, stem)
            except Exception as exc:
                failure = item_failure(ItemKind.IMAGE, file_uuid, stem, exc)
                if not uploaded and is_refused_for_good(exc):
                    fetched.unrendered[UnrenderedPart.IMAGE, _IMAGE_TYPE] += 1
                else:
                    fetched.failed.append(failure)
                continue
            fetched.saved[file_uuid] = relpath
            fetched.downloaded.append(relpath)
        for image, _ in images:
            file_uuid = image.get("file_uuid")
            # The same image may have been listed with a usable preview somewhere else.
            was_tried = isinstance(file_uuid, str) and file_uuid in tried
            if not is_downloadable(image) and not was_tried:
                fetched.unrendered[UnrenderedPart.IMAGE, _IMAGE_TYPE] += 1
        return fetched

    def _pull_conversations(
        self,
        conv_metas: list[ConversationDict],
        out: Path,
        *,
        force: bool,
        progress: Progress,
        label: str,
        report: PullReport,
    ) -> tuple[dict[str, _manifest.ManifestEntry], dict[str, _manifest.ManifestEntry]]:
        """
        Fetch/render/skip each conversation in `conv_metas` into `out`.

        Shared by `pull` (project-scoped) and `pull_standalone` (account-wide) — the
        incremental-skip and manifest-entry logic is identical either way, only the
        source of `conv_metas` differs. Fills the caller's `report`, so what was done is
        known even if this raises. Returns (entries, previous): `entries`
        holds only uuids confirmed present this run (see the inline comment below for
        why that's kept separate from what eventually gets saved), and `previous` is
        returned so callers can compute `to_save` and prune targets themselves.

        `progress` is an already-open `rich.progress.Progress` owned by the caller (see
        `pull`/`pull_standalone`) — this method only adds its own task to it, under
        `label`, so multiple calls (e.g. one per org in `pull_standalone`) share one
        rendered display instead of each opening a separate one.

        Conversations that need a network fetch (i.e. not skipped as unchanged) are
        fetched concurrently via a bounded thread pool — `self.get()` opens a fresh
        HTTP session per call (curl_cffi, not a shared `Session`), so this is safe
        without locking. Futures are drained in submission order (not `as_completed`)
        so that filename-collision tie-breaking and the resulting `report`/`entries`
        stay identical to a purely sequential run. Each worker also saves its
        conversation's images (`_fetch`) — safe without locking because every image
        path is under that conversation's own uuid directory. Everything else (the
        markdown files, `report`/`entries`) is written here, in the calling thread,
        while futures are drained. After an error that stops the run, only the few fetches
        already under way are finished: nothing else is asked for.

        A conversation is only skipped when its recorded images are all still on disk
        and its file was written by this version of the renderer: one written by an older
        client is missing content, so it's fetched once more even though it didn't change
        on the web (`render_version`, see `_manifest.ManifestEntry`). One without a date is
        never skipped. One whose image download failed is recorded with an empty
        `updated_at`, so the next run re-fetches it and retries the image instead of
        skipping it as unchanged. A conversation that fails itself keeps its previous
        entry, or gets none: it must not look like one that is only missing an image. One
        that comes with nothing to show, because its content is missing, counts as failed.
        """
        previous = _manifest.load(out)
        # uuids confirmed present this run — see docs.py::pull for why this is kept
        # separate from what gets saved (stale, remote-absent entries must survive a
        # non-prune run so a later --prune can still find them).
        entries: dict[str, _manifest.ManifestEntry] = {}

        to_fetch: list[tuple[str, ConversationDict]] = []
        for conv_meta in conv_metas:
            uuid = listed_id(conv_meta)
            prior = previous.get(uuid)
            if prior is not None:  # until it's saved below, so a failed one is never pruned
                entries[uuid] = prior
            if (
                not force
                and prior is not None
                and prior.updated_at
                and prior.updated_at == conv_meta.get("updated_at")
                and (out / prior.filename).exists()
                and (prior.render_version or 0) >= RENDER_VERSION
                and all((out / relpath).exists() for relpath in prior.attachments or ())
            ):
                report[prior.filename] = "unchanged"
                continue
            to_fetch.append((uuid, conv_meta))

        if not to_fetch:
            return entries, previous

        task_id = progress.add_task(label, total=len(to_fetch))
        stopped_by: list[Exception] = []

        def fetch(uuid: str) -> _FetchedConversation:
            # The error is raised below in the order of the list, maybe much later than here,
            # so the conversations still queued have to know about it on their own.
            if stopped_by:
                raise stopped_by[0]
            try:
                return self._fetch(uuid, out)
            except Exception as exc:
                if stops_run(exc):
                    stopped_by.append(exc)
                raise

        pool = ThreadPoolExecutor(max_workers=_MAX_CONVERSATION_FETCH_WORKERS)
        try:
            futures = [pool.submit(fetch, uuid) for uuid, _ in to_fetch]
            for (uuid, conv_meta), future in zip(to_fetch, futures, strict=True):
                prior = previous.get(uuid)
                known_as = prior.filename if prior else conversation_filename(conv_meta)
                with report.item(ItemKind.CONVERSATION, uuid, known_as):
                    fetched = future.result()
                    for relpath in fetched.downloaded:
                        report[relpath] = "created"
                    for failure in fetched.failed:
                        report.fail(failure, status="failed")

                    filename = conversation_filename(fetched.conv)
                    rendered = render_conversation(fetched.conv, fetched.saved)
                    if rendered.came_empty:
                        raise ValueError("claude.ai sent the conversation without its content")
                    report[filename] = save_text(out / filename, rendered.markdown, force=force)
                    # The chat's own date: it may have been edited since it was listed.
                    updated_at = fetched.conv.get("updated_at") or conv_meta.get("updated_at")
                    # Never "" here: that's the mark of a failed image.
                    entries[uuid] = _manifest.ManifestEntry(
                        filename=filename,
                        updated_at="" if fetched.failed else updated_at or None,
                        attachments=tuple(sorted(fetched.saved.values())),
                        render_version=RENDER_VERSION,
                    )
                    unrendered = rendered.unrendered + fetched.unrendered
                    for (part, kind), count in unrendered.items():
                        report.note_unrendered(Unrendered(uuid, filename, part, kind, count))
                progress.advance(task_id)
        finally:
            # An error raised here (a full disk) stops the queue too.
            pool.shutdown(cancel_futures=True)

        return entries, previous

    @staticmethod
    def _save_manifest(
        out: Path,
        report: PullReport,
        conv_metas: list[ConversationDict],
        entries: dict[str, _manifest.ManifestEntry],
        previous: dict[str, _manifest.ManifestEntry],
        *,
        force: bool,
        prune: bool,
    ) -> None:
        """
        Save the manifest, first pruning (if asked) what was removed on the web.

        Shared by `pull` and `pull_standalone`. A prune target whose uuid is still in
        `entries` is a rename: only its old .md goes, its images (keyed by uuid, not
        filename) and new manifest entry stay. A uuid absent from `entries` is gone on
        the web, so its whole attachments directory goes with it. Only called after a
        successful listing — a failed one raises before reaching here, so nothing is
        pruned on a failed pull.

        With `force`, a conversation that failed looks unchanged to the next plain run, so
        its entry loses its `render_version`, which gets it fetched again. That's done after
        pruning, which tells the failed ones by their entry being the previous one.
        """
        to_save = {**previous, **entries}
        if prune:
            listed = {conv["uuid"]: conversation_filename(conv) for conv in conv_metas}
            for uuid, filename in _manifest.prune_targets(previous, entries, listed):
                (out / filename).unlink(missing_ok=True)
                report[filename] = "deleted"
                if uuid in entries:
                    continue
                to_save.pop(uuid, None)
                attachments_dir = out / ATTACHMENTS_DIR / uuid
                if attachments_dir.exists():
                    shutil.rmtree(attachments_dir)
                    report[f"{ATTACHMENTS_DIR}/{uuid}"] = "deleted"
        if force:
            for item in report.not_saved:
                if item.kind is ItemKind.CONVERSATION and item.id in to_save:
                    to_save[item.id] = replace(to_save[item.id], render_version=None)
        _manifest.save(out, to_save)

    def _pull_into(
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
        """Worker for `pull` — fills the caller's `report`, in the caller's open `progress`."""
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)

        conv_metas = self.list(project_id)
        entries, previous = self._pull_conversations(
            conv_metas, out, force=force, progress=progress, label=label, report=report
        )

        self._save_manifest(out, report, conv_metas, entries, previous, force=force, prune=prune)

    def pull(
        self,
        project_id: str,
        output_dir: str | Path,
        *,
        force: bool = False,
        prune: bool = False,
    ) -> PullReport:
        """
        Pull conversations from the web project into a local directory as markdown files.

        Images uploaded to a conversation, or returned by a tool in it, are saved under
        `attachments/<conversation_uuid>/` and linked inline at the message or tool result
        they belong to. An image already on disk is never re-downloaded. A failed image
        download is logged and reported "failed" under its path (without extension), and
        the conversation is still saved. The exception is an error that stops the run (an
        expired token, a Cloudflare block, an unusable disk): like anywhere else, it raises.
        An image without a usable preview, or one inside a tool result that claude.ai
        refuses for good (its own 403, a 404 or a 410), isn't "failed" and doesn't get the
        conversation retried: it's only in `unrendered`.

        Incremental over the network via a sidecar manifest keyed by conversation uuid: a
        conversation whose remote `updated_at` matches the manifest and whose local file
        still exists is never re-fetched, and is reported "unchanged". The exception is a
        file written by an older client that left content out: it's re-fetched once. Pass
        force=True to bypass the manifest and always re-fetch and rewrite every file (e.g.
        to recover from local edits) — web is the source of truth whenever it changed.

        Pass prune=True to delete local files (and attachments) for conversations removed
        on the web (reported "deleted"); default is off so ad-hoc pulls never delete
        anything. Returns a dict mapping each filename to "created", "updated",
        "unchanged", "deleted", "not_saved" (the conversation couldn't be fetched,
        rendered or written; any previous local copy is kept), or (attachments only)
        "failed". Its `not_saved` list has the reason for the last two, and its
        `unrendered` list what was left out of the conversations that were saved.
        """
        report = PullReport()
        with Progress() as progress:
            self._pull_into(
                project_id,
                output_dir,
                force=force,
                prune=prune,
                progress=progress,
                label="Pulling conversations…",
                report=report,
            )
        return report

    def list_standalone(self) -> list[ConversationDict]:
        """
        Every conversation in this org NOT in a project.

        Org-scoped like `get()` — on a multi-org account with no pinned org, this raises
        `AmbiguousOrgError`; use `.scoped(org_id)` first. Hits a different endpoint than
        `list()`: `chat_conversations` (no project id) returns every conversation in the
        org, project-scoped and standalone alike, distinguished by `project_uuid` (absent
        for standalone ones) — filtered here to standalone only. Unlike `conversations_v2`,
        this endpoint returns a flat list with no pagination metadata, so the list ends at
        the first page with nothing new. A short page doesn't prove it: the server may cap
        pages below what was asked for. If that page is a full one, the server is ignoring
        the offset, so this raises: read as the end, a prune would delete the ones that
        weren't seen. It also tolerates a much larger page size than
        `conversations_v2`'s de facto 30 (verified: 200 and even 1000 both work), which
        matters once an account has 1000+ conversations.
        """
        listed: dict[str, ConversationDict] = {}
        offset = 0
        while True:
            resp = self._t.get(
                f"{BASE_URL}/organizations/{self._t.org_id}/chat_conversations"
                f"?limit={_STANDALONE_PAGE_LIMIT}&offset={offset}"
            )
            page = resp.json()
            # Every conversation counts here: a page may have only ones that are in projects.
            if not _add_page(listed, page):
                if len(page) >= _STANDALONE_PAGE_LIMIT:
                    raise ValueError("claude.ai listed only some of the conversations")
                return [conv for conv in listed.values() if not conv.get("project_uuid")]
            offset += len(page)

    def pull_standalone(
        self, out_dir: str | Path, *, force: bool = False, prune: bool = False
    ) -> PullReport:
        """
        Pull every standalone (non-project) conversation across every chat-capable org on
        this account into one flat directory.

        Account-wide like `ProjectsResource.pull_all` — call on an unscoped client, not one
        already pinned to a single org, or only that org's standalone chats are pulled.

        Same incremental/prune semantics as `pull()`: unchanged conversations are skipped
        via the manifest, images are saved under `attachments/`, prune=True deletes local
        files and attachments for conversations removed on the web. Conversation uuids
        are unique account-wide, so all orgs safely share one manifest in `out_dir`.

        `_pull_conversations` is called once per org, through a transport pinned to that
        org (not `self`, which may be unscoped on a multi-org account) — `get()` needs a
        pinned org to resolve the right one, same as it would if called directly. Each
        call reloads the same on-disk manifest (harmless: nothing is saved until the very
        last one), and their `entries` are merged before the final save.

        A failed conversation is handled exactly like in `pull()` — reported in the
        result, and the rest still pulled unless the error stops the run. But unlike
        `pull_all`'s per-project isolation, a `list_standalone()` failure (the listing call
        itself, not a single conversation) in any one org fails this call entirely rather
        than skipping that org — deliberately simpler, matching how `self.list()` is allowed
        to propagate elsewhere in this SDK. Revisit only if a real multi-org account hits
        this in practice.

        If the account has no chat-capable org, nothing is written or pruned: it raises
        NotFoundError if `out_dir` has a backup already, else it warns and returns empty.
        """
        out = Path(out_dir)
        org_ids = self._t.chat_capable_org_ids()
        if not org_ids:
            _manifest.check_no_orgs(out)
            return PullReport()
        out.mkdir(parents=True, exist_ok=True)

        report = PullReport()
        entries: dict[str, _manifest.ManifestEntry] = {}
        previous: dict[str, _manifest.ManifestEntry] = {}
        conv_metas: list[ConversationDict] = []
        with Progress() as progress:
            for org_id in org_ids:
                scoped = type(self)(self._t.scoped(org_id))
                listed = scoped.list_standalone()
                conv_metas.extend(listed)
                org_entries, previous = scoped._pull_conversations(
                    listed,
                    out,
                    force=force,
                    progress=progress,
                    label=f"Pulling standalone conversations — org {org_id}",
                    report=report,
                )
                entries.update(org_entries)

        self._save_manifest(out, report, conv_metas, entries, previous, force=force, prune=prune)
        return report

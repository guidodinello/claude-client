import builtins
import shutil
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path

from rich.progress import Progress

from .. import _manifest, _org_record
from .._answers import must_be_list, must_have, refuse
from .._files import (
    is_there,
    media_type,
    names_in,
    save_download,
    save_text,
    stat_if_there,
    suffix_for,
)
from .._outcome import (
    ItemKind,
    NotSaved,
    PullReport,
    PullStatus,
    Unrendered,
    UnrenderedPart,
    is_refused_for_good,
    item_failure,
    listed_id,
    stops_run,
)
from .._transport import BASE_URL, CLAUDE_ORIGIN, Transport
from ..models import ConversationDetailDict, ConversationDict, Page
from ..render import (
    RENDER_VERSION,
    DownloadableImage,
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


def _attachment_stem(conv_uuid: str, image: DownloadableImage) -> str:
    """
    Relative path (to the pulled dir) of a saved image, minus its extension.

    Uses the FULL file_uuid: file uuids are UUIDv7 (time-ordered), so a prefix is a
    timestamp bucket, not an id — two images uploaded close together share it, and with
    the same name would collide and the second be skipped as "already on disk".
    """
    # An image inside a tool result has no name.
    name = slugify(Path(image.get("file_name") or "").stem, fallback="image")
    return f"{ATTACHMENTS_DIR}/{conv_uuid}/{image['file_uuid']}-{name}"


def _existing_attachment(names: list[str], stem: str) -> str | None:
    """The already-saved file for `stem` among its folder's, whatever its extension."""
    folder, _, prefix = stem.rpartition("/")
    # The extension comes from the download's content-type, so it isn't known up front.
    # In-progress downloads are dot-prefixed (see `save_download`), so never match.
    return next((f"{folder}/{name}" for name in names if name.startswith(f"{prefix}.")), None)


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


class _Filenames:
    """
    The file name of every conversation in one run, so that no two share one.

    A conversation gets its short name (see `conversation_filename`) unless another one has it
    in the manifest, wants it in this run's listing, or took it during the run. Then it gets
    the one with its full uuid. Whichever it has in the manifest, it keeps, for as long as its
    title gives that name: a twin that comes or goes doesn't rename it.
    """

    def __init__(
        self, listed: list[ConversationDict], previous: dict[str, _manifest.ManifestEntry]
    ) -> None:
        self._kept = {uuid: entry.filename for uuid, entry in previous.items()}
        self._claims: dict[str, set[str]] = defaultdict(set)
        for uuid, filename in self._kept.items():
            self._claims[filename].add(uuid)
        for conv in listed:
            self._claims[conversation_filename(conv)].add(listed_id(conv))

        # Conversations that an older client saved in one file, which has only one of them. All
        # must be fetched to tell them apart, and each goes to its full name. None writes the
        # shared file: it may be the only copy of one that fails. Those no longer on the web
        # don't count: their entry may never leave the manifest.
        by_filename: dict[str, list[str]] = defaultdict(list)
        on_the_web = {listed_id(conv) for conv in listed}
        for uuid, filename in self._kept.items():
            if uuid in on_the_web:
                by_filename[filename].append(uuid)
        self.sharing: set[str] = set()
        for uuids in by_filename.values():
            if len(uuids) > 1:
                self.sharing.update(uuids)

    def choose(self, uuid: str, conv: ConversationDetailDict) -> str:
        """
        The name to save `conv` under. From then on, it's taken.

        `uuid` is the listed one: `conv` may have come without its own, and then every chat
        with its title would get the same name.
        """
        named: ConversationDetailDict = {**conv, "uuid": uuid}
        short = conversation_filename(named)
        full = conversation_filename(named, full_uuid=True)
        kept = self._kept.get(uuid)
        if uuid in self.sharing:
            filename = full
        elif kept in (short, full):
            filename = kept
        else:
            filename = full if self._claims[short] - {uuid} else short
        self._claims[filename].add(uuid)
        return filename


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
        what = "the project's conversations"
        pagination = must_have(raw, "pagination", what)
        must_have(pagination, "has_more", what)
        return Page(data=must_be_list(must_have(raw, "data", what), what), pagination=pagination)

    # `builtins.`: in this class's signatures a plain `list` is this method.
    def list(self, project_id: str) -> builtins.list[ConversationDict]:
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
                refuse("claude.ai listed only some of the project's conversations")
            offset += len(page.data)

    def get(self, conversation_id: str) -> ConversationDetailDict:
        """
        Fetch a single conversation with full message content.

        Conversation ids are unique within an org, so this doesn't need a project id —
        unlike `list`, which lists within one project's scope. Still scoped to the
        transport's org, though: there's no project id here to resolve it from, so a
        multi-org caller must pin the org up front (e.g. via `ClaudeClient.scoped`).

        Raises a ValueError if the conversation comes without its list of messages: read as
        an empty one, it would replace a good copy. An empty list is fine.
        """
        resp = self._t.get(
            f"{BASE_URL}/organizations/{self._t.org_id}/chat_conversations/{conversation_id}"
            f"?tree=True&rendering_mode=messages&render_all_tools=true&consistency=eventual"
        )
        conv = resp.json()
        messages = must_have(conv, "chat_messages", "the conversation")
        must_be_list(messages, "the conversation's messages")
        return conv

    def _download_attachment(self, image: DownloadableImage, out: Path, stem: str) -> str:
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

        A folder of images that can't be listed costs the whole conversation, not one image:
        saved without them, its file would lose the links to what is on disk.
        """
        fetched = _FetchedConversation(self.get(conversation_id))
        messages = fetched.conv["chat_messages"]
        # Uploads first: they have a name to save the file under, and a tool can return
        # the same image.
        images = [
            *((image, True) for msg in messages for image in uploaded_images(msg)),
            *((image, False) for msg in messages for image in tool_images(msg)),
        ]
        # Outside the loop's `try`: as one image's failure, the chat would be saved.
        on_disk = names_in(out / ATTACHMENTS_DIR / conversation_id) if images else []
        tried: set[str] = set()
        for image, uploaded in images:
            if not is_downloadable(image) or image["file_uuid"] in tried:
                continue
            file_uuid = image["file_uuid"]
            tried.add(file_uuid)
            stem = f"{ATTACHMENTS_DIR}/{conversation_id}/{file_uuid}"
            try:
                stem = _attachment_stem(conversation_id, image)
                existing = _existing_attachment(on_disk, stem)
                if existing:
                    fetched.saved[file_uuid] = existing
                    continue
                relpath = self._download_attachment(image, out, stem)
            except Exception as exc:  # noqa: BLE001 - one image's error; item_failure re-raises a stop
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
        conv_metas: builtins.list[ConversationDict],
        out: Path,
        previous: dict[str, _manifest.ManifestEntry],
        names: _Filenames,
        *,
        force: bool,
        progress: Progress,
        label: str,
        report: PullReport,
    ) -> dict[str, _manifest.ManifestEntry]:
        """
        Fetch/render/skip each conversation in `conv_metas` into `out`.

        Shared by `pull` (project-scoped) and `pull_standalone` (account-wide) — the
        incremental-skip and manifest-entry logic is identical either way, only the
        source of `conv_metas` differs. Fills the caller's `report`, so what was done is
        known even if this raises. `previous` is the manifest of `out`, and `names` covers
        the whole run. Returns only the entries of uuids confirmed present this run (see the
        inline comment below for why that's kept separate from what eventually gets saved).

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
        that comes with nothing to show, because its content is missing, counts as failed. One
        that is only missing a part is saved, without a `render_version`, so the next run
        fetches it again.
        """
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
                and stat_if_there(out / prior.filename) is not None
                and uuid not in names.sharing
                and (prior.render_version or 0) >= RENDER_VERSION
                and all(stat_if_there(out / path) is not None for path in prior.attachments or ())
            ):
                report[prior.filename] = PullStatus.UNCHANGED
                continue
            to_fetch.append((uuid, conv_meta))

        if not to_fetch:
            return entries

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
                        report[relpath] = PullStatus.CREATED
                    for failure in fetched.failed:
                        report.fail(failure, status=PullStatus.FAILED)

                    rendered = render_conversation(fetched.conv, fetched.saved)
                    if rendered.came_empty:
                        raise ValueError("claude.ai sent the conversation without its content")
                    filename = names.choose(uuid, fetched.conv)
                    report[filename] = save_text(out / filename, rendered.markdown, force=force)
                    # The chat's own date: it may have been edited since it was listed.
                    updated_at = fetched.conv.get("updated_at") or conv_meta.get("updated_at")
                    # Never "" here: that's the mark of a failed image.
                    entries[uuid] = _manifest.ManifestEntry(
                        filename=filename,
                        updated_at="" if fetched.failed else updated_at or None,
                        attachments=tuple(sorted(fetched.saved.values())),
                        render_version=None if rendered.incomplete else RENDER_VERSION,
                    )
                    unrendered = rendered.unrendered + fetched.unrendered
                    for (part, kind), count in unrendered.items():
                        report.note_unrendered(Unrendered(uuid, filename, part, kind, count))
                progress.advance(task_id)
        finally:
            # An error raised here (a full disk) stops the queue too.
            pool.shutdown(cancel_futures=True)

        return entries

    @staticmethod
    def _save_manifest(
        out: Path,
        report: PullReport,
        conv_metas: builtins.list[ConversationDict],
        entries: dict[str, _manifest.ManifestEntry],
        previous: dict[str, _manifest.ManifestEntry],
        names: _Filenames,
        *,
        force: bool,
        prune: bool,
    ) -> None:
        """
        Save the manifest, first pruning (if asked) what was removed on the web.

        Shared by `pull` and `pull_standalone`. A prune target whose uuid is still in
        `entries` is a rename: only its old .md goes, its images (keyed by uuid, not
        filename) and new manifest entry stay. A uuid absent from `entries` is gone on
        the web, so its whole attachments directory goes with it, and first: if that can't
        be removed, the chat is reported and keeps its .md and its entry, for the next
        prune to try again. Only called after a
        successful listing — a failed one raises before reaching here, so nothing is
        pruned on a failed pull.

        A conversation that failed may look unchanged to the next plain run: with `force`, or
        if its file is also another's and may have the other's content. So its entry loses its
        `render_version`, which gets it fetched again. That's done after
        pruning, which tells the failed ones by their entry being the previous one.
        """
        to_save = {**previous, **entries}
        if prune:
            # One saved under its full uuid has its own file, so it doesn't need the short name
            # kept for it: that's the file of its twin, which may be the one that's gone.
            listed = {
                uuid: conversation_filename(conv)
                for conv in conv_metas
                if (uuid := conv["uuid"]) not in entries
                or entries[uuid].filename != conversation_filename(conv, full_uuid=True)
            }

            def held(uuid: str, filename: str, exc: OSError) -> None:
                report.fail(item_failure(ItemKind.CONVERSATION, uuid, filename, exc))
                to_save[uuid] = previous[uuid]  # under its old name, for a later prune

            targets = _manifest.prune_targets(
                previous, entries, listed, directory=out, on_held=held
            )
            for uuid, filename in targets:
                if uuid not in entries:
                    attachments_dir = out / ATTACHMENTS_DIR / uuid
                    is_ours = (
                        # The id on its own too: an empty one would be the whole folder.
                        _manifest.stays_inside(out / ATTACHMENTS_DIR, uuid)
                        and _manifest.stays_inside(out, f"{ATTACHMENTS_DIR}/{uuid}")
                    )
                    if is_ours and is_there(attachments_dir):
                        try:
                            shutil.rmtree(attachments_dir)
                        except OSError as exc:
                            failure = item_failure(ItemKind.CONVERSATION, uuid, filename, exc)
                            detail = f"{failure.detail}, images not removed"
                            report.fail(replace(failure, detail=detail))
                            continue
                        report[f"{ATTACHMENTS_DIR}/{uuid}"] = PullStatus.DELETED
                    to_save.pop(uuid, None)
                # An older client saved some chats in one file: one that's kept keeps it.
                if all(entry.filename != filename for entry in to_save.values()):
                    (out / filename).unlink(missing_ok=True)
                    report[filename] = PullStatus.DELETED
        for item in report.not_saved:
            if item.kind is not ItemKind.CONVERSATION or item.id not in to_save:
                continue
            if force or item.id in names.sharing:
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
        previous = _manifest.load(out)
        names = _Filenames(conv_metas, previous)
        entries = self._pull_conversations(
            conv_metas,
            out,
            previous,
            names,
            force=force,
            progress=progress,
            label=label,
            report=report,
        )

        self._save_manifest(
            out, report, conv_metas, entries, previous, names, force=force, prune=prune
        )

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
        still exists is never re-fetched, and is reported "unchanged". There are four
        exceptions: a file written by an older client that left content out, which is
        re-fetched once; a conversation that came with a part missing, which is re-fetched
        until it comes whole; conversations that an older client saved in one file, which are
        re-fetched to give each its own; and one that failed under force=True or while it
        shared a file, which is re-fetched until it's saved. Pass
        force=True to bypass the manifest and always re-fetch and rewrite every file (e.g.
        to recover from local edits) — web is the source of truth whenever it changed.

        Pass prune=True to delete local files (and attachments) for conversations removed
        on the web (reported "deleted"); default is off so ad-hoc pulls never delete
        anything. Returns a dict mapping each filename to "created", "updated",
        "unchanged", "deleted", "not_saved" (the conversation couldn't be fetched,
        rendered or written, or came without its messages or with nothing to show in them; any
        previous local copy is kept), or (attachments only)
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

    def list_standalone(self) -> builtins.list[ConversationDict]:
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
            page = must_be_list(resp.json(), "the standalone conversations")
            # Every conversation counts here: a page may have only ones that are in projects.
            if not _add_page(listed, page):
                if len(page) >= _STANDALONE_PAGE_LIMIT:
                    refuse("claude.ai listed only some of the standalone conversations")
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
        pinned org to resolve the right one, same as it would if called directly. Every org
        is listed before anything is fetched, so that conversations of two orgs can't end up
        under one file name (see `_Filenames`).

        A failed conversation is handled exactly like in `pull()` — reported in the
        result, and the rest still pulled unless the error stops the run. But unlike
        `pull_all`'s per-project isolation, a `list_standalone()` failure (the listing call
        itself, not a single conversation) in any one org fails this call entirely rather
        than skipping that org — deliberately simpler, matching how `self.list()` is allowed
        to propagate elsewhere in this SDK. Revisit only if a real multi-org account hits
        this in practice.

        An org whose capabilities can't be read, or that was pulled here before and has no chat
        now, isn't pulled. It's reported "not_saved" under its org id, and nothing of it is
        pruned (see `_org_record`).

        If the account has no chat-capable org, nothing is written or pruned: it raises
        NotFoundError if `out_dir` has a backup already, else it warns and pulls nothing.
        """
        out = Path(out_dir)
        orgs = self._t.account_orgs
        if not orgs.with_chat:
            _manifest.check_no_orgs(out, orgs.unreadable)
        report = PullReport()
        recorded = _org_record.load(out)
        _org_record.report_missing(report, orgs, recorded)
        if not orgs.with_chat:
            return report
        out.mkdir(parents=True, exist_ok=True)

        scoped = {org_id: type(self)(self._t.scoped(org_id)) for org_id in orgs.with_chat}
        listed = {org_id: resource.list_standalone() for org_id, resource in scoped.items()}
        conv_metas = [conv for convs in listed.values() for conv in convs]
        previous = _manifest.load(out)
        names = _Filenames(conv_metas, previous)
        listed_ids = {org_id: {conv["uuid"] for conv in convs} for org_id, convs in listed.items()}
        _org_record.save(out, recorded, listed_ids, orgs, previous.keys())
        entries: dict[str, _manifest.ManifestEntry] = {}
        with Progress() as progress:
            for org_id, resource in scoped.items():
                entries |= resource._pull_conversations(
                    listed[org_id],
                    out,
                    previous,
                    names,
                    force=force,
                    progress=progress,
                    label=f"Pulling standalone conversations — org {org_id}",
                    report=report,
                )
        if prune:
            entries |= _org_record.entries_to_keep(out, previous, listed_ids, recorded, orgs)

        self._save_manifest(
            out, report, conv_metas, entries, previous, names, force=force, prune=prune
        )
        return report

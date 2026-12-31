import builtins
import re
from collections.abc import Collection, Iterable
from pathlib import Path

from curl_cffi.requests.exceptions import RequestException
from rich.progress import Progress

from .. import _manifest
from .._files import (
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
    log_frames,
)
from .._transport import BASE_URL, CLAUDE_ORIGIN, Transport
from ..exceptions import ForbiddenError
from ..models import ProjectFileDict
from ..render import (
    IndexedFile,
    is_safe_address,
    is_safe_file_uuid,
    plain_type,
    render_file_index,
    slugify,
)

INDEX_NAME = "index.md"
_LISTING_NAME = "files/"  # what a failed listing is reported as
_PARTIAL_LISTING = "claude.ai listed only some of the project's files"
_IMAGE_KIND = "image"
_CONVERTED_MARK = ".converted"
_ERROR_PAGE_TYPE = "text/html"
# Anything longer or odder isn't an extension worth keeping: the index has the real name.
_PLAIN_SUFFIX = re.compile(r"\.\w{1,10}", re.ASCII)
# Seconds. It covers the whole transfer, so a big file on a slow line needs far more than
# an API call does.
_DOWNLOAD_TIMEOUT = 300


# ------------------------------------------------------------------ what is listed


def _listed_files(body: object) -> list[ProjectFileDict]:
    """
    The files in a listing's response: a list, or an object with the list in `data`.

    Raises for anything else, and for a page that isn't the last one. Read as "no files",
    those would let a prune delete good copies.
    """
    match body:
        case list():
            return body
        case {"has_more": more} if more:
            raise ValueError(_PARTIAL_LISTING)
        case {"pagination": {"has_more": more}} if more:
            raise ValueError(_PARTIAL_LISTING)
        case {"data": list(files)}:
            return files
    raise ValueError("claude.ai listed the project's files in an unknown shape")


def _by_uuid(files: list[ProjectFileDict]) -> dict[str, ProjectFileDict]:
    """The files by uuid. Raises if one can't be told apart, or can't be part of a file name."""
    by_uuid = {listed_id(file, "file_uuid"): file for file in files}
    if not all(is_safe_file_uuid(uuid) for uuid in by_uuid):
        raise ValueError("claude.ai listed a file with an unsafe file_uuid")
    return by_uuid


def _real_name(file: ProjectFileDict) -> str:
    """What the file is called on claude.ai, on one line. Empty if it has no name."""
    name = file.get("file_name")
    return " ".join(name.split()) if isinstance(name, str) else ""


def _original_address(file: ProjectFileDict) -> str | None:
    """Where claude.ai serves the file as it was uploaded, if it says so."""
    match file:
        case {"document_asset": {"url": str(url)}} if is_safe_address(url):
            return url
    return None


def _preview_address(file: ProjectFileDict) -> str | None:
    """Where claude.ai serves a converted copy. Only for an image: a PDF's preview isn't it."""
    if file.get("file_kind") != _IMAGE_KIND:
        return None
    match file:
        case {"preview_asset": {"url": str(url)}} if is_safe_address(url):
            return url
        case {"preview_url": str(url)} if is_safe_address(url):
            return url
    return None


# ----------------------------------------------------------------- names on disk


def _original_filename(uuid: str, file: ProjectFileDict) -> str:
    """
    `{uuid}-{slug}{extension}`. The full uuid keeps files with one name apart, and keeps a
    name like ".gitignore" from meaning anything where the mirror is.
    """
    path = Path(_real_name(file))
    suffix = path.suffix if _PLAIN_SUFFIX.fullmatch(path.suffix) else ""
    return f"{uuid}-{slugify(path.stem, fallback='file')}{suffix}"


def _is_converted(filename: str) -> bool:
    """
    True for `{original filename}.converted{extension}`. A slug has no dots, so an upload
    that is itself called "x.converted" doesn't look like one.
    """
    return Path(filename).suffixes[-2:-1] == [_CONVERTED_MARK]


def _upload_name(uuid: str, filename: str) -> str:
    """The part of a saved file's name that two uploads of the same file share."""
    name = filename.removeprefix(f"{uuid}-")
    if _is_converted(name):
        name = name.rpartition(_CONVERTED_MARK)[0]
    return name.casefold()


def _copies(names: Iterable[str], uuid: str) -> list[str]:
    """The file's copies among the names in its folder, an original before a converted one."""
    copies = (name for name in names if name.startswith(f"{uuid}-"))
    return sorted(copies, key=lambda name: (_is_converted(name), name))


# ---------------------------------------------------------------------- resource


class FilesResource:
    """
    Files uploaded to a project, which claude.ai keeps apart from its docs.

    Read-only, and scoped to the transport's org (`self._t.org_id`). On a multi-org account
    with no pinned org, `org_id` raises `AmbiguousOrgError`: use
    `ClaudeClient.for_project(project_id)` or `.scoped(org_id)` first. The files are saved by
    `ProjectsResource.pull` and `pull_all`.
    """

    def __init__(self, transport: Transport) -> None:
        self._t = transport

    # `builtins.`: in this class's signatures a plain `list` is this method.
    def list(self, project_id: str) -> builtins.list[ProjectFileDict]:
        """List a project's uploaded files. Scoped to the transport's org."""
        resp = self._t.get(f"{BASE_URL}/organizations/{self._t.org_id}/projects/{project_id}/files")
        return _listed_files(resp.json())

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
        Save a project's files into `output_dir`, in the caller's open `progress`, filling
        the caller's `report`.

        Unlike a docs listing, a failed files listing is one reported item: the project's
        docs and conversations are already saved. Nothing on disk is touched then, and a
        project that never had files gets no folder.

        A file that can't be downloaded from claude.ai is reported and marked in the index on
        every run. Nothing about it is remembered, so it's saved as soon as it can be.

        A folder that can't be listed isn't an empty one: the file being saved fails, or the
        index does, and then nothing is pruned either.
        """
        out = Path(output_dir)
        files: dict[str, ProjectFileDict] | None = None
        with report.item(ItemKind.FILE, project_id, _LISTING_NAME):
            files = _by_uuid(self.list(project_id))
        if files is None or (not files and stat_if_there(out) is None):
            return

        out.mkdir(parents=True, exist_ok=True)
        previous = _manifest.load(out)
        entries: dict[str, _manifest.ManifestEntry] = {}
        task_id = progress.add_task(label, total=len(files))
        for uuid, file in files.items():
            if uuid in previous:  # until it's saved below, so a failed file is never pruned
                entries[uuid] = previous[uuid]
            with report.item(ItemKind.FILE, uuid, _original_filename(uuid, file)):
                filename = self._save(uuid, file, out, force=force, report=report)
                if filename:
                    entries[uuid] = _manifest.ManifestEntry(filename=filename, updated_at="")
            progress.advance(task_id)

        saved_as: dict[str, str | None] | None = None
        with report.item(ItemKind.FILE, project_id, INDEX_NAME):
            names = names_in(out)  # also with no files listed: a prune follows
            saved_as = {uuid: next(iter(_copies(names, uuid)), None) for uuid in files}
            self._save_index(out, files, saved_as)

        to_save = {**previous, **entries}
        if prune and saved_as is not None:
            missing = {
                _upload_name(uuid, _original_filename(uuid, files[uuid]))
                for uuid, filename in saved_as.items()
                if filename is None
            }
            self._prune(out, previous, entries, to_save, missing, report)
        _manifest.save(out, to_save)

    def _save(
        self, uuid: str, file: ProjectFileDict, out: Path, *, force: bool, report: PullReport
    ) -> str | None:
        """
        Make sure there is a copy of the file on disk, and return its name.

        None if claude.ai has no download for it, or refuses it for good, which is reported
        here. Any other failure raises, and so does a refusal when there's a copy already
        (with `force`): the file isn't left out then, it just couldn't be downloaded again.
        """
        copies = _copies(names_in(out), uuid)
        original_address = _original_address(file)
        address = original_address or _preview_address(file)
        if copies and (not force or address is None):
            report[copies[0]] = PullStatus.UNCHANGED
            return copies[0]
        if address is None:
            self._note_left_out(uuid, file, report)
            return None
        try:
            resp = self._t.download(CLAUDE_ORIGIN + address, timeout=_DOWNLOAD_TIMEOUT)
        except (ForbiddenError, RequestException) as exc:
            if copies or not is_refused_for_good(exc):
                raise
            # The report says the same whatever the reason: only this line has the status.
            refusal = NotSaved.from_error(ItemKind.FILE, uuid, _original_filename(uuid, file), exc)
            log_frames(refusal, exc)
            self._note_left_out(uuid, file, report)
            return None

        content_type = resp.headers.get("content-type", "")
        filename = _original_filename(uuid, file)
        # The size is the only proof that this is the upload and not something made from it.
        if original_address is None or len(resp.content) != file.get("size_bytes"):
            if not resp.content or media_type(content_type) == _ERROR_PAGE_TYPE:
                raise ValueError("claude.ai answered with something that isn't the file")
            if copies and not _is_converted(copies[0]):
                report[copies[0]] = PullStatus.UNCHANGED
                return copies[0]
            filename += _CONVERTED_MARK + suffix_for(content_type)

        save_download(out / filename, resp.content)
        for copy in copies:
            # Not by name: on some filesystems two spellings are the same file.
            if stat_if_there(out / copy) is not None and not (out / copy).samefile(out / filename):
                (out / copy).unlink()
        report[filename] = PullStatus.UPDATED if copies else PullStatus.CREATED
        return filename

    @staticmethod
    def _note_left_out(uuid: str, file: ProjectFileDict, report: PullReport) -> None:
        kind = plain_type(file.get("file_kind"))
        # The report is printed and logged, so a name must not carry control characters.
        name = "".join(
            char if char.isprintable() else char.encode("unicode_escape").decode()
            for char in _real_name(file) or "unnamed"
        )
        report.note_unrendered(Unrendered(uuid, name, UnrenderedPart.PROJECT_FILE, kind, 1))

    @staticmethod
    def _save_index(
        out: Path, files: dict[str, ProjectFileDict], saved_as: dict[str, str | None]
    ) -> None:
        """Write the index in an order of its own, so it only changes when the files do."""
        ordered = sorted(files, key=lambda uuid: (_real_name(files[uuid]), uuid))
        index = render_file_index(
            IndexedFile(
                name=_real_name(files[uuid]),
                saved_as=(filename := saved_as[uuid]),
                converted=filename is not None and _is_converted(filename),
            )
            for uuid in ordered
        )
        save_text(out / INDEX_NAME, index)

    @staticmethod
    def _prune(
        out: Path,
        previous: dict[str, _manifest.ManifestEntry],
        entries: dict[str, _manifest.ManifestEntry],
        to_save: dict[str, _manifest.ManifestEntry],
        missing: Collection[str],
        report: PullReport,
    ) -> None:
        """
        Delete the copies of files gone from the web, dropping them from `to_save`.

        `missing` has the names of the listed files without a copy. A file uploaded again
        gets a new uuid, so until its new copy is saved the old one is the last good one.
        """

        def held(uuid: str, filename: str, exc: OSError) -> None:
            report.fail(item_failure(ItemKind.FILE, uuid, filename, exc))

        for uuid, filename in _manifest.prune_targets(
            previous, entries, directory=out, on_held=held
        ):
            if _upload_name(uuid, filename) in missing:
                continue
            (out / filename).unlink(missing_ok=True)
            report[filename] = PullStatus.DELETED
            if uuid not in entries:
                to_save.pop(uuid, None)

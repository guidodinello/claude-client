"""Sidecar manifest for incremental, prunable pulls.

Lives inside each pulled directory so it travels with the mirror (and gets committed
alongside it in a git-versioned backup). Keyed by remote uuid rather than filename so a
deleted or renamed item's local path stays recoverable even when the filename scheme
only disambiguates on collision (see `docs.py::_resolve_doc_filenames`).
"""

import json
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from logger import get_logger

from ._files import stat_if_there
from ._outcome import stops_run
from .exceptions import NotFoundError

logger = get_logger(__name__)

MANIFEST_NAME = ".claude-pull-manifest.json"


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """
    `updated_at` is the remote change token of what's on disk: a date, or a melange version.
    `None` gets the item fetched by the next run: claude.ai sent no token, or it's a memory
    file that failed in a forced pull. `""` means something else: the pull has no use for one
    (docs, files, projects), or an image of that conversation failed to download.

    The last two are only used by conversation pulls, and `None` anywhere else.

    `attachments` has the paths (relative to the pulled directory) of the images saved for
    that conversation, `()` if it has none.

    `render_version` is the `render.RENDER_VERSION` its markdown was written with. Without
    one, or with a lower one, the conversation is fetched by the next run. Either an older
    client wrote it and left content out, or it's `None` because the conversation came with a
    part missing, or failed in a forced pull, or while it shared its file with another one.

    Adding a field here makes older clients read the whole manifest as corrupt (see `load`).
    """

    filename: str
    updated_at: str | None = None
    attachments: tuple[str, ...] | None = None
    render_version: int | None = None


def stays_inside(directory: Path, name: object) -> bool:
    """
    True if `name` is a relative path to something inside `directory`.

    A pull writes and deletes what the manifest names, and the manifest is a file anyone can
    edit. An empty name or "." is the directory itself, so it isn't inside. Neither is what's
    behind a link to somewhere else. `name` may be such a link itself, since deleting a link
    doesn't follow it, and `directory` may be reached through one.
    """
    if not isinstance(name, str) or "\0" in name:
        return False
    path = Path(name)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        return False
    return (directory / path).parent.resolve().is_relative_to(directory.resolve())


def load(directory: Path) -> dict[str, ManifestEntry]:
    """
    Load the manifest for a pulled directory. Returns {} if absent or corrupt.

    An entry whose file name is unsafe (see `stays_inside`) is left out, and only that one.
    The keys aren't checked, since memory's start with "/": check one before using it as a path.
    """
    path = directory / MANIFEST_NAME
    if stat_if_there(path) is None:
        return {}
    backup = path.with_name(path.name + ".corrupt")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"expected an object, got {type(raw).__name__}")
        safe = {
            uuid: entry
            for uuid, entry in raw.items()
            if isinstance(entry, dict) and stays_inside(directory, entry.get("filename"))
        }
        entries = {uuid: _entry_from_json(entry) for uuid, entry in safe.items()}
    except (ValueError, TypeError) as exc:  # invalid UTF-8 and JSON are both a ValueError
        path.replace(backup)
        logger.error(
            "Corrupt pull manifest (%s), backed up to %s and starting fresh (loses"
            " incremental pull/prune tracking for this directory until the next full pull)",
            exc,
            backup,
        )
        return {}
    if len(entries) < len(raw):
        shutil.copyfile(path, backup)
        logger.error(
            "Ignoring %d pull manifest entries without a safe file name, copied to %s: %s",
            len(raw) - len(entries),
            backup,
            ", ".join(repr(uuid) for uuid in raw if uuid not in entries),
        )
    return entries


def has_a_backup(directory: Path) -> bool:
    """
    True if something was pulled into `directory` before. Only looks: unlike `load`, it
    leaves a corrupt manifest where it is, and counts it, since something wrote it.
    """
    try:
        return json.loads((directory / MANIFEST_NAME).read_bytes()) != {}
    except FileNotFoundError:
        return False
    except ValueError:
        return True


def check_no_orgs(directory: Path, unreadable: Sequence[str]) -> None:
    """
    For a pull that found no organization to list, so it knows nothing about what's on the
    web: raise if `directory` has a backup, which is suspicious, else only warn.

    Either way the pull must end there. Going on would read as "everything was deleted".
    """
    problem = "This account has no organization with chats"
    if unreadable:
        problem += f" that could be read (couldn't read: {', '.join(unreadable)})"
    if has_a_backup(directory):
        raise NotFoundError(f"{problem}, but {directory} has a backup. Nothing was changed.")
    logger.warning("%s: nothing to pull into %s", problem, directory)


def _entry_from_json(raw: dict[str, Any]) -> ManifestEntry:
    entry = ManifestEntry(**raw)
    if entry.attachments is None:
        return entry
    return replace(entry, attachments=tuple(entry.attachments))


def _entry_to_json(entry: ManifestEntry) -> dict[str, Any]:
    # Omit unset fields so docs/projects manifests stay byte-identical to what they were
    # before those fields existed (they're committed in git-versioned backups).
    return {key: value for key, value in asdict(entry).items() if value is not None}


def save(directory: Path, entries: dict[str, ManifestEntry]) -> None:
    """Write the manifest atomically (write to a temp file, then rename over it)."""
    path = directory / MANIFEST_NAME
    payload = {uuid: _entry_to_json(entry) for uuid, entry in entries.items()}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def prune_targets(
    previous: dict[str, ManifestEntry],
    current: dict[str, ManifestEntry],
    listed: Mapping[str, str] | None = None,
    *,
    directory: Path,
    on_held: Callable[[str, str, OSError], None],
) -> list[tuple[str, str]]:
    """
    (uuid, filename) pairs from a prior manifest that no longer belong to any uuid in
    `current`.

    `current` must contain only what has to stay: the uuids confirmed present this run
    (fetched, skipped-as-unchanged, or carried forward after a fetch failure), plus the ones
    that weren't listed because their organization was skipped, or may have been
    (`_org_record.entries_to_keep`). Without those, a skipped organization's backup would be
    pruned. It's NOT the full manifest to be saved, which may also carry forward stale entries
    for uuids absent from the remote list entirely (see callers). Covers both genuine
    deletions (uuid absent from `current`) and renames (uuid still present but resolved to a
    different filename this run — the old filename is now an orphan). Never returns a filename
    that some *other* uuid claims in `current`: that guards against pruning a file that
    was just written under a reused/colliding name (e.g. a freed filename picked up by
    a new doc, or a slugify collision across orgs).

    `listed` maps the uuid of every item in this run's remote listing to the filename it
    should have. If the item wasn't saved, that filename is never returned either,
    whatever uuid `previous` has it under: the file may be the item's last good copy (a
    doc pushed again gets a new uuid under the same name). Those names are compared
    ignoring case, since on some filesystems they are the same file. A pull whose items
    can fail must pass it.

    `directory` is where the files, or folders, are. A filename is never returned if it's
    another name of one in `current`: some filesystems ignore case, take "ß" for "ss", or
    give back an accented name in another form, and deleting the "old" name would delete it.

    If a name can't be looked at, so can't be compared, nothing that might be the same file
    is returned: `on_held` is told the uuid, filename and error of each one held back. An
    error that stops the run is raised.
    """
    current_filenames = {entry.filename for entry in current.values()}
    # Not saved: no entry this run, or still the one carried over from the last run.
    unsaved_filenames = {
        filename.casefold()
        for uuid, filename in (listed or {}).items()
        if current.get(uuid) == previous.get(uuid)
    }
    targets = []
    for uuid, entry in previous.items():
        current_entry = current.get(uuid)
        if current_entry is not None and current_entry.filename == entry.filename:
            continue
        if entry.filename in current_filenames:
            continue
        if entry.filename.casefold() in unsaved_filenames:
            continue
        targets.append((uuid, entry.filename))
    if not targets:
        return targets
    try:
        kept = {identity(directory / filename) for filename in current_filenames} - {None}
    except OSError as exc:  # any target might be the name that couldn't be looked at
        if stops_run(exc):
            raise
        for uuid, filename in targets:
            on_held(uuid, filename, exc)
        return []
    unclaimed = []
    for uuid, filename in targets:
        try:
            if identity(directory / filename) not in kept:
                unclaimed.append((uuid, filename))
        except OSError as exc:
            if stops_run(exc):
                raise
            on_held(uuid, filename, exc)
    return unclaimed


def identity(path: Path) -> tuple[int, int] | None:
    """
    What two names of one file or folder share, None if there's nothing at `path`.

    It's that of what a link points to, so a folder reached through one counts as that
    folder. It's the link's own if that can't be had: a loop, a missing target.
    """
    try:
        found = path.stat()
    except OSError as exc:
        if stops_run(exc):
            raise
        try:
            found = path.lstat()
        except FileNotFoundError, NotADirectoryError:
            return None
    return found.st_dev, found.st_ino

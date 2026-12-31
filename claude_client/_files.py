"""Writing what was pulled to disk."""

import errno
import mimetypes
import os
from contextlib import suppress
from pathlib import Path
from stat import S_IMODE

from ._outcome import PullStatus, printable, stops_run

_UNKNOWN_SUFFIX = ".bin"
# Short and fixed: added to the real name, it would make a long one too long for the disk.
# Only one thread writes to a directory at a time, so it can't clash.
_TEMP_NAME = ".claude-pull.part"

_OWNER_READ_WRITE = 0o600
_NEW_FILE_MODE = 0o666  # less the umask, like any new file

# The errors that mean there's nothing at a path. Any other means it couldn't be looked at.
_NOTHING_THERE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def stat_if_there(path: Path) -> os.stat_result | None:
    """
    `path.stat()`, or None if there's nothing there. Raises if it couldn't be looked at.

    Since Python 3.14, `Path.exists`, `is_file` and `is_dir` answer False for any error.
    Where a wrong "no" would overwrite, forget or skip something, use this instead.
    """
    try:
        return path.stat()
    except OSError as exc:
        if exc.errno in _NOTHING_THERE:
            return None
        raise
    except ValueError:  # a NUL byte: no file can have that name
        return None


def is_there(path: Path) -> bool:
    """
    True if anything is at `path`, a link too, which isn't followed. Raises if it couldn't
    be looked at. Where a link to nothing must not be taken for nothing, use this.
    """
    try:
        path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return False
    return True


def names_in(directory: Path) -> list[str]:
    """
    The names in a folder, none if there's no folder there. Raises if it couldn't be listed.

    `Path.glob` drops that error, also halfway, and answers as if nothing was there.
    """
    try:
        entries = os.scandir(directory)
    except FileNotFoundError, NotADirectoryError:  # only here: later, the listing was cut
        return []
    with entries:
        return [entry.name for entry in entries]


def _write(dest: Path, data: bytes) -> None:
    """
    Write via a temp file then a rename, so `dest` is never half written: it's the old
    file or the new one. The temp file is dot-prefixed: no search for a copy finds it.

    A file that is replaced keeps its permissions, plus the owner's to read and write it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    old = stat_if_there(dest)
    mode = None if old is None else S_IMODE(old.st_mode) | _OWNER_READ_WRITE
    tmp = dest.with_name(_TEMP_NAME)
    tmp.unlink(missing_ok=True)
    try:
        # Created, never opened: a link left there would lead the write somewhere else.
        tmp.touch(mode=mode or _NEW_FILE_MODE, exist_ok=False)
        tmp.write_bytes(data)
        if mode is not None:
            tmp.chmod(mode)  # what the umask took away
        tmp.replace(dest)
    except BaseException:
        with suppress(OSError):  # the first error is the one worth raising
            tmp.unlink(missing_ok=True)
        raise


def _already_has(dest: Path, data: bytes) -> bool:
    """True if `dest` holds `data`. A file that can't be read doesn't, so it's replaced."""
    try:
        return dest.read_bytes() == data
    except OSError as exc:
        if stops_run(exc):
            raise
        return False


def save_text(dest: Path, content: str, *, force: bool = False) -> PullStatus:
    """
    Write `content` to `dest` unless it's already there, and return the pull status:
    "created", "updated" or "unchanged" (never with force=True).

    Half an emoji is written as its escape (see `printable`). Any other text is written as
    it came. Compares bytes, so a local file that isn't valid UTF-8 is replaced instead of raising.
    """
    data = printable(content).encode("utf-8")
    existed = stat_if_there(dest) is not None
    if existed and not force and _already_has(dest, data):
        return PullStatus.UNCHANGED
    _write(dest, data)
    return PullStatus.UPDATED if existed else PullStatus.CREATED


def save_download(dest: Path, content: bytes) -> None:
    """Write a downloaded file. If it exists, it was fully downloaded (see `_write`)."""
    _write(dest, content)


def media_type(content_type: str) -> str:
    """The media type of a content-type header, without its parameters."""
    return content_type.split(";")[0].strip().lower()


def suffix_for(content_type: str) -> str:
    """The file extension for a content-type header."""
    return mimetypes.guess_extension(media_type(content_type)) or _UNKNOWN_SUFFIX

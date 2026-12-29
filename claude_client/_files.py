"""Writing what was pulled to disk."""

import mimetypes
from contextlib import suppress
from pathlib import Path

from ._outcome import printable, stops_run

_UNKNOWN_SUFFIX = ".bin"
# Short and fixed: added to the real name, it would make a long one too long for the disk.
# Only one thread writes to a directory at a time, so it can't clash.
_TEMP_NAME = ".claude-pull.part"


def _write(dest: Path, data: bytes) -> None:
    """
    Write via a temp file then a rename, so `dest` is never half written: it's the old
    file or the new one. The temp file is dot-prefixed: no search for a copy finds it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(_TEMP_NAME)
    try:
        tmp.write_bytes(data)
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


def save_text(dest: Path, content: str, *, force: bool = False) -> str:
    """
    Write `content` to `dest` unless it's already there, and return the pull status:
    "created", "updated" or "unchanged" (never with force=True).

    Half an emoji is written as its escape (see `printable`). Any other text is written as
    it came. Compares bytes, so a local file that isn't valid UTF-8 is replaced instead of raising.
    """
    data = printable(content).encode("utf-8")
    existed = dest.exists()
    if existed and not force and _already_has(dest, data):
        return "unchanged"
    _write(dest, data)
    return "updated" if existed else "created"


def save_download(dest: Path, content: bytes) -> None:
    """Write a downloaded file. If it exists, it was fully downloaded (see `_write`)."""
    _write(dest, content)


def media_type(content_type: str) -> str:
    """The media type of a content-type header, without its parameters."""
    return content_type.split(";")[0].strip().lower()


def suffix_for(content_type: str) -> str:
    """The file extension for a content-type header."""
    return mimetypes.guess_extension(media_type(content_type)) or _UNKNOWN_SUFFIX

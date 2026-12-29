"""Writing what was pulled to disk."""

import mimetypes
from pathlib import Path

_UNKNOWN_SUFFIX = ".bin"


def save_text(dest: Path, content: str, *, force: bool = False) -> str:
    """
    Write `content` to `dest` unless it's already there, and return the pull status:
    "created", "updated" or "unchanged" (never with force=True).

    Encodes before opening the file: `Path.write_text` truncates first, so text that
    can't be encoded (half an emoji) would empty the good copy. Compares bytes, so a
    local file that isn't valid UTF-8 is replaced instead of raising.
    """
    data = content.encode("utf-8")
    existed = dest.exists()
    if existed and not force and dest.read_bytes() == data:
        return "unchanged"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return "updated" if existed else "created"


def save_download(dest: Path, content: bytes) -> None:
    """
    Write a downloaded file via a temp file then a rename, so "the file exists" reliably
    means "fully downloaded". The temp file is dot-prefixed: no search for a copy finds it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.part")
    tmp.write_bytes(content)
    tmp.replace(dest)


def media_type(content_type: str) -> str:
    """The media type of a content-type header, without its parameters."""
    return content_type.split(";")[0].strip().lower()


def suffix_for(content_type: str) -> str:
    """The file extension for a content-type header."""
    return mimetypes.guess_extension(media_type(content_type)) or _UNKNOWN_SUFFIX

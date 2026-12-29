"""Writing pulled text to disk."""

from pathlib import Path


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

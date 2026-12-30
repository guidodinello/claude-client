"""What happened to each item of a pull, and the one rule for what stops a run.

Every pull fills a `PullReport`. `stops_run` is the only place that decides whether an
error costs one item or the whole run; nothing else catches errors by type for that.
"""

from __future__ import annotations

import errno
import traceback
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import Any

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from ._answers import RefusedAnswerError
from .exceptions import AuthError, ForbiddenError

logger = get_logger(__name__)

# The disk itself is unusable, so every later item would fail the same way.
_UNUSABLE_DISK = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE}
)


class PullStatus(StrEnum):
    """What a pull did with one item: a value in its `PullReport`."""

    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    DELETED = "deleted"
    NOT_SAVED = "not_saved"
    CONTENT_MISSING = "content_missing"
    FAILED = "failed"
    REJECTED = "rejected"

    def __repr__(self) -> str:
        """A string's, so a printed report reads `{'a.md': 'created'}`."""
        return repr(self.value)


SAVED_STATUSES = frozenset({PullStatus.CREATED, PullStatus.UPDATED, PullStatus.UNCHANGED})


class ItemKind(StrEnum):
    PROJECT = "project"
    DOC = "doc"
    CONVERSATION = "conversation"
    IMAGE = "image"
    MEMORY = "memory"
    FILE = "file"
    ORGANIZATION = "organization"  # skipped as a whole: nothing in it was asked for


class FailureCause(StrEnum):
    FORBIDDEN = "forbidden"
    HTTP = "http"
    NETWORK = "network"
    MALFORMED = "malformed"
    LOCAL_FILE = "local_file"
    CONTENT_MISSING = "content_missing"
    UNSAFE_PATH = "unsafe_path"
    LISTING_GONE = "listing_gone"


class UnrenderedPart(StrEnum):
    """
    The kinds of thing an `Unrendered` can be about: `PROJECT_FILE` is a file uploaded to a
    project, the others are parts of a conversation.
    """

    BLOCK = "block"
    RESULT_ITEM = "tool result item"
    ATTACHMENT = "attachment"
    FILE = "file"
    IMAGE = "image"
    MESSAGE = "message"
    PROJECT_FILE = "project file"


class MessageGap(StrEnum):
    """What a message is reported for: the `type` of an `Unrendered` about a message."""

    ORPHAN = "orphan"
    MALFORMED = "malformed"
    WITHOUT_CONTENT = "without_content"


_MESSAGE_GAP_REASONS = {
    MessageGap.ORPHAN: "with a missing parent, shown at the end",
    MessageGap.MALFORMED: "with a missing parent and malformed content, not fully shown",
    MessageGap.WITHOUT_CONTENT: "that came without content",
}


def stops_run(exc: Exception) -> bool:
    """
    True if `exc` must stop the whole run; False if it only costs the item at hand.

    An expired token, a Cloudflare block, an unusable disk and running out of memory
    stop the run. Anything else, including an error nobody foresaw, is about one item.
    """
    if isinstance(exc, ForbiddenError):
        return False
    # RequestException is an OSError too, so it must be ruled out before reading errno.
    if isinstance(exc, OSError) and not isinstance(exc, RequestException):
        return exc.errno in _UNUSABLE_DISK
    return isinstance(exc, (AuthError, MemoryError))


def is_refused_for_good(exc: Exception) -> bool:
    """
    True if asking again won't help: claude.ai says the item is forbidden or gone.

    A 403 that isn't recognisably claude.ai's own may be a passing block, so it's not.
    """
    if isinstance(exc, ForbiddenError):
        return exc.by_claude
    return isinstance(exc, RequestException) and getattr(exc.response, "status_code", None) in (
        HTTPStatus.NOT_FOUND,
        HTTPStatus.GONE,
    )


def _describe(exc: Exception) -> tuple[FailureCause, str]:
    """
    The cause and a short detail for a failed item.

    Built only from codes and class names. `str(exc)` can quote a URL, a header or the
    content being processed, so it never goes in here.
    """
    name = (ValueError if isinstance(exc, RefusedAnswerError) else type(exc)).__name__
    if isinstance(exc, ForbiddenError):
        return FailureCause.FORBIDDEN, str(HTTPStatus.FORBIDDEN.value)
    if isinstance(exc, RequestException):
        status = getattr(exc.response, "status_code", None)
        if isinstance(status, int) and status >= HTTPStatus.BAD_REQUEST:
            return FailureCause.HTTP, str(int(status))
        return FailureCause.NETWORK, f"{name}, curl {int(exc.code)}" if exc.code else name
    if isinstance(exc, OSError):
        return FailureCause.LOCAL_FILE, errno.errorcode.get(exc.errno or 0, name)
    return FailureCause.MALFORMED, name


def printable(text: str) -> str:
    """`text` with anything UTF-8 can't encode escaped, so writing it anywhere can't fail."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


@dataclass(frozen=True, slots=True)
class NotSaved:
    """
    One item a pull was asked for and could not save.

    `id` is the remote uuid (or `{org_id}{path}` for memory), `name` the key it has in
    the pull's results. The exception itself isn't kept: some hold the full text.
    """

    kind: ItemKind
    id: str
    name: str
    cause: FailureCause
    detail: str = ""

    @classmethod
    def from_error(cls, kind: ItemKind, id: str, name: str, exc: Exception) -> NotSaved:
        return cls(kind, id, name, *_describe(exc))

    @property
    def reason(self) -> str:
        """Short and safe to log: never carries a token, a cookie or any content."""
        cause = self.cause.replace("_", " ")
        return f"{cause} ({self.detail})" if self.detail else cause

    def __str__(self) -> str:
        """One printable line: the kind, the name, the id if it adds anything, the reason."""
        item = self.name if self.id == self.name else f"{self.name} [{self.id}]"
        return printable(f"{self.kind} {item}: {self.reason}")


@dataclass(frozen=True, slots=True)
class Unrendered:
    """
    Something that isn't on disk as it is on claude.ai, though nothing failed: it can't be
    shown or downloaded, or it's shown out of place.

    For a conversation, `id` is its uuid and `name` its key in the pull's results. The
    conversation itself was saved, and its markdown has each part or a mark for it. One of
    these stands for every part of the same kind and type: `count` says how many.

    For a file uploaded to a project (`PROJECT_FILE`), `id` is the file's uuid and `name`
    what it's called on claude.ai. Its mark is in the `index.md` of the project's `files/`.

    `type` is what claude.ai calls the part, or "unknown" if that isn't a plain name. For a
    message it's a `MessageGap`.
    """

    id: str
    name: str
    part: UnrenderedPart
    type: str
    count: int

    @property
    def reason(self) -> str:
        """Short and safe to log: never carries any content."""
        match self.part:
            case UnrenderedPart.MESSAGE:
                return f"{self.count} message(s) {_MESSAGE_GAP_REASONS[MessageGap(self.type)]}"
            case UnrenderedPart.IMAGE:
                return f"{self.count} image(s) that could not be downloaded from claude.ai"
            case UnrenderedPart.PROJECT_FILE:
                return f'file of type "{self.type}" that could not be downloaded from claude.ai'
        return f'{self.count} {self.part}(s) of type "{self.type}" not shown'

    def __str__(self) -> str:
        return printable(f"{self.name} [{self.id}]: {self.reason}")


def log_frames(what: object, exc: Exception) -> None:
    """
    Log at debug where an error that goes no further happened: frames only, because the
    message can hold content (see `_describe`).
    """
    frames = "".join(traceback.format_tb(exc.__traceback__))
    logger.debug("Where it failed: %s\n%s", what, frames)


def item_failure(kind: ItemKind, id: str, name: str, exc: Exception) -> NotSaved:
    """
    Turn an error into one item's failure, or raise it again if it stops the run.

    Since the error goes no further, its frames are logged (see `log_frames`).
    """
    if stops_run(exc):
        raise exc
    failure = NotSaved.from_error(kind, id, name, exc)
    log_frames(failure, exc)
    return failure


class PullReport(dict[str, str]):
    """
    What a pull did: `{name: status}`, plus `not_saved` for what it couldn't save.

    `not_saved` is the complete list, by remote id. Two items can share a name, and then
    the dict only shows the last one.

    `unrendered` lists what's incomplete or out of place though nothing failed. What a
    conversation has of that is listed by the run that renders it, not by later ones that
    skip it as unchanged. A project's file that can't be downloaded is listed by every run.
    """

    def __init__(self) -> None:
        super().__init__()
        self.not_saved: list[NotSaved] = []
        self.unrendered: list[Unrendered] = []

    def fail(self, item: NotSaved, *, status: PullStatus = PullStatus.NOT_SAVED) -> None:
        logger.warning("Could not save %s", item)
        self[item.name] = status
        self.not_saved.append(item)

    def note_unrendered(self, item: Unrendered) -> None:
        logger.warning("Incomplete or out of place: %s", item)
        self.unrendered.append(item)

    @contextmanager
    def item(
        self, kind: ItemKind, id: str, name: str, *, status: PullStatus = PullStatus.NOT_SAVED
    ) -> Iterator[None]:
        """
        Run the block for one item. An error in it is reported and swallowed, unless it
        stops the run. Record success as the block's last step, so a failure can't leave it.
        """
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - one item's error; item_failure re-raises a stop
            self.fail(item_failure(kind, id, name, exc), status=status)


def listed_id(entry: Mapping[str, Any], key: str = "uuid") -> str:
    """
    The id of an entry in a remote listing.

    An entry without one makes the listing itself unusable: the item can't be named, and
    pruning around it could delete its file.
    """
    value = entry.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"claude.ai listed an entry without a {key}")
    return value

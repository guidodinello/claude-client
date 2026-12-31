"""Checks on claude.ai's answers, only for what decides what gets overwritten or deleted.

A missing field isn't an empty one. Read as empty, it would replace a good copy, or let a prune
delete it, while the run reports success. Anything else in an answer is left unchecked, so a new
or odd field never fails a pull.
"""

from __future__ import annotations

from typing import Any, NoReturn

from logger import get_logger

logger = get_logger(__name__)


class RefusedAnswerError(ValueError):
    """
    What `refuse` raises, so that a caller can tell it from any other ValueError.

    Internal: to everyone else it's a ValueError, and a failed item's reason calls it that.
    """


class OrgsRefusedError(RefusedAnswerError):
    """
    The organizations aren't a list of objects, or none with chat could be read. These are
    failures of the whole account, so `push_many` raises them instead of counting them against
    a file.
    """


def refuse(problem: str, error: type[RefusedAnswerError] = RefusedAnswerError) -> NoReturn:
    """
    Log `problem` and raise it as a ValueError (an `error`).

    It's logged because an item's failure only keeps the error's class name. Write it in our own
    words, never quoting the answer: it ends up in logs and notifications.
    """
    logger.warning("%s", problem)
    raise error(problem)


def must_be_list(
    value: object, what: str, error: type[RefusedAnswerError] = RefusedAnswerError
) -> list[Any]:
    """`value`, or an `error` if it isn't a list. `what` is what claude.ai was asked for."""
    if not isinstance(value, list):
        refuse(f"claude.ai sent {what}, but not as a list", error)
    return value


def must_have(answer: object, key: str, what: str) -> Any:
    """`answer[key]`, which can be null or empty, or a ValueError if the key isn't there."""
    if not isinstance(answer, dict):
        refuse(f"claude.ai sent {what}, but not as an object")
    if key not in answer:
        refuse(f'claude.ai sent {what} without "{key}"')
    return answer[key]

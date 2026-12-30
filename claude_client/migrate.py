"""Migrate a project's content from one Claude.ai account/org to another."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from rich.progress import track

from ._outcome import FailureCause, ItemKind, NotSaved, PullReport, item_failure, listed_id
from .client import ClaudeClient
from .models import DocDict, MigrationResult
from .render import (
    UNTITLED,
    conversation_filename,
    conversation_title,
    render_conversation,
)

_MEMORY_NAME = "Project Memory (migrated)"
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]*$")


def _oldest_first(listing: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(listing, key=lambda item: (item.get("created_at") or "", listed_id(item)))


def _doc_names(doc: Mapping[str, Any]) -> tuple[str, str, str]:
    """A doc's uuid, the name it has, and that name with its uuid before the extension."""
    uuid = listed_id(doc)
    name = doc.get("file_name") or uuid
    extension = _EXTENSION.search(name)
    cut = extension.start() if extension else len(name)
    return uuid, name, f"{name[:cut]}-{uuid}{name[cut:]}"


def _appended_names(uuid: str, name: str) -> tuple[str, str, str]:
    """The same for what isn't a file: a title can have dots, so the uuid goes at the end."""
    return uuid, name, f"{name}-{uuid}"


def _choose_names(
    wanted: Sequence[tuple[str, str, str]], at_dest: Sequence[DocDict]
) -> dict[str, str]:
    """
    The name each item gets at the destination, so that no upload replaces another one.

    `wanted` has (uuid, name, name with the uuid) for every item, in order of preference: of
    those with one name, the first keeps it. Names are compared without surrounding spaces,
    in case claude.ai trims them.
    """
    spellings: defaultdict[str, list[str]] = defaultdict(list)
    for doc in at_dest:
        if isinstance(name := doc.get("file_name"), str):
            spellings[name.strip()].append(name)
    reserved = {with_uuid.strip() for _, _, with_uuid in wanted}
    taken: set[str] = set()
    names = {}
    for uuid, name, with_uuid in wanted:
        key = name.strip()
        if (
            with_uuid.strip() in spellings  # an earlier run already put it there
            or len(spellings.get(key, ())) > 1  # no telling which of them is its copy
            or key in taken
            or key in reserved
        ):
            name, key = with_uuid, with_uuid.strip()
        taken.add(key)
        there = spellings.get(key)
        # `push_content` compares exactly, so it needs the spelling the destination has.
        names[uuid] = there[0] if there and name not in there else name
    return names


def _choose_names_over_old_copies(
    wanted: Sequence[tuple[str, str, str]],
    wanted_before: Sequence[tuple[str, str, str]],
    at_dest: Sequence[DocDict],
) -> dict[str, str]:
    """
    `_choose_names`, for a destination an earlier version may have migrated into.

    An item whose doc is there under its old name keeps it, so it's replaced and not left as a
    second copy, unless another item of this run has that name. Those are settled first, so
    that the rest can't take each other's docs because of a name they no longer need.
    """
    there = {doc.get("file_name") for doc in at_dest}
    claimed = set(_choose_names(wanted, at_dest).values())
    kept = {
        uuid: old
        for uuid, old in _choose_names(wanted_before, at_dest).items()
        if old in there and old not in claimed
    }
    rest = [item for item in wanted if item[0] not in kept]
    return _choose_names(rest, at_dest) | kept


def migrate_project(
    source: ClaudeClient,
    source_project_id: str,
    dest: ClaudeClient,
    dest_project_id: str,
    *,
    include_conversations: bool = True,
    include_memory: bool = True,
) -> MigrationResult:
    """
    Copy a project's docs, metadata, conversations, and memory into another project.

    Conversations can't be recreated as live chats through the API, so they're
    uploaded as knowledge docs. Memory is auto-generated with no write endpoint, so
    it's likewise uploaded as a doc snapshot rather than restored as live memory.

    Uses upsert semantics throughout, so re-running is safe and won't duplicate docs, unless
    an earlier run was cut off between creating a replacement and deleting the old doc. That
    leaves two docs with one name: later runs touch neither and write under the uuid name, and
    the two are for the owner to delete.

    No two items of one run get the same name. Of the docs, conversations and memory that
    would, the oldest doc keeps it (else the oldest conversation) and each of the others gets
    its uuid added, which it then keeps on later runs. So does every one of them if the
    destination already has two docs with that name, and neither of those is touched.

    Between runs, an item can still replace another one's copy: if that one was deleted at
    the source or came from another source project, or if the name changed hands, say to an
    older conversation that was moved into the project.

    Returns a summary count per category. A conversation that can't be fetched or rendered, or
    that comes with nothing to show because its content is missing, is left out and listed in
    the result's `not_saved`, unless the error stops the run (an expired token, a Cloudflare
    block). So is a doc that comes without its content, which would replace a good one in the
    destination, and a description, instructions or memory missing from the answer (an empty one
    is normal, and isn't listed). A failed upload always raises.

    Does no org scoping of its own — `source` and `dest` must already be pinned to
    the org that owns their respective project (e.g. via `ClaudeClient.for_project`
    or `.scoped`). On a multi-org account, passing unpinned clients raises
    `AmbiguousOrgError` from the first project-scoped call.
    """
    counts = MigrationResult()
    report = PullReport()

    project = source.projects.get(source_project_id)
    for key, name in (("description", "description"), ("prompt_template", "instructions")):
        if key not in project:
            missing = FailureCause.CONTENT_MISSING
            report.fail(NotSaved(ItemKind.PROJECT, source_project_id, name, missing))
    description = project.get("description") or None
    instructions = project.get("prompt_template") or None

    # Every name is chosen before the first write, from the listings alone: an item that then
    # fails to download still holds its name, so no other one takes it.
    docs = source.docs.list(source_project_id)
    convs = source.conversations.list(source_project_id) if include_conversations else []
    wanted = [_doc_names(doc) for doc in _oldest_first(docs)]
    # An earlier version put a null or empty title in the name as it was ("Conversation - None").
    wanted_before = list(wanted)
    for conv in _oldest_first(convs):
        uuid = listed_id(conv)
        title = conversation_title(conv) or UNTITLED
        wanted.append(_appended_names(uuid, f"Conversation - {title}"))
        wanted_before.append(_appended_names(uuid, f"Conversation - {conv.get('name', UNTITLED)}"))
    if include_memory:
        memory_names = _appended_names(source_project_id, _MEMORY_NAME)
        wanted.append(memory_names)
        wanted_before.append(memory_names)
    names = _choose_names_over_old_copies(wanted, wanted_before, dest.docs.list(dest_project_id))

    if description is not None or instructions is not None:
        # The API rejects a PUT with no fields ("must update at least one field"),
        # so skip the call entirely when the source has nothing to copy.
        dest.projects.update(dest_project_id, description=description, instructions=instructions)

    for meta in track(docs, description="Migrating docs…"):
        uuid = meta["uuid"]
        doc = source.docs.get(source_project_id, uuid)
        content = doc.get("content")
        if content is None:
            name = meta.get("file_name") or uuid
            report.fail(NotSaved(ItemKind.DOC, uuid, name, FailureCause.CONTENT_MISSING))
            continue
        dest.docs.push_content(dest_project_id, content, names[uuid])
        counts["docs"] += 1

    if include_conversations:
        for conv_meta in track(convs, description="Migrating conversations…"):
            uuid = conv_meta["uuid"]
            try:
                rendered = render_conversation(source.conversations.get(uuid), {})
                if rendered.came_empty:
                    raise ValueError("claude.ai sent the conversation without its content")
            except Exception as exc:  # noqa: BLE001 - one chat's error; item_failure re-raises a stop
                name = conversation_filename(conv_meta)
                report.fail(item_failure(ItemKind.CONVERSATION, uuid, name, exc))
                continue
            dest.docs.push_content(dest_project_id, rendered.markdown, names[uuid])
            counts["conversations"] += 1

    if include_memory:
        answer = source.memory.get(source_project_id)
        memory = answer.get("memory")
        if "memory" not in answer:
            missing = FailureCause.CONTENT_MISSING
            report.fail(NotSaved(ItemKind.MEMORY, source_project_id, "Project Memory", missing))
        elif memory:
            dest.docs.push_content(dest_project_id, memory, names[source_project_id])
            counts["memory"] += 1

    counts.not_saved = report.not_saved
    return counts

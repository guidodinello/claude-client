"""Migrate a project's content from one Claude.ai account/org to another."""

from rich.progress import track

from ._outcome import FailureCause, ItemKind, NotSaved, PullReport, item_failure
from .client import ClaudeClient
from .models import MigrationResult
from .render import conversation_filename, conversation_to_markdown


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

    Uses upsert semantics throughout, so re-running is safe and won't duplicate docs.
    Returns a summary count per category. A conversation that can't be fetched is left out
    and listed in the result's `not_saved`, unless the error stops the run (an expired
    token, a Cloudflare block). So is a doc that comes without its content, which would
    replace a good one in the destination, and a memory missing from the answer. A failed
    upload always raises.

    Does no org scoping of its own — `source` and `dest` must already be pinned to
    the org that owns their respective project (e.g. via `ClaudeClient.for_project`
    or `.scoped`). On a multi-org account, passing unpinned clients raises
    `AmbiguousOrgError` from the first project-scoped call.
    """
    project = source.projects.get(source_project_id)
    description = project.get("description") or None
    instructions = project.get("prompt_template") or None
    if description is not None or instructions is not None:
        # The API rejects a PUT with no fields ("must update at least one field"),
        # so skip the call entirely when the source has nothing to copy.
        dest.projects.update(dest_project_id, description=description, instructions=instructions)

    counts = MigrationResult()
    report = PullReport()

    for meta in track(source.docs.list(source_project_id), description="Migrating docs…"):
        uuid = meta["uuid"]
        doc = source.docs.get(source_project_id, uuid)
        content = doc.get("content")
        if content is None:
            name = meta.get("file_name") or uuid
            report.fail(NotSaved(ItemKind.DOC, uuid, name, FailureCause.CONTENT_MISSING))
            continue
        dest.docs.push_content(dest_project_id, content, doc["file_name"])
        counts["docs"] += 1

    if include_conversations:
        convs = source.conversations.list(source_project_id)
        for conv_meta in track(convs, description="Migrating conversations…"):
            uuid = conv_meta["uuid"]
            try:
                conv = source.conversations.get(uuid)
            except Exception as exc:
                name = conversation_filename(conv_meta)
                report.fail(item_failure(ItemKind.CONVERSATION, uuid, name, exc))
                continue
            content = conversation_to_markdown(conv)
            file_name = f"Conversation - {conv.get('name', 'Untitled')}"
            dest.docs.push_content(dest_project_id, content, file_name)
            counts["conversations"] += 1

    if include_memory:
        answer = source.memory.get(source_project_id)
        memory = answer.get("memory")
        if "memory" not in answer:
            missing = FailureCause.CONTENT_MISSING
            report.fail(NotSaved(ItemKind.MEMORY, source_project_id, "Project Memory", missing))
        elif memory:
            dest.docs.push_content(dest_project_id, memory, "Project Memory (migrated)")
            counts["memory"] += 1

    counts.not_saved = report.not_saved
    return counts

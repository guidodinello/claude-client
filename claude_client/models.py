from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from ._outcome import ItemKind, NotSaved, PullReport, Unrendered


class OrgDict(TypedDict):
    uuid: str
    name: str
    capabilities: NotRequired[list[str] | None]


class ProjectDict(TypedDict):
    """
    archived_at is an ISO timestamp on archived projects (verified live on the list
    endpoint). Typed NotRequired and nullable because active projects may send null or
    omit it; read it through `is_archived()` rather than truthiness at call sites.
    """

    uuid: str
    name: str | None
    description: str
    prompt_template: str
    created_at: str
    updated_at: str
    archived_at: NotRequired[str | None]


def is_archived(project: ProjectDict) -> bool:
    """True if the project is archived on claude.ai (it still holds data and is listed)."""
    return bool(project.get("archived_at"))


class DocDict(TypedDict):
    """
    project_uuid and estimated_token_count are present on list()/get() responses (the
    docs list endpoint, verified live) but NotRequired because the create POST response
    (`DocsResource.create`) likely omits these server-computed fields.
    """

    uuid: str
    file_name: str
    content: NotRequired[str | None]
    created_at: str
    project_uuid: NotRequired[str]
    estimated_token_count: NotRequired[int]


class FileAssetDict(TypedDict):
    url: str


class ProjectFileDict(TypedDict):
    """
    A file uploaded to a project, which claude.ai keeps apart from its docs (verified live
    on 2026-12-29).

    What can be downloaded depends on `file_kind`. A "document" (a PDF) has its original at
    `document_asset`. An "image" only has a preview, converted to webp. A "blob" (a
    spreadsheet) has nothing: `path` is set, but no address that serves it is known.
    """

    file_kind: str
    file_name: str
    file_uuid: str
    size_bytes: int
    created_at: str
    document_asset: NotRequired[FileAssetDict | None]
    preview_asset: NotRequired[FileAssetDict | None]
    preview_url: NotRequired[str | None]


class ProjectImportDict(TypedDict):
    """Legacy-to-melange migration status of a project's memory."""

    status: str
    migrated_at: str | None
    withheld_reason: str | None


class MemoryDict(TypedDict):
    """
    Legacy memory endpoint response. Once a project's memory moved to melange
    (`project_import.status == "migrated"`, `project_memory_mode == "melange"`), the
    `memory`/`controls` fields are a frozen pre-migration snapshot; the live memory is
    the per-entry melange tree (see `MelangeEntryDict`).
    """

    memory: str
    controls: list[str]
    updated_at: str
    # Present but null on projects that were never migrated (verified live).
    project_import: NotRequired[ProjectImportDict | None]
    project_memory_mode: NotRequired[str | None]


class MelangeEntryDict(TypedDict):
    """
    One memory file from `melange/list` (metadata only, no content). Melange memory is
    org-wide and path-addressed: `/profile.md`, `/topics/x.md`,
    `/projects/{project_uuid}/topics/x.md`, ... `version` changes when the content does.
    """

    path: str
    size_bytes: int
    updated_at: str
    memory_id: str
    version: str
    display_name: str
    category_id: str | None
    display_path_segments: list[str]
    description: str
    project_uuid: str | None


class MelangeFileDict(TypedDict):
    """
    `melange/read` response: the entry's metadata plus `content`, the raw markdown file
    (YAML frontmatter included). `memory_id`/`description` come back empty here, so take
    them from `melange/list` instead. The parsed/derived fields are not typed.
    """

    path: str
    version: str
    updated_at: str
    content: str


class PaginationDict(TypedDict):
    total: int
    limit: int
    offset: int
    has_more: bool


@dataclass
class Page[T]:
    data: list[T]
    pagination: PaginationDict


class ConversationDict(TypedDict):
    uuid: str
    name: str | None
    summary: str
    model: str
    created_at: str
    updated_at: str
    is_starred: bool
    is_temporary: bool
    project_uuid: NotRequired[str | None]
    current_leaf_message_uuid: str


class ToolResultItemDict(TypedDict):
    """
    One item of a tool result's `content` list (verified live on 2026-12-29). Besides
    `text`: `knowledge` has a title and a url, `local_resource` a name and a file_path,
    `image` a file_uuid and a preview_url, like an uploaded image but without a name.
    """

    type: str
    text: NotRequired[str | None]
    title: NotRequired[str]
    url: NotRequired[str]
    is_missing: NotRequired[bool]
    name: NotRequired[str]
    file_path: NotRequired[str]
    file_uuid: NotRequired[str]
    preview_url: NotRequired[str]


class ThinkingSummaryDict(TypedDict):
    summary: str


class MessageContentDict(TypedDict):
    """
    One block of a message: `text`, `thinking`, `tool_use` or `tool_result`. A `thinking`
    block can come without its text, and then `summaries` is all there is of it.
    """

    type: str
    text: NotRequired[str | None]
    thinking: NotRequired[str]
    summaries: NotRequired[list[ThinkingSummaryDict]]
    name: NotRequired[str]
    input: NotRequired[dict[str, Any] | None]
    content: NotRequired[str | list[ToolResultItemDict] | None]


class ChatFileDict(TypedDict):
    """
    One entry of a message's `files` list (verified live on 2026-11-08). Uploaded images
    have file_kind "image" and a preview_url (a compressed webp preview, not the original
    upload); other uploads have file_kind "blob" and no usable preview. Nothing else in the
    conversation carries a blob's content, so only its name is known.
    """

    file_kind: str
    file_uuid: str
    file_name: str
    size_bytes: NotRequired[int]
    thumbnail_url: NotRequired[str]
    preview_url: NotRequired[str]


class AttachmentDict(TypedDict):
    """
    One entry of a message's `attachments` list (verified live on 2026-12-29): a long text
    pasted into the message. This is the only place that text is: the message's `content`
    doesn't repeat it. `file_name` was empty in every one seen.
    """

    id: str
    file_name: str
    file_type: str
    file_size: int
    extracted_content: NotRequired[str | None]
    created_at: str


class ChatMessageDict(TypedDict):
    """
    `files_v2` hasn't been seen in a live conversation. It's scanned like `files`, and so
    is any entry of `attachments` with a file_kind, deduped by file_uuid. The top-level
    `text` was empty in every message seen: the text is in `content`.
    """

    uuid: str
    sender: str
    content: NotRequired[list[MessageContentDict] | None]
    parent_message_uuid: str
    index: int
    created_at: str
    updated_at: str
    text: NotRequired[str]
    files: NotRequired[list[ChatFileDict]]
    files_v2: NotRequired[list[ChatFileDict]]
    attachments: NotRequired[list[AttachmentDict]]


class ConversationDetailDict(TypedDict):
    uuid: str
    name: str | None
    summary: str
    model: str
    created_at: str
    updated_at: str
    current_leaf_message_uuid: str
    chat_messages: list[ChatMessageDict]


@dataclass(slots=True)
class ProjectExport:
    """A Claude web project exported to a local representation."""

    uuid: str
    name: str | None
    description: str
    instructions: str
    memory: str = ""
    # True once the project's memory moved to melange: `memory` is then a frozen
    # pre-migration snapshot, not the live memory.
    memory_frozen: bool = False
    # ISO timestamp the project was archived at, None for active projects.
    archived_at: str | None = None
    controls: list[str] = field(default_factory=list)
    docs: list[DocDict] = field(default_factory=list)
    conversations: list[ConversationDetailDict] = field(default_factory=list)
    # The conversations that couldn't be fetched and the docs that came without their content:
    # they aren't in `conversations` or `docs`.
    not_saved: list[NotSaved] = field(default_factory=list)


class MigrationResult(dict[str, int]):
    """
    What `migrate_project` copied: `{category: count}`, plus `not_saved` for what it didn't:
    the conversations it couldn't fetch, a doc or a memory that came without its content, and
    a description or instructions missing from the answer.
    """

    def __init__(self) -> None:
        super().__init__(docs=0, conversations=0, memory=0)
        self.not_saved: list[NotSaved] = []


@dataclass(frozen=True, slots=True)
class ProjectSyncResult:
    """Result of syncing a project's docs, conversations and files to a local directory."""

    path: Path
    docs: PullReport
    conversations: PullReport
    files: PullReport = field(default_factory=PullReport)
    project: PullReport = field(default_factory=PullReport)  # its project.md

    @property
    def not_saved(self) -> list[NotSaved]:
        """The project.md, and every doc, conversation, image and file, that wasn't saved."""
        return [
            *self.project.not_saved,
            *self.docs.not_saved,
            *self.conversations.not_saved,
            *self.files.not_saved,
        ]

    @property
    def unrendered(self) -> list[Unrendered]:
        """What was left out of saved conversations, and the files that can't be downloaded."""
        return [*self.conversations.unrendered, *self.files.unrendered]


@dataclass(frozen=True, slots=True)
class ProjectPullResult:
    """Outcome of one project's pull inside `ProjectsResource.pull_all`.

    `ok` means the project's pull ran to the end and its `project.md` was saved, not that
    everything in it was: check `not_saved` for that. Truthy when `ok`, so callers that
    treat the mapping's values as booleans keep working; `error` carries the exception so
    callers can make their own retry/backoff decision per project instead of the library
    absorbing it. If both the `project.md` and the pull failed, it's the pull's.

    `docs`, `conversations` and `files` hold whatever was done, even if the pull failed.
    `project` is about the project itself: its `project.md`, and its pull if that failed.

    `deleted_on_web` marks a project that isn't listed any more and whose folder a prune
    couldn't remove whole. It wasn't pulled: `ok` is True, `project` says why the folder is
    still there, `name` is the folder's and `org_id` is empty.
    """

    ok: bool
    # Out of the repr: some exceptions (UnicodeEncodeError) carry the whole text there.
    error: Exception | None = field(default=None, repr=False)
    uuid: str = ""
    name: str = ""
    org_id: str = ""
    path: Path | None = None
    docs: PullReport = field(default_factory=PullReport)
    conversations: PullReport = field(default_factory=PullReport)
    files: PullReport = field(default_factory=PullReport)
    project: PullReport = field(default_factory=PullReport)
    deleted_on_web: bool = False

    def __bool__(self) -> bool:
        return self.ok

    @property
    def not_saved(self) -> list[NotSaved]:
        """The project itself if it failed, then each item in it that wasn't saved."""
        failed = self.project.not_saved
        if not failed and self.error is not None:  # a result built by hand
            failed = [NotSaved.from_error(ItemKind.PROJECT, self.uuid, self.name, self.error)]
        return [
            *failed,
            *self.docs.not_saved,
            *self.conversations.not_saved,
            *self.files.not_saved,
        ]

    @property
    def unrendered(self) -> list[Unrendered]:
        """What was left out of saved conversations, and the files that can't be downloaded."""
        return [*self.conversations.unrendered, *self.files.unrendered]


class AccountPullResult(dict[str, ProjectPullResult]):
    """
    What `ProjectsResource.pull_all` did: `{project name: result}`, plus `projects`.

    Projects can share a name, and then the dict only shows the last one. `projects` has
    one result per listed project, so use it to see them all. It also has one for each
    deleted project whose folder couldn't be removed (`ProjectPullResult.deleted_on_web`).

    `orgs` has the organizations that should have been pulled and weren't: it's empty if
    there's none.
    """

    def __init__(self) -> None:
        super().__init__()
        self.projects: list[ProjectPullResult] = []
        self.orgs = PullReport()
        self.deleted: list[str] = []  # directories pruned because the project is gone

    @property
    def not_saved(self) -> list[NotSaved]:
        """The organizations that were missed, and what couldn't be saved of every project."""
        failed = [item for project in self.projects for item in project.not_saved]
        return [*self.orgs.not_saved, *failed]

    @property
    def unrendered(self) -> list[Unrendered]:
        """What's incomplete or out of place though nothing failed, across every project."""
        return [item for project in self.projects for item in project.unrendered]

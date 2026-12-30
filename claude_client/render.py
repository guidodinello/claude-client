"""Rendering helpers for Claude project data.

Nothing in a conversation is dropped without a trace: what can't be shown leaves a mark in
the markdown, and what this module doesn't understand is also counted, so a pull can report
it (see `render_conversation`).
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NotRequired, TypedDict, TypeGuard
from urllib.parse import quote

from ._outcome import MessageGap, UnrenderedPart, log_frames, printable
from .models import (
    AttachmentDict,
    ChatFileDict,
    ChatMessageDict,
    ConversationDetailDict,
    ConversationDict,
    MessageContentDict,
    ProjectExport,
    ToolResultItemDict,
)

# Raise it when conversations already on disk must be rendered again: a pull fetches once
# every conversation its manifest says was rendered by a lower version.
RENDER_VERSION = 2

ROOT_MESSAGE_UUID = "00000000-0000-4000-8000-000000000000"

_IMAGE_KIND = "image"
_BLOB_KIND = "blob"
_MESSAGE_FILE_KEYS = ("files", "files_v2", "attachments")

# The only addresses a file is ever downloaded from: a path in claude.ai's own API.
_DOWNLOAD_PREFIX = "/api/"
# A file's uuid becomes part of a file name, so it must not be able to leave its directory.
_SAFE_FILE_UUID = re.compile(r"[\w-]{1,100}", re.ASCII)
# A type is copied to the report and the log, so anything that could be content is left out.
_PLAIN_TYPE = re.compile(r"[\w.-]{1,40}", re.ASCII)
_UNKNOWN_TYPE = "unknown"

_MIN_FENCE = 3

type UnrenderedCounts = Counter[tuple[UnrenderedPart, str]]


@dataclass(frozen=True, slots=True)
class RenderedConversation:
    """
    A conversation as markdown, plus how many parts of each type weren't understood.

    `unrendered` has no entry for an image that wasn't saved: the markdown has its mark,
    but only the pull knows why it's missing.

    `incomplete` is True if a message, or a part of a known type, came without its content
    (missing or null, not just empty). Asking for the conversation again may bring it, unlike
    the rest of what's in `unrendered`.

    `came_empty` is True if, on top of that, nothing else in the conversation has anything to
    show: the markdown only has marks, of that or of images and files that weren't downloaded,
    so it isn't worth replacing a good copy with.
    """

    markdown: str
    unrendered: UnrenderedCounts
    incomplete: bool = False
    came_empty: bool = False


# ---------------------------------------------------------------- files and images


class DownloadableImage(TypedDict):
    """An image that `is_downloadable` accepted: it has what a download needs."""

    file_uuid: str
    preview_url: str
    file_name: NotRequired[str]


def _text_field(part: object, key: str) -> str:
    """`part[key]` if it's a string, else an empty one."""
    value = part.get(key) if isinstance(part, dict) else None
    return value if isinstance(value, str) else ""


def is_safe_address(url: str) -> bool:
    """
    True if a listed address is one of claude.ai's own, relative to its origin.

    The session cookie goes with every download, so nothing else may ever be requested.
    """
    return url.startswith(_DOWNLOAD_PREFIX)


def is_safe_file_uuid(uuid: str) -> bool:
    """True if a listed file's uuid can be part of a file name."""
    return bool(_SAFE_FILE_UUID.fullmatch(uuid))


def is_downloadable(image: ChatFileDict | ToolResultItemDict) -> TypeGuard[DownloadableImage]:
    """True if the image has a preview that is safe to ask claude.ai for, and to save."""
    return is_safe_address(_text_field(image, "preview_url")) and is_safe_file_uuid(
        _text_field(image, "file_uuid")
    )


def plain_type(kind: object) -> str:
    """`kind` if it's a plain name, safe to report and log, else "unknown"."""
    if isinstance(kind, str) and _PLAIN_TYPE.fullmatch(kind):
        return kind
    return _UNKNOWN_TYPE


def _parts(value: object) -> list[Any]:
    """
    A message's list of parts, empty if there is nothing in `value`.

    Anything else that isn't a list raises: walking a string or a dict would turn it into
    made-up parts, and the conversation would look saved.
    """
    if not value:
        return []
    if not isinstance(value, list):
        raise TypeError(f"expected a list of parts, got {type(value).__name__}")
    return value


def _is_uploaded_image(file: object) -> bool:
    return _text_field(file, "file_kind") == _IMAGE_KIND


def _can_replace(new: ChatFileDict, known: ChatFileDict) -> bool:
    """True if `new` can be downloaded and `known`, the same file, can't."""
    return is_downloadable(new) and not is_downloadable(known)


def _message_files(msg: ChatMessageDict) -> list[ChatFileDict]:
    """
    The files of a message, once per file_uuid across every key that may carry them.

    An `attachments` entry is only a file if it has a `file_kind`, and one whose text is
    shown doesn't need its file mentioned too, unless it's an image.
    """
    files: dict[object, ChatFileDict] = {}
    for key in _MESSAGE_FILE_KEYS:
        for position, file in enumerate(_parts(msg.get(key))):
            if (
                key == "attachments"
                and not _is_uploaded_image(file)
                and (not _text_field(file, "file_kind") or _text_field(file, "extracted_content"))
            ):
                continue
            identity = _text_field(file, "file_uuid") or (key, position)
            # The same image can be listed with a preview under one key and not another.
            if identity not in files or _can_replace(file, files[identity]):
                files[identity] = file
    return list(files.values())


def uploaded_images(msg: ChatMessageDict) -> list[ChatFileDict]:
    """The images uploaded with a message, whether or not they can be downloaded."""
    return [file for file in _message_files(msg) if _is_uploaded_image(file)]


def tool_images(msg: ChatMessageDict) -> list[ToolResultItemDict]:
    """The images inside a message's tool results, whether or not they can be downloaded."""
    content = msg.get("content")
    return [
        item
        for block in (content if isinstance(content, list) else [])
        if _text_field(block, "type") == "tool_result"
        and isinstance(result := block.get("content"), list)
        for item in result
        if _text_field(item, "type") == _IMAGE_KIND
    ]


@dataclass(frozen=True, slots=True)
class IndexedFile:
    """A file uploaded to a project: `saved_as` is its copy's name, None if it has none."""

    name: str
    saved_as: str | None
    converted: bool = False


def render_file_index(files: Iterable[IndexedFile]) -> str:
    """The `index.md` of a project's `files/`: every file's real name, and where it is."""
    lines = ["# Files uploaded to this project\n"]
    for file in files:
        name = file.name or "unnamed"
        if file.saved_as is None:
            lines.append(f"- {_not_downloaded('File', name)}")
        else:
            note = " (converted copy, not the original)" if file.converted else ""
            lines.append(f"- [{_label(name)}]({file.saved_as}){note}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------- one message to markdown


def _label(text: str) -> str:
    """`text` made safe to go between square brackets, on one line."""
    one_line = re.sub(r"\s*[\r\n]+\s*", " ", text)
    # The backslash too, or one before a bracket would undo the bracket's own escape.
    return printable(re.sub(r"([\\\[\]])", r"\\\1", one_line))


def _not_downloaded(kind: str, name: str) -> str:
    return f"[{kind} not downloaded: {_label(name)}]"


def _format_fenced(text: str) -> str:
    """`text` in a code fence longer than any run of backticks in it, so it can't end early."""
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(_MIN_FENCE, longest + 1)
    return f"{fence}\n{printable(text)}\n{fence}"


def _format_knowledge(item: ToolResultItemDict) -> str:
    title = _text_field(item, "title")
    url = printable(_text_field(item, "url"))
    if re.match(r"https?://", url, re.IGNORECASE):
        # A space or a parenthesis would end the link early.
        target = re.sub(r"[\s()<>]", lambda match: quote(match[0]), url)
        line = f"- [{_label(title or url)}]({target})"
    else:
        line = "- " + ": ".join(_label(part) for part in (title or "untitled", url) if part)
    return f"{line} (missing)" if item.get("is_missing") else line


def _format_thinking(block: MessageContentDict) -> str:
    """The block's text, or its summaries. Empty if it has neither."""
    if thinking := block.get("thinking"):
        return f"[Thinking]\n{thinking}"
    summaries = block.get("summaries")
    texts = [
        text
        for summary in (summaries if isinstance(summaries, list) else [])
        if (text := _text_field(summary, "summary"))
    ]
    if texts:
        return "[Thinking summary]\n" + printable("\n\n".join(texts))
    return ""


@dataclass(slots=True)
class _MessageFormatter:
    """
    Formats messages, counting in `unrendered` whatever it doesn't understand.

    It also notes if anything came without its content (`incomplete`), and if anything is
    really shown (`has_content`). The mark of a content that isn't there doesn't count, nor
    does the one of an image or a file that wasn't downloaded.
    """

    saved_images: Mapping[str, str]
    unrendered: UnrenderedCounts = field(default_factory=Counter)
    incomplete: bool = False
    has_content: bool = False
    hollow_marks: int = 0  # the marks so far that don't count as something shown

    @property
    def came_empty(self) -> bool:
        return self.incomplete and not self.has_content

    def format_message(self, msg: ChatMessageDict) -> str:
        return "\n\n".join(part for section in self.sections() if (part := section(msg)))

    def sections(self) -> tuple[Callable[[ChatMessageDict], str], ...]:
        # Pasted text goes first: a code fence left open in the typed text would swallow it.
        return self.format_attachments, self.format_content, self.format_files

    def format_parts[T](
        self, parts: Iterable[T], format_part: Callable[[T], str], separator: str = "\n\n"
    ) -> str:
        """Format and join `parts`, noting if any of them has something to show."""
        texts = []
        for part in parts:
            hollow_before = self.hollow_marks
            if text := format_part(part):
                texts.append(text)
                # A part made of others, one of them hollow, was already noted by those.
                if self.hollow_marks == hollow_before:
                    self.has_content = True
        return separator.join(texts)

    def format_attachments(self, msg: ChatMessageDict) -> str:
        return self.format_parts(_parts(msg.get("attachments")), self.format_attachment)

    def format_content(self, msg: ChatMessageDict) -> str:
        content = msg.get("content")
        if content is None:
            self.unrendered[UnrenderedPart.MESSAGE, MessageGap.WITHOUT_CONTENT] += 1
            self.incomplete = True
            if text := _text_field(msg, "text"):
                self.has_content = True
                return printable(text)
            return "[Not shown: message without content]"
        return self.format_parts(_parts(content), self.format_block)

    def format_files(self, msg: ChatMessageDict) -> str:
        return self.format_parts(_message_files(msg), self.format_file)

    def format_block(self, block: MessageContentDict) -> str:
        match _text_field(block, "type"):
            case "text" as kind:
                if (text := block.get("text")) is None:
                    return self.without_content(UnrenderedPart.BLOCK, kind)
                return text
            case "tool_use" as kind:
                if (tool_input := block.get("input")) is None:
                    name = _text_field(block, "name")
                    return self.without_content(UnrenderedPart.BLOCK, kind, name)
                return f"[Tool: {block.get('name', '')}]\n{tool_input}"
            case "tool_result" as kind:
                if (result := block.get("content")) is None:
                    return self.without_content(UnrenderedPart.BLOCK, kind)
                if isinstance(result, list):
                    result = self.format_parts(result, self.format_result_item, "\n")
                return f"[Result]\n{result}" if result else ""
            case "thinking":
                if thinking := _format_thinking(block):
                    return thinking
                self.hollow_marks += 1
                return "[Thinking: no text provided]"
            case kind:
                return self.not_shown(UnrenderedPart.BLOCK, kind)

    def format_result_item(self, item: ToolResultItemDict) -> str:
        """An item's own line, if its type has one, then its `text`, if it has any."""
        text = item.get("text") if isinstance(item, dict) else None
        line = ""
        match _text_field(item, "type"):
            case "text" as kind:
                if text is None:
                    line = self.without_content(UnrenderedPart.RESULT_ITEM, kind)
            case "knowledge":
                line = _format_knowledge(item)
            case "local_resource":
                name = _text_field(item, "name") or _text_field(item, "file_path")
                line = self.not_downloaded("File", name or "unnamed")
            case "image":
                line = self.format_image(item)
            case kind if not text:
                line = self.not_shown(UnrenderedPart.RESULT_ITEM, kind)
        if text:  # noted here, or the mark of a file next to it would hide it
            self.has_content = True
        return "\n".join(part for part in (line, text) if part)

    def format_attachment(self, attachment: AttachmentDict) -> str:
        name = _text_field(attachment, "file_name")
        if text := _text_field(attachment, "extracted_content"):
            header = f"[Attachment: {_label(name)}]" if name else "[Pasted text]"
            return f"{header}\n{_format_fenced(text)}"
        if _text_field(attachment, "file_kind"):
            return ""  # a file: `format_file` shows it
        kind = _text_field(attachment, "file_type")
        if isinstance(attachment, dict):
            match attachment.get("extracted_content"):
                case None:
                    return self.without_content(UnrenderedPart.ATTACHMENT, kind, name)
                case "":
                    self.hollow_marks += 1
                    return f"[Attachment: {_label(name or 'unnamed')}, no text provided]"
        return self.not_shown(UnrenderedPart.ATTACHMENT, kind, name)

    def format_file(self, file: ChatFileDict) -> str:
        name = _text_field(file, "file_name")
        match _text_field(file, "file_kind"):
            case "image":
                return self.format_image(file)
            case "blob":
                return self.not_downloaded("File", name or "unnamed")
            case kind:
                return self.not_shown(UnrenderedPart.FILE, kind, name)

    def format_image(self, image: ChatFileDict | ToolResultItemDict) -> str:
        name = image.get("file_name", "image")
        name = name if isinstance(name, str) else "image"
        path = self.saved_images.get(_text_field(image, "file_uuid"))
        return f"![{_label(name)}]({path})" if path else self.not_downloaded("Image", name)

    def not_downloaded(self, kind: str, name: str) -> str:
        self.hollow_marks += 1
        return _not_downloaded(kind, name)

    def not_shown(self, part: UnrenderedPart, kind: str, name: str = "") -> str:
        """Count a part this module doesn't understand, and return the mark it leaves."""
        kind = plain_type(kind)
        self.unrendered[part, kind] += 1
        suffix = f" ({_label(name)})" if name else ""
        return f'[Not shown: {part} of type "{kind}"{suffix}]'

    def without_content(self, part: UnrenderedPart, kind: str, name: str = "") -> str:
        """`not_shown`, for a part of a known type that came without its main field."""
        self.incomplete = True
        self.hollow_marks += 1
        return self.not_shown(part, kind, name)

    def format_orphan(self, msg: ChatMessageDict) -> str:
        """
        Format a message no thread leads to, whatever state it's in.

        Conversations with a broken one were saved fine before orphans were shown at all,
        so nothing in it may fail the conversation now. A broken section costs only itself:
        what it had shown or counted before it broke doesn't get to the markdown, so it's
        undone. Not `incomplete`, or the content that is missing would never be asked for again.
        """
        parts = []
        gap = MessageGap.ORPHAN
        for section in self.sections():
            before = self.unrendered.copy(), self.has_content
            try:
                parts.append(printable(section(msg)))
            except (AttributeError, TypeError) as exc:
                self.unrendered, self.has_content = before
                uuid = printable(_text_field(msg, "uuid"))
                log_frames(f"message {uuid}: {type(exc).__name__}", exc)
                parts.append("[Not shown: malformed content]")
                gap = MessageGap.MALFORMED
        text = "\n\n".join(part for part in parts if part)
        if text:
            self.unrendered[UnrenderedPart.MESSAGE, gap] += 1
        return text


def _sender_label(msg: ChatMessageDict) -> str:
    match msg.get("sender", "unknown"):
        case "human":
            return "Human"
        case "assistant":
            return "Claude"
        case str(sender):
            return printable(sender.capitalize())
    return "Unknown"


# ------------------------------------------------------------ the whole conversation


def _find_threads(messages: list[ChatMessageDict]) -> list[list[list[int]]]:
    """
    For each root message, the path to each of its leaves, as positions in `messages`.

    Positions rather than uuids, so that two messages with the same uuid stay apart.
    """
    children: dict[str, list[int]] = {}
    for position, msg in enumerate(messages):
        children.setdefault(msg.get("parent_message_uuid", ""), []).append(position)

    def find_all_paths(start: int) -> list[list[int]]:
        # Iterative on purpose: a recursive walk is one stack frame per message, so a
        # thread longer than Python's recursion limit (~1000) raised RecursionError.
        paths: list[list[int]] = []
        path: list[int] = []
        seen: set[str] = set()
        stack: list[tuple[int, int]] = [(start, 0)]
        while stack:
            position, depth = stack.pop()
            uuid = messages[position]["uuid"]
            if uuid in seen:  # a malformed parent cycle must not loop forever
                continue
            seen.add(uuid)
            del path[depth:]
            path.append(position)
            if uuid not in children:
                paths.append(path.copy())
            else:
                # reversed so the first child is popped first, keeping thread order
                stack.extend((child, depth + 1) for child in reversed(children[uuid]))
        return paths

    return [find_all_paths(root) for root in children.get(ROOT_MESSAGE_UUID, [])]


def _conversation_title(conv: ConversationDetailDict | ConversationDict) -> str:
    """The conversation's name, "Untitled" if claude.ai sent none. An empty one stays empty."""
    name = conv.get("name")
    return name if isinstance(name, str) else "Untitled"


def render_conversation(
    conv: ConversationDetailDict, saved_images: Mapping[str, str]
) -> RenderedConversation:
    """
    Render a conversation detail dict as markdown, showing all branches.

    `saved_images` maps an image's file_uuid to the relative path it was saved at. Each
    image is linked at the message or tool result it belongs to, or marked as not
    downloaded if its uuid is missing from the map.

    Every block, tool result item, attachment, file and message ends up in the markdown,
    in full or as a mark. Those of an unknown type, the ones that came without their content
    and the messages no thread leads to (shown in a last section) are also counted in the
    result's `unrendered`. The guarantee stops there: an unknown field inside a part of a known type
    isn't noticed.
    """
    lines: list[str] = []

    lines.append(f"### {_conversation_title(conv)}\n")

    model = conv.get("model", "")
    created = conv.get("created_at", "")
    if created:
        created = created.replace("T", " ").replace("Z", "")
    lines.append(f"**Model:** {model}  |  **Created:** {created}\n")

    formatter = _MessageFormatter(saved_images)
    messages = conv.get("chat_messages", [])
    if not messages:
        return RenderedConversation("\n".join(lines), formatter.unrendered)

    threads = _find_threads(messages)
    # Formatted once each, though threads share messages: what's counted is counted once.
    in_threads = {position for paths in threads for path in paths for position in path}
    texts = {position: formatter.format_message(messages[position]) for position in in_threads}

    def add_message(position: int, text: str) -> None:
        lines.append(f"**{_sender_label(messages[position])}**\n{text}\n")

    lines.append("")
    thread_idx = 0
    for paths in threads:
        for path in paths:
            thread_idx += 1
            if len(threads) > 1 or len(paths) > 1:
                lines.append(f"#### Thread {thread_idx}\n")
            for position in path:
                if texts[position]:
                    add_message(position, texts[position])
            lines.append("")

    orphans = [
        (position, text)
        for position, msg in enumerate(messages)
        if position not in in_threads and (text := formatter.format_orphan(msg))
    ]
    if orphans:
        lines.append("#### Messages with a missing parent\n")
        for position, text in orphans:
            add_message(position, text)
        lines.append("")

    lines.append("")
    return RenderedConversation(
        "\n".join(lines),
        formatter.unrendered,
        incomplete=formatter.incomplete,
        came_empty=formatter.came_empty,
    )


def conversation_to_markdown(
    conv: ConversationDetailDict, attachments: Mapping[str, str] | None = None
) -> str:
    """
    `render_conversation`, for callers with nowhere to report to: just the markdown.

    `attachments` is its `saved_images`. Without it (e.g. a single-file export, which
    saves no images) every image is marked as not downloaded.
    """
    return render_conversation(conv, attachments or {}).markdown


def slugify(s: str, fallback: str = "untitled") -> str:
    """Sanitize a string into a lowercase, hyphen-separated slug safe for filenames."""
    s = re.sub(r"[^\w\-]", "-", s)
    s = re.sub(r"-+", "-", s)
    s = s.lower().strip("-")
    return s[:50] or fallback


def conversation_filename(
    conv: ConversationDetailDict | ConversationDict, *, full_uuid: bool = False
) -> str:
    """
    Generate a sanitized filename from conversation name.

    With the start of its uuid, which is a time: two conversations with one title that were
    started within about a minute get the same name, unless `full_uuid` is asked for.
    """
    uuid = conv.get("uuid", "")
    suffix = uuid if full_uuid else uuid[:8]
    return f"{slugify(_conversation_title(conv), fallback='conversation')}-{suffix}.md"


def render_project_metadata(export: ProjectExport) -> str:
    """Render the project header (name, archived, description, instructions, memory, controls)."""
    sections: list[str] = []

    sections.append(f"# {export.name}\n")

    # Only archived projects get the line, so active projects' project.md is unchanged.
    if export.archived_at:
        sections.append(f"**Archived:** {export.archived_at}\n")

    if export.description:
        sections.append(f"## Description\n\n{export.description}\n")

    if export.instructions:
        sections.append(f"## Instructions\n\n{export.instructions}\n")

    if export.memory:
        heading = "Memory (frozen pre-migration snapshot)" if export.memory_frozen else "Memory"
        sections.append(f"## {heading}\n\n{export.memory}\n")

    if export.controls:
        controls_md = "\n".join(f"- {c}" for c in export.controls)
        sections.append(f"## Controls\n\n{controls_md}\n")

    return "\n".join(sections)


def render_project(export: ProjectExport) -> str:
    """Render a ProjectExport as a single markdown document."""
    sections: list[str] = [render_project_metadata(export)]

    if export.docs:
        sections.append("## Knowledge Files\n")
        for doc in export.docs:
            name = doc.get("file_name", "untitled")
            content = doc.get("content", "")
            sections.append(f"### {name}\n\n```\n{content}\n```\n")

    if export.conversations:
        sections.append("## Conversations\n")
        for conv in export.conversations:
            conv_md = conversation_to_markdown(conv)
            sections.append(conv_md)

    return "\n".join(sections)

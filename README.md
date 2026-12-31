# claude-client

Python client for the Claude.ai web API — manage projects, sync files, and export project knowledge.

> **Unofficial.** Uses the same endpoints the claude.ai browser app uses. Session tokens expire; see [Authentication](#authentication).

## Features

- List, show, and update projects — across every org on the account by default
- Tell archived projects apart: `list()` still returns them (they still hold data), `is_archived(project)` / the `archived_at` field mark them, the CLI `project list` adds an `archived` column, and a pulled `project.md` gets an `**Archived:** <timestamp>` line under the title (active projects get none)
- List, get, push (upsert), remove, and pull knowledge docs
- List, get, and pull conversations as Markdown files
- Export a full project to a single Markdown file (title, description, instructions, memory, docs, conversations)
- Pull a full project to a local directory (project.md, docs/, conversations/, files/) — incremental by default, `--force` to always rewrite, `--prune` to delete local files/dirs removed on the web
- Know what a pull could not save: every pull reports each item, with a reason for the ones that failed, and one bad item never stops the rest
- Back up images uploaded to conversations, or returned by a tool in them, alongside them (`conversations/attachments/<conversation-uuid>/`), linked inline in the conversation's Markdown — only a compressed webp preview is available, not the original upload
- Back up the files uploaded to a project (PDFs as uploaded, images as a converted copy), which claude.ai keeps apart from its docs, and name the ones it offers no download for, like spreadsheets (see [A project's uploaded files](#a-projects-uploaded-files))
- Never lose content without a mark: long pasted texts are in the Markdown in full, and anything that can't be shown leaves a visible placeholder (see [What a conversation's Markdown holds](#what-a-conversations-markdown-holds))
- Migrate a project's docs, conversations, and memory to another project — even across accounts/orgs
- Back up melange memory (the per-entry project/profile memory) as a file tree per org
- Run a Projects/Cowork scheduled task on demand (the "Ejecutar ahora" button)
- Resource-namespaced Python client (`client.projects`, `client.docs`, `client.conversations`, `client.files`, `client.memory`, `client.orgs`, `client.scheduled_tasks`), and a CLI for the everyday operations

## Installation

```bash
uv pip install -e .
```

Requires Python 3.14+ and [`curl_cffi`](https://github.com/yifeikong/curl_cffi) (installed automatically).

## Authentication

Get your session token from claude.ai:

1. Open claude.ai in a browser, log in.
2. Open DevTools → Application → Cookies → `sessionKey`.
3. Copy the value (starts with `sk-ant-sid01-...`).

Set it as an env var:

```bash
export CLAUDE_SESSION_TOKEN=sk-ant-sid01-...
```

Or pass it directly via `--token` (CLI) or the `session_token` argument (Python).

## CLI usage

Every group follows the same verb set: `list` / `get` (or `show`) and `pull` — one incremental
verb per resource, always skipping unchanged files unless you pass `--force`. A sidecar
manifest (`.claude-pull-manifest.json`) tracks what was pulled, keyed by remote uuid; pass
`--prune` to also delete local files/directories whose remote item no longer exists (off by
default, so ad-hoc pulls never delete anything). Conversations skip the network fetch entirely
when the manifest shows nothing changed (except once after an upgrade that renders them better, see
[Upgrading](#upgrading-an-existing-mirror), and while [a part of one is
missing](#what-a-conversations-markdown-holds)); docs get their content for free from the same list
call that finds them (no separate per-doc fetch), so they're incremental by content match with
no extra round-trip, and still support pruning.

Every pull command exits 1 if anything could not be saved, and lists each item with its
reason on stderr. The rest is still pulled, except what's under a project that failed as a
whole (see [What a pull reports](#what-a-pull-reports)).

```bash
# List projects across every chat-capable org on the account
claude-client project list

# Show a project's metadata
claude-client project show <project-id>

# List / get / push / remove / pull knowledge docs
claude-client docs list <project-id>
claude-client docs get <project-id> <doc-id>
claude-client docs push <project-id> path/to/file.md      # upserts by name
claude-client docs rm <project-id> <doc-id>
claude-client docs pull <project-id> ./local-docs/         # incremental; --force to always rewrite, --prune to delete removed docs

# Export full project to a single markdown file
claude-client project export <project-id> export.md

# Pull a project to a directory (project.md, docs/, conversations/, files/), incrementally
claude-client project pull <project-id> ./my-project/
claude-client project pull <project-id> ./my-project/ --force
claude-client project pull <project-id> ./my-project/ --prune  # also delete removed docs/conversations/files

# Migrate a project's docs, conversations, and memory to another project
# (source/dest accept a bare project id or a full claude.ai project URL;
#  source/dest orgs are auto-detected unless overridden)
claude-client project migrate <source> <dest> \
  --source-token sk-ant-sid01-... \
  --dest-token sk-ant-sid01-...

# Skip conversations or memory during migration
# (see "What a migration uploads" for how two items with one name are told apart)
claude-client project migrate <source> <dest> --dest-token ... --no-conversations --no-memory

# Conversation operations
claude-client conversations list <project-id>
claude-client conversations get <project-id> <conversation-id>
claude-client conversations pull <project-id> ./local-convos/

# Pull every project across every chat-capable org to a directory
claude-client account pull ./all-projects/

# Pull every standalone (non-project) conversation across every chat-capable org
claude-client account pull-conversations ./standalone-convos/

# Pull every org's melange memory files (the per-entry memory that replaced the single
# project memory blob) to ./memory/{org_id}/<path>, incrementally by version
claude-client account pull-memory ./memory/ [--force] [--prune]

# Run a Projects/Cowork scheduled task immediately (not a Claude Code Routine —
# see the note in Python usage below)
claude-client scheduled-task run <task-id>
```

## Python usage

The client is namespaced by resource:

```python
from claude_client import ClaudeClient

client = ClaudeClient()  # reads CLAUDE_SESSION_TOKEN from env

# Projects — list() spans every chat-capable org by default, returning (org_id, project) pairs
projects = client.projects.list()

# Organizations whose capabilities claude.ai didn't send as a list: it's unknown whether they
# have chat, so their projects aren't in the list above. Empty on a normal account.
skipped = client.orgs.unreadable_ids()

# Archived projects are included; tell them apart with is_archived() (or project["archived_at"],
# an ISO timestamp, null/absent when active). project.md of an archived project carries an
# `**Archived:** <archived_at>` line right under the title.
from claude_client import is_archived

active = [(org_id, p) for org_id, p in projects if not is_archived(p)]

# On a multi-org account, every other project-scoped call below needs a pinned org —
# calling them straight off an unpinned multi-org client raises AmbiguousOrgError
# rather than silently guessing which org the project lives in. Resolve it once:
client = client.for_project(project_id)  # or client.scoped(org_id) if already known

project = client.projects.get(project_id)
client.projects.update(project_id, description="New description")

# Docs — push always upserts (replaces any existing doc with the same name)
# A file goes up exactly as it is. One that isn't UTF-8 raises UploadError, and nothing is sent.
client.docs.push(project_id, "notes.md")
# create is one POST: it never lists, replaces or deletes, so two docs can share a name.
# UploadError can mean the doc was created anyway; its message says so.
client.docs.create(project_id, "raw text", "notes.md")
client.docs.push_content(project_id, "raw text", "notes.md")
client.docs.push_many(project_id, ["a.md", "b.md"], name_prefix="MyProject__")
client.docs.rm(project_id, doc_id)
client.docs.rm_all(project_id)

# Pull docs incrementally (skips rewriting files whose content already matches); pass
# force=True to always rewrite, prune=True to delete local docs removed on the web
# (also cleans up stale files left behind by a rename). Remote names are converted to
# safer local .md filenames, with UUID suffixes for case-insensitive collisions. The
# original remote name is not retained for a later push.
client.docs.pull(project_id, "./local-docs/")

# Conversations
convs = client.conversations.list(project_id)
conv = client.conversations.get(conversation_id)
# Incremental over the network too: a conversation whose remote updated_at matches the
# pull manifest is never re-fetched. force=True bypasses that; prune=True deletes local
# files for conversations removed on the web.
client.conversations.pull(project_id, "./local-convos/")
# Images, uploaded or returned by a tool, are saved to ./local-convos/attachments/<conversation_uuid>/
# <file_uuid>-<name>.webp (the web app's compressed preview; no endpoint for the
# original upload is known) and linked inline at their message. An image already on disk
# is never re-downloaded; a failed download is reported "failed" and retried next run.

# Standalone (non-project) conversations — account-wide, like pull_all. Call on an
# unscoped client, not one already pinned to a single org.
standalone = client.conversations.list_standalone()  # this org only
client.conversations.pull_standalone("./standalone-convos/")  # every chat-capable org

# Melange memory — org-wide, path-addressed memory files (/profile.md, /topics/x.md,
# /projects/{project_uuid}/topics/x.md, ...). Projects migrated to it keep only a frozen
# legacy blob in memory.get(), labelled as such in project.md.
entries = client.scoped(org_id).memory.list_entries()  # metadata only
file = client.scoped(org_id).memory.read_entry(entries[0]["path"])  # file["content"]
# Every chat-capable org (unscoped client), {out}/{org_id}/<path>, content verbatim
# (half an emoji, which no file can hold, becomes its escape: \ud83d).
# Re-reads only entries whose version changed; orgs without melange (404) are skipped.
client.memory.pull("./memory/", prune=True)

# Project composite operations
markdown = client.projects.export(project_id)  # single markdown string
client.projects.pull(project_id, "./my-project/")  # project.md, docs/, conversations/, files/
client.projects.pull(project_id, "./my-project/", prune=True)
client.projects.pull_all("./all-projects/")  # every project, every org
client.projects.pull_all("./all-projects/", prune=True)  # also remove deleted projects' dirs

# pull_all returns {project name: ProjectPullResult}: truthy if its pull ran to the end
# and its project.md was saved. Otherwise .error holds the exception, so callers can implement
# their own per-project retry/backoff instead of the library absorbing per-project failures.
results = client.projects.pull_all("./all-projects/")
failed = {name: result.error for name, result in results.items() if not result}
# Projects can share a name, and a dict only shows the last one: .projects has them all.
# .deleted lists the project directories removed by prune=True.
for project in results.projects:
    if project.deleted_on_web:  # not pulled: a prune couldn't remove its folder
        continue
    print(project.uuid, project.name, project.ok)
    print(project.docs, project.conversations, project.files)  # {name: status} each
    print(project.project)  # the same for its project.md, and for its pull if that failed

# What didn't make it? Every pull result has .not_saved, whatever the pull. A project can be
# ok and still have a conversation in here.
for item in results.not_saved:
    print(item.kind, item.id, item.name, item.cause, item.reason)

# What's incomplete or out of place, though nothing failed? Parts of a saved chat (see "What a
# conversation's Markdown holds") and project files that can't be downloaded from claude.ai.
# item.id is the uuid of the chat or of the file.
for item in results.unrendered:
    print(item.id, item.name, item.part, item.type, item.count)

# The files uploaded to a project. Only projects.pull and pull_all save them.
files = client.files.list(project_id)  # metadata only

# Scheduled tasks (Claude Projects/Cowork "Programadas" tab, id from
# claude.ai/scheduled-task/trig_...) — NOT Claude Code Routines, a separate product
# with its own /claude_code/routines/{id}/fire API. Scoped to the transport's org,
# not to a project — a task id is unique account-wide.
client.scheduled_tasks.run(task_id)

# Migrate a project's docs/conversations/memory to another project, possibly
# across accounts and orgs (two separate clients, one per account)
from claude_client import migrate_project

source = ClaudeClient(source_token, org_id=source_org_id)
dest = ClaudeClient(dest_token, org_id=dest_org_id)
migrate_project(source, source_project_id, dest, dest_project_id)
```

### What a migration uploads

The source's docs, each conversation as a doc called `Conversation - <title>`, and the memory as
a doc called `Project Memory (migrated)`. The description and instructions are set on the
destination project. A doc with the same name there is replaced, so running it again doesn't
duplicate anything, unless an earlier run was cut off halfway through a replacement (see below).

A chat whose title is null or empty is called `Conversation - Untitled`. An earlier version called
it `Conversation - None` or `Conversation - `: a destination migrated with it keeps that one doc,
replaced under its old name.

Two items of one migration never replace each other. If they share a name, the oldest doc keeps
it (else the oldest conversation), and each of the others gets its uuid added:
`notes-<uuid>.md`, `Conversation - Plan-<uuid>`. Spaces around a name don't tell two apart.

| Between two runs | At the destination |
|---|---|
| Nothing changed | The same docs, with the same names |
| A newer item of the same kind takes a name | The older one keeps its doc, and the newer one arrives with its uuid |
| One of the two is deleted | The other keeps the name it had. The deleted one's copy stays |
| It already has two docs with a name | Neither is touched. The item arrives under its uuid name |

What it can't tell apart:

- **Its own two copies after a cut-off replacement.** The new doc is created before the old one
  is deleted. If a run stops in between, both stay, and they look like two docs of yours: later
  runs leave both alone and write under the uuid name. You can delete the two old ones
  (`claude-client docs rm <project-id> <doc-id>`).
- **Two source projects into one destination:** same-name docs replace each other, as if it were
  one project run twice.
- **A deleted item and a new one with its name:** the new one replaces the old copy.
- **A doc replaced at the source by `push`** has a new uuid. If it had a uuid name, the old copy
  stays as an extra doc.
- **A name that changes hands** (an older chat is moved into the project, or a new doc is
  called like a chat's doc) goes to another item, which replaces the old copy. The item that
  had it arrives under its uuid name. If it fails to download, it's listed as not saved, and
  a later run brings it. With `--no-conversations` or `--no-memory`, a skipped one isn't
  reported: only a run that includes it restores it.

### What a pull reports

`docs.pull`, `conversations.pull`, `conversations.pull_standalone` and `memory.pull` return a
`PullReport`: a dict of name to status, plus `not_saved`, a list of `NotSaved` with the
remote id and the reason. `projects.pull` and `projects.pull_all` results carry the same
`not_saved` list for everything under them. The one of `pull_all` starts with the organizations
that were skipped, which are also in its `orgs`.

Each status is a `PullStatus` member, a `StrEnum` that compares, prints and serializes like the
word here:

| Status | Meaning |
|---|---|
| `created`, `updated`, `unchanged` | Saved: the local file matches the web |
| `deleted` | Removed locally by `prune=True`, because it's gone on the web |
| `not_saved` | A doc, conversation, project file or `project.md` that failed, a deleted project's folder or a deleted chat's images that a prune couldn't remove, a project's files listing (`files/`) that failed, or a memory org whose listing is gone (404) though it had entries before, or [an organization that was skipped](#an-organization-that-looks-different) |
| `content_missing` | A doc the server listed without its content |
| `failed` | An image or a memory file that failed |
| `rejected` | A memory file with an unsafe path |

An item that wasn't saved keeps its previous local copy, which is never pruned, and is tried
again on the next run. What a prune couldn't remove is another matter: part of it may be gone, and
the next run with `prune` tries again. The other exception is a failed `--force` pull of a project's uploaded file that is
already on disk: the next plain run reports it `unchanged` without fetching it, so repeat the
`--force`. Reasons only hold codes and error names, never a
token or any content.

Some errors aren't about one item, so they raise instead: an invalid or expired token, a
Cloudflare block, an unusable disk (full, read-only) and a failed listing (except the one of a
project's uploaded files, below). Any other 403 from claude.ai only costs the item it was for.

An answer that isn't an image (an error page, or nothing) is a `failed` image: nothing is saved
for it, and it's tried again on the next run.

A tool-result image that claude.ai refuses for good (its own 403, a 404 or a 410), or any image
without a usable preview, is not a failure: it gets a placeholder and goes in `unrendered`. It
isn't asked for again while the conversation is skipped as unchanged. The refusal isn't recorded,
so whenever the conversation is fetched again, the image is asked for and reported again too.

A failed listing of a project's uploaded files is one `not_saved` item too. The project's docs and
conversations are saved, and nothing in its `files/` is touched.

A folder on disk that can't be listed is never taken for an empty one, so nothing is replaced or
deleted because of it. In a project's `files/`, each file and `index.md` are `not_saved`, and
nothing there is pruned that run. For a chat's folder of images, the whole chat is `not_saved`: its
`.md` keeps its links, and the next run tries it again. An unusable disk stops the run, as above.

A folder that can't be entered either (mode `000`) isn't always handled item by item: for `files/`,
or the images of a chat that didn't change, the pull raises at its first look inside. Nothing in
that folder is deleted.

If a project's `project.md` or the memory in it (`/memory`) fails, that's one `not_saved` item
named `project.md`. So is an answer without its description, instructions, memory or controls;
one that has them empty is saved as usual. Its docs, conversations and files are still pulled, and
the old `project.md` is kept. In `pull_all` that project gets `ok=False`, with the exception in `error`;
`projects.pull` returns its result instead of raising, and `project pull` exits 1.

If the account has no organization with chats, `pull_all` and `pull_standalone` write and delete
nothing. Over a folder that already has a backup that's suspicious, so they raise `NotFoundError`
(the CLI exits 1). Otherwise they log a warning and return a result with nothing pulled, which only
names the organizations that should have been there (see below).

A manifest entry whose file name points outside its folder, also through a link, is ignored, and a
copy of the manifest is kept as `.claude-pull-manifest.json.corrupt`. If the manifest of `pull_all`
is missing or was set aside as corrupt, projects in two folders that only differ as `straße` and
`strasse` do are pulled into new ones, and the old folders are left for you to delete.

With `prune=True`, `pull_all` deletes the folder of a project that's gone from the web. If something
in it can't be deleted, the rest is, and it's one `not_saved` item, `project <folder> [<uuid>]:
local file (EACCES, folder not removed)`, in a result of its own with `deleted_on_web=True`. The
folder isn't in `deleted`, and every later prune tries again. A link in its place is never followed
or deleted, whatever it points to, so it's reported until you delete it. The exception is a link to
a live project's folder: that's one folder with two names, so it's left alone and not reported.

The same goes for a chat that's gone from the web and whose folder of images can't be removed: its
`.md` and its manifest entry stay, it's `not_saved` with `local file (EACCES, images not removed)`,
and every later prune tries again. A link in place of that folder is reported the same way.

With `prune`, a name that can't be looked at can't be compared with the others, so nothing that might
be the same file or folder is deleted: each one held back is reported as not saved and keeps its
entry, and the rest of the pull goes on.

A project can also fail as a whole: if its details, or its docs or conversations listing fails,
what comes after that in the project isn't pulled. A conversations listing that says there are more
but doesn't send them counts as failed, so nothing is pruned by mistake. (The standalone listing
raises if a full page brings nothing new, for the same reason.) In `pull_all` that project
gets `ok=False` and the others go on; `project pull` and `projects.pull` raise.

Any of these listings, and the ones of organizations, projects and memory files, also fails if it
doesn't come as a list, or if the memory one says there are more. The one of organizations also
fails if an entry isn't an object. Nothing is deleted because of it:
only an empty list means that everything is gone from the web. A warning in the log says which
listing or key was wrong, without quoting the answer.

### An organization that looks different

Only the organizations with chat are pulled: claude.ai says which in their `capabilities`. The
account-wide pulls (`pull_all`, `pull_standalone` and `memory.pull`) skip the others without asking
them for anything. Nothing of a skipped one is deleted, and the rest is pulled and pruned as usual.
It's reported, with or without `prune`, if it should have been there:

| The organization | Reported as |
|---|---|
| Its `capabilities` are missing, or aren't a list | `organization <id>: malformed (capabilities)` |
| It has no chat, but it was pulled into this folder before | `organization <id>: listing gone (no chat)` |
| It has no chat, and was never pulled here | Not reported: it's normal, like one only for the API |
| It's no longer on the account | Not reported: `prune` deletes its projects and standalone chats, like anything gone from the web. `memory.pull` never looks at its folder, so its memory files stay until you delete them by hand |

An organization whose `capabilities` can't be read isn't the same as one without chat.
`client.orgs.unreadable_ids()` names them. `claude-client project list` prints the projects it
could read, names each of those organizations on stderr and exits 1. If none of the others has
chat, a command that needs an organization exits 1 and names them too, except `project migrate`,
which looks for its projects in every organization.

To know where each item came from, `pull_all` and `pull_standalone` keep a `.claude-pull-orgs.json`
next to the manifest, with the ids that each organization listed. For an item that's gone from the
web and isn't in that file (it went before the file existed, or the file was deleted or damaged),
`prune` can't tell. While any organization is skipped, even one that never had chat, the item is kept
with a warning in the log. It's deleted once none is skipped.

If an organization loses chat for good, it's reported by every run. To stop that, delete
`.claude-pull-orgs.json` in both folders, and the organization's folder in the memory one. The next
run writes the file again without it. Its projects and chats stay on disk, with a warning in the log
when pruning, until you delete them by hand.

### Names on disk

A conversation is saved as `<title>-<first 8 characters of its uuid>.md`, and `pull_all` saves a
project in a folder named after it, with those 8 characters if another project has that name. Names
that some disks take for one count as the same name, like `Straße` and `Strasse` on macOS. Uuids
start with the time, so two items created within about a minute can share them. Then the full uuid
is used. An item that already has a short name keeps it.

An older version may have saved several chats in one file. Each is fetched again, into a file with
its full uuid. The shared file isn't rewritten: `--prune` deletes it if they were all saved, and one
that failed keeps it. Of several projects in one folder, also under two such names, the first keeps
the folder and the others are pulled into new ones. A prune never deletes a file or folder that is
another name of one it keeps.

### What a conversation's Markdown holds

Every message, content block, tool result item, attachment and file is in the `.md`, in full or
as a placeholder:

| In the chat | In the `.md` |
|---|---|
| Long pasted text | `[Pasted text]` (or `[Attachment: name]`), then all of it in a code fence, before the typed text |
| Image | A link to the saved file, or `[Image not downloaded: name]` |
| Any other uploaded file, or a file a tool made | `[File not downloaded: name]` |
| Link in a tool result | `- [title](url)`, never fetched |
| Thinking without its text | Its summary, or `[Thinking: no text provided]` |
| An attachment with an empty text | `[Attachment: name, no text provided]` |
| A null title | `Untitled`, also in the file name |
| Half an emoji, which no file can hold | Its escape: `\ud83d` (in docs, `project.md` and memory files too) |
| A part of a type this client doesn't know | `[Not shown: block of type "x"]` |
| A text, a tool call, a tool result or an attachment that came without its text, input or content, or with a null one | `[Not shown: block of type "text"]` (a tool call's and an attachment's also have their name) |
| A message that came without content, or with a null one | Its top-level text, or `[Not shown: message without content]` |
| A message whose parent is missing | In full, in a last section |

A chat that comes without its list of messages is `not_saved`, and its old copy is kept. So is one
with nothing to show, because at least one message or part lost its content and no other has any: it
would replace a good copy with a mark. The mark of an image or a file that wasn't downloaded doesn't
count as something to show, but the one of a type this client doesn't know does.

Only a missing or null field counts as lost. An empty one is normal, and leaves no mark, except an
attachment's text and a thinking block's (see the table). A chat that lost nothing is always saved,
even if it only has images.

A chat that has something to show but came with a part or a message's content missing is saved, with
the mark, and fetched again by every run until it comes whole.

The last four, and images that can't be had, are also in the pull result's `unrendered` list: one
entry per conversation, part and type, with a count, and the conversation's uuid in `id`. The
conversation itself is saved, so it keeps its `created` / `updated` status and isn't in `not_saved`.
The CLI lists them on stderr and still exits 0. They're reported by the run that renders the
conversation: on every run while a part of it is missing, and only once for the rest. The placeholder
is the lasting record.

`project export`, `conversations get` and `project migrate` write the same Markdown. They save
no images, so each one shows as `[Image not downloaded: name]`, and they don't report what's
unrendered. `project export` and `project migrate` do name each conversation they couldn't fetch:
the CLI writes the rest, lists them on stderr and exits 1; in Python they're in the `not_saved` of
`export_data` and `migrate_project` (`export` only returns the text). They do the same with a
knowledge doc that comes without its content, and `project migrate` with a description,
instructions or memory missing from the answer: none is copied as if it were empty. `project migrate`
also leaves out and names a conversation that lost content and has nothing else to show, like a pull.
If images are all it has left, it's left out too, since a migration saves none. `project export`
fails, and writes nothing, if the description, instructions, memory or controls are missing from the
answer. An unknown *field* inside a part of a known type isn't noticed.

### A project's uploaded files

claude.ai keeps the files uploaded to a project apart from its docs. `projects.pull` and
`pull_all` save them in the project's `files/`. A project without any gets no folder.

| In `files/` | What it is |
|---|---|
| `<file-uuid>-report.pdf` | The original, as it was uploaded |
| `<file-uuid>-diagram.png.converted.webp` | A copy claude.ai converted: an image's original isn't offered |
| `index.md` | Every file's real name, with a link to its copy or `[File not downloaded: name]` |

- **Original or converted.** A file only counts as the original if claude.ai offers it as such and
  its size is the one in the listing. Anything else is named `.converted`.
- **Incremental.** An uploaded file never changes, so one that's on disk isn't downloaded again
  (`--force` does). An unchanged project costs one extra request, plus one for each refused file.
- **No download.** claude.ai offers none for some files, like spreadsheets, and may refuse others for
  good (its own 403, a 404 or a 410). They're named in `index.md` and listed in `unrendered` on
  **every** run, and the CLI still exits 0. A refused one is asked for again each time, so it's
  saved if it ever works.
- **Failures.** A timeout or a 5xx is `not_saved`, and tried again on the next run.
- **Prune.** With `--prune`, a file that's gone on the web is deleted, unless a file with the same
  name is listed and has no copy yet: it may be the same file, uploaded again.
- **In a git repo.** Files are never rewritten, so git stores each one once. There's no size limit
  here, but GitHub rejects a push with a file over 100 MB.

`project export` and `project migrate` don't include these files.

### Upgrading an existing mirror

Conversations pulled by a version that left content out are fetched again **once**, on the first
pull after upgrading, though they didn't change on the web. No `--force` is needed. Only files
that gain content are rewritten (and any you edited by hand, as with `--force`), none is renamed,
and one that fails is tried again next time.
Each conversation's manifest entry records it (`render_version`).

The first account-wide pull also adds a `.claude-pull-orgs.json` to the folder of the projects and to
the one of the standalone chats (see [An organization that looks
different](#an-organization-that-looks-different)). It changes no other file, and older versions
ignore it.

**Don't run an older version on that mirror afterwards.** It writes the Markdown of what it fetches
without the new content. If it's from before `render_version`, it doesn't know that manifest field
either, so it sets the manifest aside as corrupt and fetches everything again. Upgrading again
repairs it.

## Development

```bash
uv run ruff check --fix .   # lint
uv run pyright              # type check (also in CI)
uv run pytest tests/ -v     # tests
```

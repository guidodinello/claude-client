"""
Client for the Claude.ai unofficial web API.

Resource-namespaced, matching the shape of the official Anthropic SDK
(`client.messages.create`, ...):

    client.orgs             list orgs, chat-capable org ids
    client.projects         list/get/find/update, plus composite export/pull/pull_all
    client.docs             list/get/rm/push/pull within a project
    client.files            list the files uploaded to a project (pulled by projects.pull)
    client.conversations    list/get/pull within a project; list_standalone/pull_standalone
                            for non-project chats, account-wide
    client.memory           read-only project + org memory
    client.scheduled_tasks  run a Projects/Cowork scheduled task immediately

Each resource holds a reference to the shared `Transport`, which owns the session
token, headers, raw HTTP verbs, and org resolution. See `_transport.py`.
"""

from ._transport import Transport
from .resources import (
    ConversationsResource,
    DocsResource,
    FilesResource,
    MemoryResource,
    OrgsResource,
    ScheduledTasksResource,
)
from .resources.projects import ProjectsResource


class ClaudeClient:
    """Client for the Claude.ai unofficial web API."""

    def __init__(self, session_token: str | None = None, *, org_id: str | None = None) -> None:
        self._transport = Transport(session_token, org_id=org_id)
        self.orgs = OrgsResource(self._transport)
        self.docs = DocsResource(self._transport)
        self.conversations = ConversationsResource(self._transport)
        self.files = FilesResource(self._transport)
        self.memory = MemoryResource(self._transport)
        self.scheduled_tasks = ScheduledTasksResource(self._transport)
        self.projects = ProjectsResource(
            self._transport,
            docs=self.docs,
            conversations=self.conversations,
            files=self.files,
            memory=self.memory,
        )

    @property
    def org_id(self) -> str:
        return self._transport.org_id

    def update_token(self, session_token: str) -> None:
        self._transport.update_token(session_token)

    def scoped(self, org_id: str) -> "ClaudeClient":
        """A client sharing this account's token but pinned to a specific org."""
        return ClaudeClient(self._transport.session_token, org_id=org_id)

    def for_project(self, project_id: str) -> "ClaudeClient":
        """
        A client pinned to the org that owns project_id.

        On a multi-org account, every project-scoped resource method (docs, conversations,
        files, memory, projects.get/update) requires a pinned org — `org_id` raises
        `AmbiguousOrgError` otherwise. This is the one-call fix: it looks up the owning
        org via `projects.find_org()` (one round trip, walks every org on the account,
        not just chat-capable ones — broader is safer for a lookup) and returns a client
        scoped to it. Safe to call on an unpinned client since `find_org` never touches
        `org_id` itself.
        """
        return self.scoped(self.projects.find_org(project_id))

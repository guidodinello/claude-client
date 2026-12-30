"""A small in-memory claude.ai, so tests describe remote state instead of response order.

`FakeClaude` answers the endpoints of pulls, migrations and uploads, by URL. `faults` maps a URL
fragment to what the server does instead: an exception to raise, or a `FakeResponse` to return.
"""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Self
from unittest.mock import patch
from urllib.parse import parse_qsl

import pytest
from curl_cffi.requests.exceptions import HTTPError

ORG = "org-1"
ABSENT = object()  # a field that claude.ai leaves out
ROOT_MESSAGE = "00000000-0000-4000-8000-000000000000"
IMAGE_BYTES = b"RIFF fake webp"
PDF_BYTES = b"%PDF fake \xff\x00"
_MAX_REQUESTS = 2000  # far more than any test needs
_JSON = {"content-type": "application/json"}


class FakeResponse:
    """Parses its body for real, so malformed JSON fails the way it does in production."""

    def __init__(self, body: str | bytes, status: int = 200, headers: dict | None = None) -> None:
        self.content = body if isinstance(body, bytes) else body.encode()
        self.status_code = status
        self.headers = headers or {}

    @classmethod
    def of(cls, data: object, status: int = 200) -> Self:
        return cls(json.dumps(data), status, _JSON)

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> object:
        return json.loads(self.content)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP Error {self.status_code}", 0, self)


def status(code: int) -> FakeResponse:
    """claude.ai's own JSON error answer."""
    return FakeResponse.of({"error": {"type": "synthetic"}}, code)


# What every endpoint answers to an invalid token (probed live on 2026-12-29).
DEAD_TOKEN = FakeResponse.of(
    {
        "type": "error",
        "error": {
            "type": "permission_error",
            "details": {"error_code": "account_session_invalid"},
        },
    },
    403,
)
CLOUDFLARE = FakeResponse("<html></html>", 403, {"cf-mitigated": "challenge"})
MALFORMED = FakeResponse('{"cut": ', 200, _JSON)


def _misbehave(fault: Exception | FakeResponse) -> FakeResponse:
    if isinstance(fault, Exception):
        raise fault
    return fault


def message(text: str | None, *, files: list[dict] | None = None) -> dict:
    return {
        "uuid": "m1",
        "sender": "human",
        "parent_message_uuid": ROOT_MESSAGE,
        "content": None if text is None else [{"type": "text", "text": text}],
        "files": files or [],
    }


def image(file_uuid: str) -> dict:
    return {
        "file_kind": "image",
        "file_uuid": file_uuid,
        "file_name": "shot.png",
        "preview_url": f"/api/{ORG}/files/{file_uuid}/preview",
    }


class FakeClaude:
    def __init__(self) -> None:
        self.orgs: list[str] = [ORG]
        self.capabilities: dict[str, object] = {}  # an org's, or ABSENT; ["chat"] if not here
        self.projects: dict[str, dict] = {}
        self.docs: dict[str, list[dict]] = {}
        self.conversations: dict[str, dict] = {}
        self.files: dict[str, list[dict]] = {}  # uploaded to a project
        self.file_bodies: dict[str, bytes] = {}
        self.memories: dict[str, str] = {}  # each project's legacy memory
        self.trims_names = False  # whether a new doc's name loses its surrounding spaces
        # {org: {path: (version, content)}}; an org that is absent answers 404.
        self.memory: dict[str, dict[str, tuple[str, str | None]]] = {ORG: {}}
        self.faults: dict[str, Exception | FakeResponse] = {}
        # From the first request matching this on, every answer is DEAD_TOKEN.
        self.token_dies_at: str | None = None
        self.token_is_dead = False
        self.requested: list[str] = []  # every URL asked for, in order
        self.cookies: list[str] = []  # the Cookie header of each request, in order
        self.timeouts: dict[str, float] = {}  # the one each URL was last asked for with
        self.page_cap = 1000  # the most chats a listing page holds, whatever limit it's asked for

    def add_project(self, uuid: str, name: str | None = "Project", *, org: str = ORG) -> str:
        self.projects[uuid] = {
            "org": org,
            "uuid": uuid,
            "name": name,
            "description": "",
            "prompt_template": "",
        }
        self.docs[uuid] = []
        self.files[uuid] = []
        return uuid

    def add_doc(self, project: str, uuid: str, name: str, **content: object) -> None:
        """
        Pass `content=...`; leave it out for a doc the server lists without content. Anything
        else, like `created_at`, is listed as it is.
        """
        self.docs[project].append({"uuid": uuid, "file_name": name, **content})

    def add_file(
        self,
        project: str,
        uuid: str,
        name: str | None,
        *,
        kind: str = "document",
        body: bytes = PDF_BYTES,
        **fields: object,
    ) -> None:
        """
        A file uploaded to a project. A "document" has its original to download, an "image"
        only a preview, and a "blob" nothing. `fields` replace what the listing says of it.
        """
        base = f"/api/{ORG}/files/{uuid}"
        document = {"url": f"{base}/document_pdf"} if kind == "document" else None
        preview = {"url": f"{base}/preview"} if kind == "image" else None
        self.file_bodies[uuid] = body
        self.files[project].append(
            {
                "file_kind": kind,
                "file_name": name,
                "file_uuid": uuid,
                "uuid": uuid,
                "size_bytes": len(body),
                "path": f"/synthetic/path/{uuid}",
                "document_asset": document,
                "preview_asset": preview,
                "preview_url": preview and preview["url"],
                **fields,
            }
        )

    def add_chat(
        self,
        uuid: str,
        title: str | None = "Chat",
        text: str | None = "hello",
        *,
        project: str | None = None,
        updated_at: str = "t1",
        files: list[dict] | None = None,
        messages: list[dict] | None = None,
        org: str = ORG,
        created_at: str | None = None,
    ) -> None:
        """Pass `messages` for anything beyond one human message with `text` and `files`."""
        self.conversations[uuid] = {
            "org": org,
            "uuid": uuid,
            "name": title,
            "updated_at": updated_at,
            "project_uuid": project,
            "chat_messages": [message(text, files=files)] if messages is None else messages,
        }
        if created_at is not None:  # the markdown shows it, so only when a test needs it
            self.conversations[uuid]["created_at"] = created_at

    def chat_requests(self) -> list[str]:
        """The uuid of every chat whose messages were fetched so far, in order."""
        found = (re.search(r"/chat_conversations/([^/?]+)", url) for url in self.requested)
        return [match[1] for match in found if match]

    # ------------------------------------------------------------------ http

    @contextmanager
    def serve(self) -> Iterator[Self]:
        with patch("claude_client._transport.requests") as http:
            http.get.side_effect = self._get
            http.post.side_effect = self._post
            http.put.side_effect = self._put
            http.delete.side_effect = self._delete
            yield self

    def _get(self, url: str, *, headers: dict, timeout: float, **_kw: object) -> FakeResponse:
        self.cookies.append(headers["Cookie"])
        self.timeouts[url] = timeout
        return self._answer(url, None)

    def _post(self, url: str, *, headers: dict, data: str, **_kw: object) -> FakeResponse:
        self.cookies.append(headers["Cookie"])
        return self._answer(url, json.loads(data))

    def _put(self, url: str, *, headers: dict, data: str, **_kw: object) -> FakeResponse:
        self.cookies.append(headers["Cookie"])
        return self._answer(url, json.loads(data))

    def _delete(self, url: str, *, headers: dict, **_kw: object) -> FakeResponse:
        self.cookies.append(headers["Cookie"])
        self.requested.append(url)
        for fragment, fault in self.faults.items():
            if fragment in url:
                return _misbehave(fault)
        match url.removeprefix("https://claude.ai/api/").split("/"):
            case ["organizations", _, "projects", project, "docs", uuid]:
                self.docs[project] = [d for d in self.docs[project] if d["uuid"] != uuid]
                return FakeResponse("", 204)
        pytest.fail(f"unexpected DELETE {url}")

    def _create_doc(self, project: str, payload: dict) -> FakeResponse:
        doc = {"uuid": f"created-{len(self.requested)}", **payload}
        if self.trims_names:
            doc["file_name"] = doc["file_name"].strip()
        self.docs[project].append(doc)
        return FakeResponse.of(doc, 201)

    def _update_project(self, project: str, payload: dict) -> FakeResponse:
        if not payload:  # the real API refuses a PUT that changes nothing
            return status(400)
        self.projects[project].update(payload)
        return FakeResponse.of(self.projects[project])

    def _answer(self, url: str, payload: dict | None) -> FakeResponse:
        def asks_for(fragment: str) -> bool:
            return fragment in url or bool(payload and fragment == payload.get("path"))

        self.requested.append(url)
        if len(self.requested) > _MAX_REQUESTS:
            pytest.fail("endless requests")  # not an Exception, so no pull can swallow it
        if self.token_dies_at and asks_for(self.token_dies_at):
            self.token_is_dead = True
        if self.token_is_dead:
            return DEAD_TOKEN
        for fragment, fault in self.faults.items():
            if asks_for(fragment):
                return _misbehave(fault)
        path, _, query = url.removeprefix("https://claude.ai/api/").partition("?")
        if path == "organizations":
            return FakeResponse.of([self._organization(org) for org in self.orgs])
        if re.fullmatch(r"[^/]+/files/[^/]+/preview", path):
            return FakeResponse(IMAGE_BYTES, 200, {"content-type": "image/webp"})
        if document := re.fullmatch(r"[^/]+/files/([^/]+)/document_pdf", path):
            body = self.file_bodies[document[1]]
            return FakeResponse(body, 200, {"content-type": "application/pdf"})
        org, *rest = path.partition("/")[2].split("/")
        match rest:
            case ["projects"]:
                return FakeResponse.of([p for p in self.projects.values() if p["org"] == org])
            case ["projects", project] if payload is not None:
                return self._update_project(project, payload)
            case ["projects", project]:
                return FakeResponse.of(self.projects[project])
            case ["projects", project, "docs"] if payload is not None:
                return self._create_doc(project, payload)
            case ["projects", project, "docs"]:
                return FakeResponse.of(self.docs[project])
            case ["projects", project, "docs", uuid]:
                return FakeResponse.of(next(d for d in self.docs[project] if d["uuid"] == uuid))
            case ["projects", project, "files"]:
                return FakeResponse.of(self.files[project])
            case ["projects", project, "conversations_v2"]:
                chats = [c for c in self.conversations.values() if c["project_uuid"] == project]
                page, has_more = self._page(chats, query)
                return FakeResponse.of({"data": page, "pagination": {"has_more": has_more}})
            case ["chat_conversations"]:
                chats = [c for c in self.conversations.values() if c["org"] == org]
                return FakeResponse.of(self._page(chats, query)[0])
            case ["chat_conversations", uuid]:
                return FakeResponse.of(self.conversations[uuid])
            case ["memory"]:
                memory = self.memories.get(dict(parse_qsl(query)).get("project_uuid", ""), "")
                return FakeResponse.of({"memory": memory, "controls": []})
            case ["cowork", "scheduled_tasks", _, "run"] if payload is not None:
                return FakeResponse.of({})
            case ["melange", verb]:
                return self._melange(org, verb, payload or {})
        pytest.fail(f"unexpected URL {url}")  # not an Exception, like the one above

    def _organization(self, org: str) -> dict:
        capabilities = self.capabilities.get(org, ["chat"])
        known = {} if capabilities is ABSENT else {"capabilities": capabilities}
        return {"uuid": org, "name": f"{org}'s name", **known}

    def _page(self, chats: list[dict], query: str) -> tuple[list[dict], bool]:
        """The chats a listing's `limit` and `offset` ask for, and whether there are more."""
        asked = {key: int(value) for key, value in parse_qsl(query)}
        end = asked["offset"] + min(asked["limit"], self.page_cap)
        return chats[asked["offset"] : end], end < len(chats)

    def _melange(self, org: str, verb: str, payload: dict) -> FakeResponse:
        if org not in self.memory:
            return status(404)
        files = self.memory[org]
        if verb == "list":
            return FakeResponse.of(
                {"data": [{"path": path, "version": v} for path, (v, _) in files.items()]}
            )
        version, content = files[payload["path"]]
        return FakeResponse.of({"path": payload["path"], "version": version, "content": content})

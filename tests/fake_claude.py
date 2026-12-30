"""A small in-memory claude.ai, trimmed from claude-client's `tests/fake_claude.py`.

`FakeClaude` answers the endpoints a backup uses, by URL. `faults` maps a URL fragment to
what the server does instead: an exception to raise, or a `FakeResponse` to return. It
stands in for the client's whole HTTP module, so nothing can reach the network.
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
HTML_PAGE = FakeResponse("<html></html>", 200, {"content-type": "text/html"})


def image(file_uuid: str) -> dict:
    return {
        "file_kind": "image",
        "file_uuid": file_uuid,
        "file_name": "shot.png",
        "preview_url": f"/api/{ORG}/files/{file_uuid}/preview",
    }


class FakeClaude:
    def __init__(self) -> None:
        # {organization uuid: its capabilities}. None: it's listed without any.
        self.orgs: dict[str, list[str] | None] = {ORG: ["chat"]}
        self.projects: dict[str, dict] = {}
        self.docs: dict[str, list[dict]] = {}
        self.conversations: dict[str, dict] = {}
        self.files: dict[str, list[dict]] = {}  # uploaded to a project
        self.memory: dict[tuple[str, str], str] = {}  # {(organization, path): content}
        self.faults: dict[str, Exception | FakeResponse] = {}
        # From the first request matching this on, every answer is DEAD_TOKEN.
        self.token_dies_at: str | None = None
        self.token_is_dead = False
        self.requested: list[str] = []  # every URL asked for, in order

    def add_project(self, uuid: str, name: str = "Project", *, org: str = ORG) -> str:
        self.projects[uuid] = {
            "uuid": uuid,
            "organization_uuid": org,
            "name": name,
            "description": "",
            "prompt_template": "",
        }
        self.docs[uuid] = []
        self.files[uuid] = []
        return uuid

    def add_doc(self, project: str, uuid: str, name: str, **content: object) -> None:
        """Pass `content=...`; leave it out for a doc the server lists without content."""
        self.docs[project].append({"uuid": uuid, "file_name": name, **content})

    def add_file(self, project: str, uuid: str, name: str, *, kind: str = "document") -> None:
        """A "document" has its original to download, a "blob" nothing."""
        url = f"/api/{ORG}/files/{uuid}/document_pdf"
        self.files[project].append(
            {
                "file_kind": kind,
                "file_name": name,
                "file_uuid": uuid,
                "uuid": uuid,
                "size_bytes": len(PDF_BYTES),
                "document_asset": {"url": url} if kind == "document" else None,
                "preview_asset": None,
                "preview_url": None,
            }
        )

    def add_chat(
        self,
        uuid: str,
        title: str = "Chat",
        text: str = "hello",
        *,
        project: str | None = None,
        updated_at: str = "t1",
        files: list[dict] | None = None,
        org: str = ORG,
    ) -> None:
        self.conversations[uuid] = {
            "uuid": uuid,
            "organization_uuid": org,
            "name": title,
            "updated_at": updated_at,
            "project_uuid": project,
            "chat_messages": [
                {
                    "uuid": "m1",
                    "sender": "human",
                    "parent_message_uuid": ROOT_MESSAGE,
                    "content": [{"type": "text", "text": text}],
                    "files": files or [],
                }
            ],
        }

    def add_memory(self, path: str, content: str, *, org: str = ORG) -> None:
        self.memory[org, path] = content

    # ------------------------------------------------------------------ http

    @contextmanager
    def serve(self) -> Iterator[Self]:
        with patch("claude_client._transport.requests") as http:
            http.get.side_effect = lambda url, **_kw: self._answer(url, None)
            http.post.side_effect = lambda url, *, data, **_kw: self._answer(url, json.loads(data))
            yield self

    def _answer(self, url: str, payload: dict | None) -> FakeResponse:
        def asks_for(fragment: str) -> bool:
            return fragment in url or bool(payload and fragment == payload.get("path"))

        self.requested.append(url)
        if len(self.requested) > _MAX_REQUESTS:
            pytest.fail("endless requests")
        if self.token_dies_at and asks_for(self.token_dies_at):
            self.token_is_dead = True
        if self.token_is_dead:
            return DEAD_TOKEN
        for fragment, fault in self.faults.items():
            if asks_for(fragment):
                if isinstance(fault, Exception):
                    raise fault
                return fault
        path, _, query = url.removeprefix("https://claude.ai/api/").partition("?")
        if path == "organizations":
            return FakeResponse.of(
                [
                    {"uuid": org, "name": org}
                    | ({} if capabilities is None else {"capabilities": capabilities})
                    for org, capabilities in self.orgs.items()
                ]
            )
        if re.fullmatch(r"[^/]+/files/[^/]+/preview", path):
            return FakeResponse(IMAGE_BYTES, 200, {"content-type": "image/webp"})
        if re.fullmatch(r"[^/]+/files/[^/]+/document_pdf", path):
            return FakeResponse(PDF_BYTES, 200, {"content-type": "application/pdf"})
        org = path.split("/")[1]
        match path.split("/")[2:]:
            case ["projects"]:
                return FakeResponse.of(_of(org, self.projects))
            case ["projects", project]:
                return FakeResponse.of(self.projects[project])
            case ["projects", project, "docs"]:
                return FakeResponse.of(self.docs[project])
            case ["projects", project, "files"]:
                return FakeResponse.of(self.files[project])
            case ["projects", project, "conversations_v2"]:
                chats = [c for c in self.conversations.values() if c["project_uuid"] == project]
                page, has_more = _page(chats, query)
                return FakeResponse.of({"data": page, "pagination": {"has_more": has_more}})
            case ["chat_conversations"]:
                return FakeResponse.of(_page(_of(org, self.conversations), query)[0])
            case ["chat_conversations", uuid]:
                return FakeResponse.of(self.conversations[uuid])
            case ["memory"]:
                return FakeResponse.of({"memory": "", "controls": []})
            case ["melange", "list"]:
                paths = [p for o, p in self.memory if o == org]
                return FakeResponse.of({"data": [{"path": p, "version": "v1"} for p in paths]})
            case ["melange", "read"]:
                content = self.memory[org, (payload or {})["path"]]
                return FakeResponse.of({"version": "v1", "content": content})
        # Not an Exception, so no pull can swallow it as one item's failure.
        pytest.fail(f"unexpected URL {url}")


def _of(org: str, items: dict[str, dict]) -> list[dict]:
    return [item for item in items.values() if item["organization_uuid"] == org]


def _page(chats: list[dict], query: str) -> tuple[list[dict], bool]:
    """The chats a listing's `limit` and `offset` ask for, and whether there are more."""
    asked = {key: int(value) for key, value in parse_qsl(query)}
    end = asked["offset"] + asked["limit"]
    return chats[asked["offset"] : end], end < len(chats)

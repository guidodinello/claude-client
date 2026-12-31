"""Fixtures for every test."""

from types import SimpleNamespace

import pytest
from curl_cffi import requests


def _refuse(url: str, *_args: object, **_kwargs: object) -> None:
    pytest.fail(f"a test tried to reach {url}: serve it with FakeClaude or patch the HTTP layer")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """
    Fail any test that sends a real request.

    curl_cffi talks through its own C library, so blocking Python's sockets doesn't stop it:
    the client's HTTP module is replaced instead. A test that patches it goes on top.
    """
    # `Response` is the real class: the annotations in _transport name it.
    guard = SimpleNamespace(
        Response=requests.Response, get=_refuse, post=_refuse, put=_refuse, delete=_refuse
    )
    monkeypatch.setattr("claude_client._transport.requests", guard)

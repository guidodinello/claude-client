"""The suite's own safety nets: no real request, and an alarm that a pull can't swallow."""

import pytest

from claude_client import ClaudeClient
from claude_client._transport import Transport

from .fake_claude import ORG, FakeClaude, image

TOKEN = "sk-ant-sid01-marker-token"
LOCAL = "http://127.0.0.1:1/"  # nothing listens there, so even a broken guard stays offline


@pytest.mark.parametrize(
    "send",
    [
        lambda transport: transport.get(LOCAL),
        lambda transport: transport.post(LOCAL, {}),
        lambda transport: transport.put(LOCAL, {}),
        lambda transport: transport.delete(LOCAL),
    ],
    ids=["get", "post", "put", "delete"],
)
def test_an_unpatched_request_fails_the_test(send):
    with pytest.raises(pytest.fail.Exception, match=f"tried to reach {LOCAL}"):
        send(Transport(TOKEN))


@pytest.mark.parametrize("address", [f"/api/{ORG}/unknown", "/api/oops"])
def test_an_address_the_fake_does_not_know_fails_the_test_inside_a_pull(tmp_path, address):
    with FakeClaude().serve() as server:
        server.add_chat("c1", files=[image("f1") | {"preview_url": address}])

        with pytest.raises(pytest.fail.Exception, match=f"unexpected URL .*{address}"):
            ClaudeClient(TOKEN).conversations.pull_standalone(tmp_path)

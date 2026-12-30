"""A pull's statuses are `PullStatus` members, which read exactly like the words they replaced."""

import json

import pytest

from claude_client import ClaudeClient, PullReport, PullStatus

from .fake_claude import ORG, FakeClaude, image, status

TOKEN = "sk-ant-sid01-test"
P = "p1"
WORDS = [
    "created",
    "updated",
    "unchanged",
    "deleted",
    "not_saved",
    "content_missing",
    "failed",
    "rejected",
]


def _statuses(client, out, **options) -> list[str]:
    """Every status of a project pull and a memory pull."""
    project = client.projects.pull(P, out / "project", **options)
    reports = (project.project, project.docs, project.conversations, project.files)
    memory = client.memory.pull(out / "memory", **options)
    return [value for report in (*reports, memory) for value in report.values()]


def test_a_pull_reports_every_status_as_a_member(tmp_path):
    server = FakeClaude()
    server.add_project(P)
    server.add_doc(P, "d1", "kept.md", content="same")
    server.add_doc(P, "d2", "edited.md", content="first")
    server.add_doc(P, "d3", "gone.md", content="for now")
    server.add_doc(P, "d4", "lost.md", content=None)
    server.add_chat("kept-chat", "kept", project=P)
    server.add_chat("gone-chat", "gone", project=P, files=[image("img-1")])
    server.add_chat("bad-chat", "bad", project=P)
    server.add_chat("shot-chat", "shot", project=P, files=[image("img-2")])
    server.add_file(P, "file-1", "kept.pdf")
    server.add_file(P, "file-2", "gone.pdf")
    server.memory[ORG] = {
        "/kept.md": ("v1", "same"),
        "/gone.md": ("v1", "for now"),
        "/broken.md": ("v1", "never read"),
        "/../unsafe.md": ("v1", "never written"),
    }
    server.faults = {
        "chat_conversations/bad-chat": status(500),
        "files/img-2/preview": status(500),
        "/broken.md": status(500),
    }

    with server.serve():
        client = ClaudeClient(TOKEN)
        first = _statuses(client, tmp_path)
        server.docs[P][1]["content"] = "second"
        del server.docs[P][2]
        del server.conversations["gone-chat"]
        del server.files[P][1]
        del server.memory[ORG]["/gone.md"]
        second = _statuses(client, tmp_path, prune=True)

    assert {type(value) for value in first + second} == {PullStatus}
    assert set(first + second) == set(PullStatus)


def test_the_statuses_are_the_words_pulls_always_reported():
    assert [member.value for member in PullStatus] == WORDS


@pytest.mark.parametrize("word", WORDS)
def test_a_status_reads_like_its_word(word):
    member = PullStatus(word)
    report = PullReport()
    report["a.md"] = member

    assert member == word
    assert hash(member) == hash(word)
    assert (str(member), f"{member}", repr(member)) == (word, word, repr(word))
    assert json.dumps(report) == json.dumps({"a.md": word})
    assert repr(report) == repr({"a.md": word})
    assert repr(dict(report)) == repr({"a.md": word})

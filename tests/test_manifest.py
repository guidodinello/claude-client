import json

import pytest

from claude_client._manifest import MANIFEST_NAME, ManifestEntry, load, prune_targets, save


def test_load_missing_manifest_returns_empty(tmp_path):
    assert load(tmp_path) == {}


def test_load_corrupt_manifest_returns_empty_and_backs_up_original(tmp_path):
    manifest_path = tmp_path / MANIFEST_NAME
    manifest_path.write_text("not json")

    assert load(tmp_path) == {}
    assert not manifest_path.exists()  # moved aside, not left in place
    assert (tmp_path / (MANIFEST_NAME + ".corrupt")).read_text() == "not json"


@pytest.mark.parametrize("content", [b"\xff\xfe not utf-8", b"[]", b"null", b'"text"', b"3"])
def test_a_manifest_that_is_no_manifest_is_corrupt(tmp_path, content):
    (tmp_path / MANIFEST_NAME).write_bytes(content)

    assert load(tmp_path) == {}
    assert (tmp_path / (MANIFEST_NAME + ".corrupt")).read_bytes() == content


@pytest.mark.parametrize(
    "entry",
    [
        {"filename": name}
        for name in ("..", "../a.md", "a/../../b.md", "/tmp/a.md", "", ".", "./", "a\0.md", None, 3)
    ]
    + [{}, None, "a.md", ["a.md"]],
)
def test_only_an_entry_with_an_unsafe_name_is_dropped(tmp_path, entry, caplog):
    path = tmp_path / MANIFEST_NAME
    path.write_text(json.dumps({"bad": entry, "good": {"filename": "good.md"}}))
    before = path.read_bytes()

    assert load(tmp_path) == {"good": ManifestEntry("good.md")}

    assert (tmp_path / (MANIFEST_NAME + ".corrupt")).read_bytes() == before
    assert path.read_bytes() == before  # a run that stops now has lost nothing
    assert "bad" in caplog.text


@pytest.mark.parametrize("name", ["a.md", "topics/deep/x.md", "..a.md", "a..md", ".hidden", "..."])
def test_a_name_inside_the_folder_is_kept(tmp_path, name):
    save(tmp_path, {"one": ManifestEntry(name)})

    assert load(tmp_path) == {"one": ManifestEntry(name)}
    assert not (tmp_path / (MANIFEST_NAME + ".corrupt")).exists()


def test_an_unknown_field_still_makes_the_whole_manifest_corrupt(tmp_path):
    raw = {"new": {"filename": "a.md", "later": 1}, "old": {"filename": "b.md"}}
    (tmp_path / MANIFEST_NAME).write_text(json.dumps(raw))

    assert load(tmp_path) == {}
    assert not (tmp_path / MANIFEST_NAME).exists()


def test_save_and_load_round_trip(tmp_path):
    entries = {"doc-1": ManifestEntry(filename="notes.md", updated_at="2024-01-01")}
    save(tmp_path, entries)
    assert load(tmp_path) == entries


def test_an_entry_without_a_date_does_not_make_the_manifest_corrupt(tmp_path):
    """Its date is left out of the file, and such files are already on disk."""
    entries = {
        "odd": ManifestEntry(filename="odd.md", updated_at=None),
        "good": ManifestEntry(filename="good.md", updated_at="2024-01-01"),
    }
    save(tmp_path, entries)

    assert json.loads((tmp_path / MANIFEST_NAME).read_text())["odd"] == {"filename": "odd.md"}
    assert load(tmp_path) == entries


def test_save_does_not_leave_a_temp_file_behind(tmp_path):
    save(tmp_path, {"doc-1": ManifestEntry(filename="notes.md", updated_at="")})
    assert not (tmp_path / (MANIFEST_NAME + ".tmp")).exists()
    assert (tmp_path / MANIFEST_NAME).exists()


def _none_held(uuid: str, filename: str, exc: OSError) -> None:
    raise AssertionError(f"held back {filename}: {exc}")


def test_prune_targets_empty_manifest(tmp_path):
    current = {"doc-1": ManifestEntry(filename="notes.md", updated_at="")}
    assert prune_targets({}, current, directory=tmp_path, on_held=_none_held) == []


def test_prune_targets_uuid_present_and_unchanged_is_kept(tmp_path):
    entry = ManifestEntry(filename="notes.md", updated_at="")
    previous = {"doc-1": entry}
    current = {"doc-1": entry}
    assert prune_targets(previous, current, directory=tmp_path, on_held=_none_held) == []


def test_prune_targets_uuid_absent_from_current_is_pruned(tmp_path):
    previous = {
        "doc-1": ManifestEntry(filename="notes.md", updated_at=""),
        "doc-2": ManifestEntry(filename="other.md", updated_at=""),
    }
    current = {"doc-1": previous["doc-1"]}
    assert prune_targets(previous, current, directory=tmp_path, on_held=_none_held) == [
        ("doc-2", "other.md")
    ]


def test_prune_targets_renamed_uuid_prunes_old_filename(tmp_path):
    """A uuid still present but resolved to a new filename orphans its old one."""
    previous = {"doc-1": ManifestEntry(filename="old-name.md", updated_at="")}
    current = {"doc-1": ManifestEntry(filename="new-name.md", updated_at="")}
    assert prune_targets(previous, current, directory=tmp_path, on_held=_none_held) == [
        ("doc-1", "old-name.md")
    ]


def test_prune_targets_never_deletes_a_filename_claimed_by_another_live_uuid(tmp_path):
    """A deleted doc's old filename must not be pruned if a different uuid reused it
    this run (freed-name reuse) — deleting it would destroy the new doc's file."""
    previous = {"doc-1": ManifestEntry(filename="notes.md", updated_at="")}
    current = {"doc-2": ManifestEntry(filename="notes.md", updated_at="")}
    assert prune_targets(previous, current, directory=tmp_path, on_held=_none_held) == []

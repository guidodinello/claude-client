"""Which organization each item of a pulled folder came from.

`pull_all` and `pull_standalone` keep every organization of the account in one folder. An
organization that is skipped, because its `capabilities` can't be read or don't have chat any
more, lists nothing: without this record, a prune would take its items for deleted ones.

It's a file of its own because an older client reads a manifest with a new field as corrupt.
Without the file, or with a damaged one, nothing is known about where the items came from.
"""

import json
from collections.abc import Container, Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path

from logger import get_logger

from . import _manifest
from ._files import save_text
from ._outcome import FailureCause, ItemKind, NotSaved, PullReport
from ._transport import AccountOrgs

logger = get_logger(__name__)

RECORD_NAME = ".claude-pull-orgs.json"


def load(directory: Path) -> dict[str, set[str]]:
    """The ids of the items each organization had here, {} if that isn't known."""
    path = directory / RECORD_NAME
    try:
        raw = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except ValueError:  # invalid UTF-8 and JSON are both one
        raw = None
    if not isinstance(raw, dict) or not all(_is_ids(ids) for ids in raw.values()):
        logger.warning("Ignoring %s, which is damaged. It will be written again.", path)
        return {}
    return {org_id: set(ids) for org_id, ids in raw.items()}


def _is_ids(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def save(
    directory: Path,
    recorded: Mapping[str, AbstractSet[str]],
    listed: Mapping[str, AbstractSet[str]],
    orgs: AccountOrgs,
    tracked: AbstractSet[str],
) -> None:
    """
    Add what each organization listed in this run to what was `recorded` before.

    Call it before saving the manifest, whose ids until now are `tracked`. If the run is cut off
    in between, the record knows more than the manifest, which is harmless. The other way
    around, the manifest would have items from nobody knows where.

    An organization listed in this run is there even without items, so that it's missed if it
    loses chat, and a skipped one stays there. An id that isn't listed any more stays for as
    long as the manifest has it, so a pruned one goes in the next run.
    """
    listed_now = set().union(*listed.values())
    record = {org_id: set(ids) for org_id, ids in listed.items()}
    for org_id, ids in recorded.items():
        left = (ids - listed_now) & tracked
        if left or org_id in orgs.skipped:
            record.setdefault(org_id, set()).update(left)
    payload = {org_id: sorted(ids) for org_id, ids in record.items()}
    save_text(directory / RECORD_NAME, json.dumps(payload, indent=2, sort_keys=True))


def report_missing(report: PullReport, orgs: AccountOrgs, known: Container[str]) -> None:
    """
    Report the organizations that should have been pulled and weren't.

    One whose `capabilities` can't be read is always reported. One without chat only if it's
    `known`, which means that it was pulled here before: many never have chat.
    """
    missing = [(org_id, FailureCause.MALFORMED, "capabilities") for org_id in orgs.unreadable]
    missing += [
        (org_id, FailureCause.LISTING_GONE, "no chat")
        for org_id in orgs.without_chat
        if org_id in known
    ]
    for org_id, cause, detail in missing:
        report.fail(NotSaved(ItemKind.ORGANIZATION, org_id, org_id, cause, detail))


def entries_to_keep(
    directory: Path,
    previous: Mapping[str, _manifest.ManifestEntry],
    listed: Mapping[str, AbstractSet[str]],
    recorded: Mapping[str, AbstractSet[str]],
    orgs: AccountOrgs,
) -> dict[str, _manifest.ManifestEntry]:
    """
    The entries of the `previous` manifest that weren't listed only because their organization
    was skipped, or that may be: nothing says where they came from, and one was skipped.

    They're kept even if their file is gone. A chat may still have its images.
    """
    if not orgs.skipped:
        return {}
    known = set().union(*recorded.values())
    from_skipped = set().union(*(recorded.get(org_id, set()) for org_id in orgs.skipped))
    listed_now = set().union(*listed.values())
    gone = {uuid: entry for uuid, entry in previous.items() if uuid not in listed_now}
    unknown = {uuid: entry for uuid, entry in gone.items() if uuid not in known}
    on_disk = sum((directory / entry.filename).exists() for entry in unknown.values())
    if on_disk:
        logger.warning(
            "Keeping %d item(s) in %s that aren't on the web any more: they may be from an"
            " organization that was skipped (%s), and nothing says which one they came from",
            on_disk,
            directory,
            ", ".join(orgs.skipped),
        )
    return unknown | {uuid: entry for uuid, entry in gone.items() if uuid in from_skipped}

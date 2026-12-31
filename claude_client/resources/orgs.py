from __future__ import annotations

import builtins

from .._transport import Transport
from ..models import OrgDict


class OrgsResource:
    """Organizations on the authenticated account."""

    def __init__(self, transport: Transport) -> None:
        self._t = transport

    def list(self) -> list[OrgDict]:
        return self._t.list_organizations()

    # `builtins.`: after `def list` above, mypy reads a plain `list` as that method.
    def chat_capable_ids(self) -> builtins.list[str]:
        """Every org uuid with 'chat' or 'claude_pro' capabilities."""
        return self._t.chat_capable_org_ids()

    def unreadable_ids(self) -> builtins.list[str]:
        """
        Every org uuid whose capabilities claude.ai didn't send as a list, so it's unknown
        whether it has chat. None of them is in `chat_capable_ids()`.

        It reads the same cached listing as `chat_capable_ids()`, so it answers the same
        until a new client or `update_token()`.
        """
        return list(self._t.account_orgs.unreadable)

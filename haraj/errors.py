"""Exceptions shared by the GraphQL, chat and upload clients."""

from __future__ import annotations


class HarajError(RuntimeError):
    """Raised on transport or schema errors."""


class HarajAuthError(HarajError):
    """Haraj rejected the account credentials."""


class HarajOutcomeUnknown(HarajError):
    """A write was sent but its result was never received.

    The write may have been applied. Callers must check the account before
    trying again, otherwise a listing or message can be duplicated.
    """

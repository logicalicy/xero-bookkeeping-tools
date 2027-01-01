"""Capabilities that sales workflows accept from registered providers."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .models import Activity, Payout, SalesMonth, StatusNote


class MonthlyProvider(Protocol):
    """Read normalised sales and refunds for a closed month."""

    account_id: str

    def read_activity(self, month: SalesMonth, timezone: str) -> tuple[list[Activity], list[str]]:
        """Return the activity and any issues that need operator review."""
        ...


class PayoutCsvProvider(Protocol):
    account_id: str
    payout_draft_requirements: str

    def read_payout(self, contents: bytes, timezone: str) -> Payout: ...

    def build_payout_status_note(self, status: str) -> StatusNote: ...


@dataclass(frozen=True)
class ProviderRegistration:
    month: Callable[[], MonthlyProvider]
    payout_csv: Callable[[], PayoutCsvProvider] | None = None

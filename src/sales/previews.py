"""Sales preview records and descriptions of actions awaiting confirmation."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .models import Draft, Payout, SalesSettings, StatusNote


@dataclass(frozen=True)
class SaveDraft:
    draft: Draft
    settings: SalesSettings
    question: str
    note: StatusNote | None = None
    unscoped_reference: str | None = None


@dataclass(frozen=True)
class FlagDraft:
    reference: str
    settings: SalesSettings
    question: str
    note: StatusNote
    unscoped_reference: str


@dataclass(frozen=True)
class CurrencyActivity:
    currency: str
    sales: Decimal
    refunds: Decimal
    customer_tax: Decimal


@dataclass(frozen=True)
class CurrencyAmount:
    currency: str
    amount: Decimal


@dataclass(frozen=True)
class MonthPreview:
    activity: tuple[CurrencyActivity, ...]
    fees: tuple[CurrencyAmount, ...]
    issues: tuple[str, ...]
    clearing: CurrencyAmount | None = None
    action: SaveDraft | None = None
    error: Exception | None = None


@dataclass(frozen=True)
class PayoutBlocked:
    stage: Literal["requirements", "calculation"]
    error: Exception


PayoutOutcome = Literal["preview-only", "no-fee"] | PayoutBlocked | SaveDraft | FlagDraft


@dataclass(frozen=True)
class PayoutPreview:
    payout: Payout
    status: str | None
    outcome: PayoutOutcome


def has_pending_payout_warning(preview: PayoutPreview) -> bool:
    outcome = preview.outcome
    return preview.status == "pending" and (
        outcome == "no-fee"
        or isinstance(outcome, SaveDraft)
        or (isinstance(outcome, PayoutBlocked) and outcome.stage == "calculation")
    )

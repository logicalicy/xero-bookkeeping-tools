"""Prepare previews and confirmed Xero actions from registered providers."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from ..currency import get_ecb_rate_and_csv
from . import inputs, xero_drafts
from .journals import (
    build_monthly_draft,
    build_payout_fee_draft,
    build_payout_reference,
)
from .models import Activity, Payout, SalesMonth, SalesSettings
from .previews import (
    CurrencyActivity,
    CurrencyAmount,
    FlagDraft,
    MonthPreview,
    PayoutBlocked,
    PayoutOutcome,
    PayoutPreview,
    SaveDraft,
)
from .provider_contracts import MonthlyProvider, PayoutCsvProvider

TIMEZONE = "Europe/London"
_PREPARATION_ERRORS = (KeyError, TypeError, OSError, ValueError)


@cache
def _fetch_ecb_rate(currency: str, base: str, day: date) -> tuple[float, str]:
    try:
        rate, effective_date, _ = get_ecb_rate_and_csv(currency, base, day.isoformat())
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"ECB returned HTTP {exc.response.status_code}. Retry the exchange-rate lookup.") from exc
    except httpx.HTTPError as exc:
        raise ValueError("The ECB exchange-rate request failed. Retry the preview.") from exc
    except (KeyError, TypeError) as exc:
        raise ValueError("Unexpected ECB response. Check the exchange rate before drafting.") from exc
    return rate, effective_date


def execute_confirmed_action(action: SaveDraft | FlagDraft) -> str:
    if isinstance(action, SaveDraft):
        return xero_drafts.save_draft(
            action.draft, action.settings, action.note, unscoped_reference=action.unscoped_reference,
        )
    return xero_drafts.flag_draft(
        action.reference, action.settings, action.note, unscoped_reference=action.unscoped_reference,
    )


def _summarise_monthly_activity(activity: list[Activity], issues: list[str]) -> MonthPreview:
    activity_by_currency: dict[str, list[Activity]] = defaultdict(list)
    fees_by_currency: dict[str, list[Decimal]] = defaultdict(list)
    for row in activity:
        activity_by_currency[row.currency].append(row)
        fees_by_currency[row.fee_currency].append(row.fee)

    totals = []
    for currency, rows_in_currency in sorted(activity_by_currency.items()):
        sales_total = sum((row.amount for row in rows_in_currency if row.kind == "sale"), Decimal(0))
        refund_total = sum((-row.amount for row in rows_in_currency if row.kind == "refund"), Decimal(0))
        tax_total = sum((row.customer_tax for row in rows_in_currency), Decimal(0))
        totals.append(CurrencyActivity(currency, sales_total, refund_total, tax_total))
    fees = tuple(
        CurrencyAmount(currency, sum(fee_amounts, Decimal(0)))
        for currency, fee_amounts in sorted(fees_by_currency.items()) if any(fee_amounts)
    )
    return MonthPreview(tuple(totals), fees, tuple(issues))


def prepare_month(
    provider: str,
    factory: Callable[[], MonthlyProvider],
    month_value: str,
    wants_draft: bool,
) -> MonthPreview:
    period = SalesMonth.parse(month_value)
    settings = inputs.load_settings(required=wants_draft)
    timezone = settings.timezone if settings else TIMEZONE
    if period.last_day >= datetime.now(ZoneInfo(timezone)).date():
        raise ValueError("Choose a closed calendar month.")

    source = factory()
    activity, issues = source.read_activity(period, timezone)
    preview = _summarise_monthly_activity(activity, issues)
    if issues and wants_draft:
        return replace(preview, error=ValueError(
            "Resolve the flagged activity in your accounting review before drafting this month."
        ))
    if not activity or issues or settings is None:
        return preview

    try:
        monthly = build_monthly_draft(provider, source.account_id, period, activity, settings, _fetch_ecb_rate)
    except _PREPARATION_ERRORS as error:
        return replace(preview, error=error)
    clearing = CurrencyAmount(settings.base_currency, monthly.clearing_change or Decimal(0))
    action = SaveDraft(
        monthly.draft, settings, "Create or resume this draft in the configured Xero organisation?",
    ) if wants_draft else None
    return replace(preview, clearing=clearing, action=action)


def prepare_payout(
    provider: str,
    factory: Callable[[], PayoutCsvProvider],
    filename: Path,
    status: str | None,
    wants_draft: bool,
) -> PayoutPreview:
    source = factory()
    data = inputs.read_payout_csv(provider, filename)
    try:
        settings = inputs.load_settings(required=wants_draft)
    except (OSError, ValueError):
        if wants_draft:
            raise
        # A CSV-only preview still works when draft settings need correcting.
        settings = None
    payout = source.read_payout(data, settings.timezone if settings else TIMEZONE)
    outcome = _prepare_payout_outcome(provider, source, payout, status, settings) if wants_draft else "preview-only"
    return PayoutPreview(payout, status, outcome)


def _prepare_payout_outcome(
    provider: str,
    source: PayoutCsvProvider,
    payout: Payout,
    status: str | None,
    settings: SalesSettings | None,
) -> PayoutOutcome:
    if settings is None:
        return "preview-only"
    if not source.account_id or status is None:
        return PayoutBlocked("requirements", ValueError(source.payout_draft_requirements))

    confirm_source = f"Confirm this CSV belongs to {provider} account {source.account_id}"
    unscoped_reference = build_payout_reference(provider, "", payout.source_id)
    if status in {"failed", "cancelled"}:
        return FlagDraft(
            build_payout_reference(provider, source.account_id, payout.source_id), settings,
            f"{confirm_source} and flag its existing Xero draft as {status}?",
            source.build_payout_status_note(status),
            unscoped_reference=unscoped_reference,
        )
    if not payout.fee:
        return "no-fee"
    try:
        draft = build_payout_fee_draft(provider, source.account_id, payout, settings, _fetch_ecb_rate)
    except _PREPARATION_ERRORS as error:
        return PayoutBlocked("calculation", error)
    return SaveDraft(
        draft, settings,
        f"{confirm_source} and save a {status} payout draft in the configured Xero organisation?",
        source.build_payout_status_note(status),
        unscoped_reference=unscoped_reference,
    )

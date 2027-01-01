"""Calculate balanced journals and their source evidence."""

import csv
import io
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256

from .models import Activity, Draft, Evidence, Line, Payout, SalesMonth, SalesSettings

RateLookup = Callable[[str, str, date], tuple[Decimal | float | str, str]]

_JOURNAL_ERROR_MESSAGES = {
    "monthly_record": "Sales activity includes a duplicate or out-of-period record.",
    "missing_payout_fee": "There is no payout fee to draft.",
    "invalid_rate": "The exchange rate for {currency} to {base} on {day} must be finite and positive.",
}


def _resolve_exchange_rate(currency: str, base: str, day: date, lookup: RateLookup) -> tuple[Decimal, str]:
    if currency == base:
        return Decimal(1), day.isoformat()
    message = _JOURNAL_ERROR_MESSAGES["invalid_rate"].format(currency=currency, base=base, day=day)
    try:
        rate, rate_day = lookup(currency, base, day)
        decimal_rate = Decimal(str(rate))
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise ValueError(message) from exc
    if not decimal_rate.is_finite() or decimal_rate <= 0:
        raise ValueError(message)
    return decimal_rate, rate_day


def _round_to_cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _build_draft_reference(provider: str, account_id: str, record_id: str, kind: str) -> str:
    fingerprint = sha256(json.dumps([provider, account_id, kind, record_id]).encode()).hexdigest()[:32]
    return f"{provider.title()} {kind} [{fingerprint}]"


def _build_csv_evidence(label: str, contents: bytes) -> Evidence:
    return Evidence(label, f"{label}-{sha256(contents).hexdigest()}.csv", contents)


def build_payout_reference(provider: str, account_id: str, payout_id: str) -> str:
    return _build_draft_reference(provider, account_id, payout_id, "payout fee")


@dataclass(frozen=True)
class MonthlySalesDraft:
    draft: Draft
    clearing_change: Decimal


def _validate_monthly_records(activity: list[Activity], month: SalesMonth) -> None:
    seen: set[tuple[str, str]] = set()
    for row in activity:
        key = (row.kind, row.source_id)
        if row.day not in month or key in seen:
            raise ValueError(_JOURNAL_ERROR_MESSAGES["monthly_record"])
        seen.add(key)


def build_monthly_draft(
    provider: str, account_id: str, month: SalesMonth, activity: list[Activity],
    settings: SalesSettings, rate_lookup: RateLookup,
) -> MonthlySalesDraft:
    _validate_monthly_records(activity, month)
    revenue, fees = Decimal(0), Decimal(0)
    details = io.StringIO(newline="")
    writer = csv.writer(details)
    writer.writerow([
        "Source ID", "Order ID", "Type", "Date", "Amount excluding tax", "Customer tax",
        "Currency", "Source fee", "Fee currency", "Base currency", "Sales FX rate", "Sales FX date",
        "Fee FX rate", "Fee FX date", "Sales in base currency", "Fee in base currency",
    ])
    for row in sorted(activity, key=lambda entry: (entry.day, entry.kind, entry.source_id)):
        rate, rate_day = _resolve_exchange_rate(row.currency, settings.base_currency, row.day, rate_lookup)
        fee_rate, fee_day = Decimal(1), row.day.isoformat()
        if row.fee:
            fee_rate, fee_day = _resolve_exchange_rate(row.fee_currency, settings.base_currency, row.day, rate_lookup)
        value, fee = _round_to_cents(row.amount * rate), _round_to_cents(row.fee * fee_rate)
        writer.writerow([
            row.source_id, row.order_id, row.kind, row.day, row.amount, row.customer_tax,
            row.currency, row.fee, row.fee_currency, settings.base_currency, rate, rate_day,
            fee_rate, fee_day, value, fee,
        ])
        revenue += value
        fees += fee
    sales = revenue if settings.fee_treatment == "expense" else revenue - fees
    label = month.first_day.strftime("%Y-%m")
    lines = [Line(settings.sales_account, -sales, settings.sales_tax_type, f"Sales and refunds for {label}")]
    if settings.fee_treatment == "expense":
        lines.append(Line(settings.fees_account, fees, settings.sales_fee_tax_type, f"Sales fees for {label}"))
    clearing_change = revenue - fees
    lines.append(Line(settings.clearing_account, clearing_change, "NONE", f"Amount due for {label}"))
    draft = Draft(
        _build_draft_reference(provider, account_id, label, f"sales {label}"),
        month.last_day, tuple(line for line in lines if line.amount),
        (_build_csv_evidence("sales", details.getvalue().encode()),),
    )
    return MonthlySalesDraft(draft, clearing_change)


def build_payout_fee_draft(
    provider: str, account_id: str, payout: Payout, settings: SalesSettings, rate_lookup: RateLookup,
) -> Draft:
    if payout.fee <= 0 or payout.fee_date is None:
        raise ValueError(_JOURNAL_ERROR_MESSAGES["missing_payout_fee"])
    rate, rate_day = _resolve_exchange_rate(payout.currency, settings.base_currency, payout.fee_date, rate_lookup)
    fee = _round_to_cents(payout.fee * rate)
    summary = io.StringIO(newline="")
    writer = csv.writer(summary)
    writer.writerow(["Payout ID", "Fee date", "Fee", "Currency", "FX rate", "FX date", "Base fee", "Base currency"])
    writer.writerow([payout.source_id, payout.fee_date, payout.fee, payout.currency,
                     rate, rate_day, fee, settings.base_currency])
    return Draft(
        build_payout_reference(provider, account_id, payout.source_id),
        payout.fee_date,
        (
            Line(settings.fees_account, fee, settings.payout_fee_tax_type, "Payout fee. Check status in History."),
            Line(settings.clearing_account, -fee, "NONE", "Fee deducted from the clearing balance"),
        ),
        (_build_csv_evidence("payout", payout.evidence), _build_csv_evidence("payout-fx", summary.getvalue().encode())),
    )

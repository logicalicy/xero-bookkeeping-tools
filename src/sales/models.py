"""Provider-neutral records for sales and draft journals."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class SalesMonth:
    first_day: date
    last_day: date

    @classmethod
    def parse(cls, value: str) -> SalesMonth:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            raise ValueError("Use YYYY-MM for the sales month.")
        first_day = date.fromisoformat(value + "-01")
        return cls(first_day, first_day.replace(day=calendar.monthrange(first_day.year, first_day.month)[1]))

    def __contains__(self, day: date) -> bool:
        return self.first_day <= day <= self.last_day


@dataclass(frozen=True)
class Activity:
    source_id: str
    order_id: str
    kind: str
    day: date
    amount: Decimal
    currency: str
    customer_tax: Decimal
    fee: Decimal
    fee_currency: str


@dataclass(frozen=True)
class Payout:
    source_id: str
    fee_date: date | None
    currency: str
    gross: Decimal
    fee: Decimal
    net: Decimal
    account_currency: str
    account_total: Decimal | None
    evidence: bytes


@dataclass(frozen=True)
class SalesSettings:
    xero_organisation_id: str
    base_currency: str
    timezone: str
    sales_account: str
    clearing_account: str
    fees_account: str
    sales_tax_type: str
    sales_fee_tax_type: str
    payout_fee_tax_type: str
    fee_treatment: str
    fx_method: str
    show_on_cash_basis: bool


@dataclass(frozen=True)
class Line:
    code: str
    amount: Decimal
    tax: str
    description: str


@dataclass(frozen=True)
class Evidence:
    label: str
    filename: str
    contents: bytes


@dataclass(frozen=True)
class Draft:
    reference: str
    date: date
    lines: tuple[Line, ...]
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class StatusNote:
    status: str
    text: str

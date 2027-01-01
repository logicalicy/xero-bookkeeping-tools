"""Read Polar activity and payout CSV evidence."""

from __future__ import annotations

import os
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from ..models import Activity, Payout, SalesMonth, StatusNote
from .polar_payout_csv import parse_payout_csv

_API_ERROR_MESSAGES = {
    "timezone_missing": "Expected a timezone on the provider date.",
    "activity_spans_months": "the dates span months. Verify the effective date against the income export",
    "unsupported_currency": "unsupported currency",
    "invalid_minor_amount": "invalid amount in minor units",
    "record_identity": "Unexpected account or duplicate ID in Polar {resource}.",
    "activity_response": "Unexpected Polar {resource} page. Check the provider response before drafting.",
    "credentials_missing": "Set POLAR_ORGANIZATION_ID and a read-only POLAR_ACCESS_TOKEN.",
    "wrong_organisation": "The Polar token is connected to a different organisation.",
    "order_payment_count": "expected exactly one successful payment per order",
    "refund_dispute": "a dispute needs separate review",
    "order_payment_mismatch": "order and payment disagree",
    "subscription_revenue": "subscription revenue needs a separate recognition schedule",
    "order_not_covered": "the payment does not cover the full order in the same currency",
}


def _parse_local_date(value: str, timezone: str) -> date:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(_API_ERROR_MESSAGES["timezone_missing"])
    return parsed.astimezone(ZoneInfo(timezone)).date()


def _read_activity_window(record: dict, timezone: str) -> tuple[date, date]:
    created = _parse_local_date(record["created_at"], timezone)
    latest = _parse_local_date(record.get("modified_at") or record["created_at"], timezone)
    return created, latest


def _overlaps_month(month: SalesMonth, created: date, latest: date) -> bool:
    return created <= month.last_day and latest >= month.first_day


def _read_activity_page(data: object, resource: str) -> tuple[list[dict], int]:
    message = _API_ERROR_MESSAGES["activity_response"].format(resource=resource)
    if not isinstance(data, dict):
        raise ValueError(message)
    rows = data.get("items")
    pagination = data.get("pagination")
    if not isinstance(rows, list) or not isinstance(pagination, dict):
        raise ValueError(message)
    last_page = pagination.get("max_page")
    if type(last_page) is not int or last_page < 0:
        raise ValueError(message)
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError(message)
    return rows, last_page


def _resolve_activity_date(record: dict, month: SalesMonth, timezone: str) -> date | None:
    created, latest = _read_activity_window(record, timezone)
    if not _overlaps_month(month, created, latest):
        return None
    if created not in month or latest not in month:
        raise ValueError(_API_ERROR_MESSAGES["activity_spans_months"])
    return created


def _normalise_currency(value: object) -> str:
    # These are the presentment and fee currencies supported by this adapter.
    if not isinstance(value, str) or not value.isascii() or value.upper() not in {"USD", "GBP", "EUR"}:
        raise ValueError(_API_ERROR_MESSAGES["unsupported_currency"])
    return value.upper()


def _convert_minor_to_major_units(amount_minor_units: int) -> Decimal:
    if type(amount_minor_units) is not int or amount_minor_units < 0:
        raise ValueError(_API_ERROR_MESSAGES["invalid_minor_amount"])
    return Decimal(amount_minor_units) / 100


def _validate_purchase_order(payment: dict, order: dict, currency: str) -> None:
    if order["id"] != payment["order_id"] or currency != _normalise_currency(payment["currency"]):
        raise ValueError(_API_ERROR_MESSAGES["order_payment_mismatch"])
    if order["billing_reason"] != "purchase" or order.get("subscription_id"):
        raise ValueError(_API_ERROR_MESSAGES["subscription_revenue"])


def _normalise_sale(payment: dict, order: dict, day: date) -> Activity:
    currency = _normalise_currency(order["currency"])
    _validate_purchase_order(payment, order, currency)
    amount = _convert_minor_to_major_units(order["net_amount"])
    tax = _convert_minor_to_major_units(order["tax_amount"])
    paid = _convert_minor_to_major_units(payment["amount"])
    if amount + tax != paid or order["total_amount"] != payment["amount"] or order["applied_balance_amount"]:
        raise ValueError(_API_ERROR_MESSAGES["order_not_covered"])
    source_fee_currency = order["platform_fee_currency"]
    fee_currency = currency if source_fee_currency in (None, "") else _normalise_currency(source_fee_currency)
    fee = _convert_minor_to_major_units(order["platform_fee_amount"])
    return Activity(payment["id"], order["id"], "sale", day, amount, currency, tax, fee, fee_currency)


def _normalise_refund(record: dict, day: date) -> Activity:
    if record.get("dispute"):
        raise ValueError(_API_ERROR_MESSAGES["refund_dispute"])
    currency = _normalise_currency(record["currency"])
    amount = _convert_minor_to_major_units(record["amount"])
    tax = _convert_minor_to_major_units(record["tax_amount"])
    return Activity(record["id"], record["order_id"], "refund", day, -amount, currency, -tax, Decimal(0), currency)


class Polar:
    API = "https://api.polar.sh/v1"
    VERSION = "2026-10"

    payout_draft_requirements = "Set POLAR_ORGANIZATION_ID and confirm the payout status with --status."

    @classmethod
    def create_monthly_reader(cls) -> Polar:
        """Build a reader using the account and token from the environment."""
        return cls(
            os.environ.get("POLAR_ORGANIZATION_ID", "").strip(),
            os.environ.get("POLAR_ACCESS_TOKEN", "").strip(),
        )

    @classmethod
    def create_payout_csv_reader(cls) -> Polar:
        """Build a CSV reader using just the account from the environment."""
        return cls(os.environ.get("POLAR_ORGANIZATION_ID", "").strip())

    @staticmethod
    def build_payout_status_note(status: str) -> StatusNote:
        messages = {
            "pending": "Pending payout. Wait for Polar to mark the payout Succeeded before you post this journal.",
            "succeeded": "Polar payout succeeded (confirmed by the operator).",
            "failed": "Polar payout failed. Review this fee draft and any fees returned before posting.",
            "cancelled": "Polar payout was cancelled. Review this fee draft and any fees returned before posting.",
        }
        return StatusNote(status, messages[status])

    def __init__(self, account_id: str, token: str = ""):
        self.account_id = account_id
        self.token = token

    def _iter_account_records(self, client: httpx.Client, resource: str):
        page = 1
        seen = set()
        while True:
            response = client.get(f"{self.API}/{resource}/", params={
                "organization_id": self.account_id, "page": page, "limit": 100,
            })
            response.raise_for_status()
            rows, last_page = _read_activity_page(response.json(), resource)
            for row in rows:
                # Polar scopes disputes by the query but omits the organisation from their records.
                organisation = row.get("organization_id")
                valid_organisation = organisation == self.account_id or (resource == "disputes" and organisation is None)
                if not valid_organisation or row["id"] in seen:
                    raise ValueError(_API_ERROR_MESSAGES["record_identity"].format(resource=resource))
                seen.add(row["id"])
                yield row
            if page >= last_page:
                break
            page += 1

    def read_activity(self, month: SalesMonth, timezone: str) -> tuple[list[Activity], list[str]]:
        if not self.account_id or not self.token:
            raise ValueError(_API_ERROR_MESSAGES["credentials_missing"])
        activity = []
        issues = []
        with httpx.Client(headers={
            "Authorization": f"Bearer {self.token}", "Polar-Version": self.VERSION,
        }) as client:
            identity = client.get(f"{self.API}/organizations/{self.account_id}")
            identity.raise_for_status()
            if identity.json().get("id") != self.account_id:
                raise ValueError(_API_ERROR_MESSAGES["wrong_organisation"])
            orders = set()
            for record in self._iter_account_records(client, "payments"):
                if record["status"] != "succeeded":
                    continue
                try:
                    day = _resolve_activity_date(record, month, timezone)
                    if day is None:
                        continue
                    order_id = record["order_id"]
                    if not order_id or order_id in orders:
                        raise ValueError(_API_ERROR_MESSAGES["order_payment_count"])
                    orders.add(order_id)
                    response = client.get(f"{self.API}/orders/{order_id}")
                    response.raise_for_status()
                    order = response.json()
                    activity.append(_normalise_sale(record, order, day))
                except (KeyError, TypeError, ValueError) as exc:
                    issues.append(f"Payment {record['id']}: {exc}.")
            for record in self._iter_account_records(client, "refunds"):
                if record["status"] != "succeeded":
                    continue
                try:
                    day = _resolve_activity_date(record, month, timezone)
                    if day is None:
                        continue
                    activity.append(_normalise_refund(record, day))
                except (KeyError, TypeError, ValueError) as exc:
                    issues.append(f"Refund {record['id']}: {exc}.")
            for record in self._iter_account_records(client, "disputes"):
                if _overlaps_month(month, *_read_activity_window(record, timezone)):
                    issues.append(f"Dispute {record['id']}: check the balance impact in Polar.")
        return activity, issues

    def read_payout(self, contents: bytes, timezone: str = "Europe/London") -> Payout:
        return parse_payout_csv(contents, lambda value: _parse_local_date(value, timezone))

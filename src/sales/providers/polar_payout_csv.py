"""Parse the Polar payout export, whose currency amounts are already in major units."""

import csv
import io
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation

from ..models import Payout

_REQUIRED_FIELDS = {
    "Date", "Payout ID", "Transaction ID", "Description", "Currency", "Amount",
    "Payout Total", "Account Currency", "Account Payout Total",
}
_PAYOUT_FEES = {
    "Payment processor fee (account)",
    "Payment processor fee (cross_border_transfer)",
    "Payment processor fee (payout)",
}
_CSV_ERROR_MESSAGES = {
    "headers": "Unexpected Polar payout CSV headers.",
    "malformed_rows": "The Polar payout CSV is empty or malformed.",
    "row_ids": "Expected exactly one payout and a transaction ID on every row.",
    "settlement_currency": "Expected a single settlement currency in the Polar payout CSV.",
    "net_total": "Payout rows do not add up to the reported net payout.",
    "bank_total_mismatch": "Payout rows disagree on the bank amount.",
    "invalid_bank_total": "Invalid account currency or bank amount in the payout CSV.",
    "amount": "Invalid currency amount in the payout CSV.",
    "fee_sign": "Expected payout fee rows to be deductions. Check for a reversal.",
    "fee_dates": "Payout fees span several dates. Review the payout manually.",
}


def _parse_amount_in_major_units(value: str) -> Decimal:
    try:
        amount = Decimal(value)
        if amount.is_finite() and amount == amount.quantize(Decimal("0.01")):
            return amount
    except InvalidOperation:
        pass
    raise ValueError(_CSV_ERROR_MESSAGES["amount"])


def _read_rows(contents: bytes) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(contents.decode("utf-8-sig"), newline=""))
    headers = reader.fieldnames or ()
    fields = set(headers)
    if not _REQUIRED_FIELDS.issubset(fields) or len(fields) != len(headers):
        raise ValueError(_CSV_ERROR_MESSAGES["headers"])
    rows = list(reader)
    if not rows or any(None in row or None in row.values() for row in rows):
        raise ValueError(_CSV_ERROR_MESSAGES["malformed_rows"])
    return rows


def _validate_payout_id(rows: list[dict[str, str]]) -> str:
    payout_ids = {row["Payout ID"] for row in rows}
    if len(payout_ids) != 1 or "" in payout_ids or any(not row["Transaction ID"] for row in rows):
        raise ValueError(_CSV_ERROR_MESSAGES["row_ids"])
    return next(iter(payout_ids))


def _reconcile_settlement(rows: list[dict[str, str]]) -> tuple[str, Decimal]:
    currencies = {row["Currency"].upper() for row in rows}
    if len(currencies) != 1 or not all(re.fullmatch(r"[A-Z]{3}", currency) for currency in currencies):
        raise ValueError(_CSV_ERROR_MESSAGES["settlement_currency"])
    totals = {_parse_amount_in_major_units(row["Payout Total"]) for row in rows}
    net_amount = next(iter(totals))
    if (
        len(totals) != 1 or net_amount <= 0
        or sum(_parse_amount_in_major_units(row["Amount"]) for row in rows) != net_amount
    ):
        raise ValueError(_CSV_ERROR_MESSAGES["net_total"])
    return next(iter(currencies)), net_amount


def _reconcile_bank_total(rows: list[dict[str, str]]) -> tuple[str, Decimal | None]:
    bank = set()
    for row in rows:
        total = row["Account Payout Total"]
        amount = _parse_amount_in_major_units(total) if total else None
        bank.add((row["Account Currency"].upper(), amount))
    if len(bank) != 1:
        raise ValueError(_CSV_ERROR_MESSAGES["bank_total_mismatch"])
    bank_currency, bank_amount = next(iter(bank))
    if bool(bank_currency) != (bank_amount is not None) or (
        bank_amount is not None and (not re.fullmatch(r"[A-Z]{3}", bank_currency) or bank_amount <= 0)
    ):
        raise ValueError(_CSV_ERROR_MESSAGES["invalid_bank_total"])
    return bank_currency, bank_amount


def _calculate_fees(rows: list[dict[str, str]], parse_local_date: Callable[[str], date]) -> tuple[date | None, Decimal]:
    fees = [row for row in rows if row["Description"] in _PAYOUT_FEES]
    amounts = [_parse_amount_in_major_units(row["Amount"]) for row in fees]
    if any(amount >= 0 for amount in amounts):
        raise ValueError(_CSV_ERROR_MESSAGES["fee_sign"])
    fee_days = {parse_local_date(row["Date"]) for row in fees}
    if len(fee_days) > 1:
        raise ValueError(_CSV_ERROR_MESSAGES["fee_dates"])
    return next(iter(fee_days), None), -sum(amounts, Decimal(0))


def parse_payout_csv(contents: bytes, parse_local_date: Callable[[str], date]) -> Payout:
    rows = _read_rows(contents)
    payout_id = _validate_payout_id(rows)
    settlement_currency, net_amount = _reconcile_settlement(rows)
    bank_currency, bank_amount = _reconcile_bank_total(rows)
    fee_day, fee_amount = _calculate_fees(rows, parse_local_date)
    return Payout(
        payout_id, fee_day, settlement_currency, net_amount + fee_amount, fee_amount, net_amount,
        bank_currency, bank_amount, contents,
    )

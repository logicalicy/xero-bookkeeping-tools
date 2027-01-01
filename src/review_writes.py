"""Xero invoice, attachment and history operations with read-back verification."""

import hashlib
import json
import math
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from uuid import uuid4

import httpx

from . import xero_client
from .constants import AUTHORISED
from .currency import _parse_xero_date
from .interactive_resolve import money

EDITABLE_FIELDS = ("Contact", "Reference", "DueDate", "LineAmountTypes")
INVOICE_FIELDS = (
    "InvoiceID", "InvoiceNumber", "Type", "Status", "CurrencyCode", "CurrencyRate", "Date",
    "UpdatedDateUTC", "Total", "AmountDue", "HasAttachments", *EDITABLE_FIELDS,
)
LINE_FIELDS = (
    "LineItemID", "Description", "Quantity", "UnitAmount", "ItemCode", "AccountCode",
    "TaxType", "DiscountRate", "DiscountAmount", "Tracking", "ProjectID",
)
MAX_RETRY_AGE_SECONDS = 300  # Leave a margin before Xero's six-minute idempotency expiry.


def load_bill(invoice_id: str) -> dict:
    response = xero_client.get(f"Invoices/{invoice_id}", params={"unitdp": 4})
    bills = response.get("Invoices") if isinstance(response, dict) else None
    if not isinstance(bills, list) or any(not isinstance(bill, dict) for bill in bills):
        raise ValueError("Xero did not return a valid bill response. Retry the review.")
    if not bills:
        return {}
    for bill in bills:
        if bill.get("InvoiceID") == invoice_id:
            return bill
    raise ValueError("Xero returned a different bill. Check the selected organisation and retry.")


def bill_view(bill: dict) -> dict:
    view = {key: bill[key] for key in INVOICE_FIELDS if key in bill}
    view["Contact"] = {
        key: bill.get("Contact", {}).get(key, "") for key in ("ContactID", "Name")
    }
    view["LineItems"] = [
        {key: line[key] for key in LINE_FIELDS if key in line}
        for line in bill.get("LineItems", [])
    ]
    return view


def fingerprint(bill: dict) -> str:
    return hashlib.sha256(json.dumps(bill_view(bill), sort_keys=True).encode()).hexdigest()


def _create_operation(kind: str, body: dict) -> dict:
    return {"kind": kind, "key": uuid4().hex, "body": body, "attempts": 0, "started_at": ""}


def payment_account(config: dict, base_currency: str) -> dict:
    code = str(config.get("director_loan", {}).get("account_code") or "").strip()
    if not code:
        raise ValueError("Configure director_loan.account_code before recording a personal payment.")
    organisations = xero_client.get("Organisation").get("Organisations", [])
    if len(organisations) != 1 or organisations[0].get("BaseCurrency") != base_currency:
        raise ValueError("Verify the connected organisation's base currency before recording payment.")
    accounts = xero_client.get("Accounts").get("Accounts", [])
    matches = [account for account in accounts if account.get("Code") == code]
    if len(matches) != 1:
        raise ValueError("The configured director's loan account was not uniquely identified.")
    account = matches[0]
    if account.get("Status") != "ACTIVE" or not (
        account.get("Type") == "BANK" or account.get("EnablePaymentsToAccount") is True
    ):
        raise ValueError("The configured director's loan account must be active and enabled for payments.")
    account_currency = account.get("CurrencyCode") or (base_currency if account.get("Type") != "BANK" else "")
    if account_currency != base_currency or not account.get("AccountID"):
        raise ValueError("A verified base-currency director's loan account is required.")
    return {"AccountID": account["AccountID"], "Code": code, "CurrencyCode": account_currency}


def payment_fingerprint(bill: dict) -> str:
    fields = {key: bill.get(key) for key in (
        "InvoiceID", "Status", "Type", "CurrencyCode", "Total", "AmountDue",
        "AmountPaid", "AmountCredited", "Payments", "CreditNotes", "Overpayments", "Prepayments",
    )}
    return hashlib.sha256(json.dumps([fingerprint(bill), fields], sort_keys=True).encode()).hexdigest()


def _payment_number(value) -> float:
    amount = money(value)
    if not amount or amount.normalize().as_tuple().exponent < -2:
        raise ValueError("Enter a positive payment amount with up to two decimal places.")
    result = float(amount)
    if not math.isfinite(result) or Decimal(str(result)) != amount:
        raise ValueError("Xero cannot represent this payment amount exactly.")
    return result


def make_payment_operation(bill: dict, account: dict, settlement: dict) -> dict:
    if bill.get("Type") != "ACCPAY" or bill.get("Status") != AUTHORISED:
        raise ValueError("Only authorised purchase bills can receive payments.")
    if "AmountDue" not in bill or not money(bill["AmountDue"]):
        raise ValueError("No outstanding amount was verified.")
    due = money(bill["AmountDue"])
    if settlement.get("source") != "statement" or (
        settlement.get("invoice_currency") != bill.get("CurrencyCode")
        or settlement.get("base_currency") != account["CurrencyCode"]
    ):
        raise ValueError("Match an actual personal statement charge and currency before recording payment.")
    amount = money(settlement["foreign_amount"])
    posted = money(settlement["posted_amount"])
    if not amount or amount > due:
        raise ValueError("The matched payment exceeds the outstanding balance or is zero.")
    if bill.get("CurrencyCode") == account["CurrencyCode"] and amount != posted:
        raise ValueError("The purchase and posted amounts must agree for a same-currency payment.")
    prior_payments = bill.get("Payments") or []
    if not isinstance(prior_payments, list) or any(
        not isinstance(payment, dict) or not payment.get("PaymentID") for payment in prior_payments
    ):
        raise ValueError("Xero did not return valid existing payment identifiers.")
    if (prior_payments or money(bill.get("AmountPaid") or 0)) and not settlement.get("remaining_confirmed"):
        raise ValueError("Review existing payments and explicitly match a separate outstanding charge before continuing.")
    if bill.get("CreditNotes") or bill.get("Overpayments") or bill.get("Prepayments") or money(bill.get("AmountCredited") or 0):
        raise ValueError("Reconcile credit allocations in Xero before recording a personal payment.")
    operation = _create_operation("payment", {
        "Invoice": {"InvoiceID": bill["InvoiceID"]},
        "Account": {"AccountID": account["AccountID"]},
        "Date": date.fromisoformat(settlement["posted_date"]).isoformat(),
        "Amount": _payment_number(amount),
    })
    if bill["CurrencyCode"] != account["CurrencyCode"]:
        operation["body"]["BankAmount"] = _payment_number(posted)
    operation["body"]["Reference"] = f"audit-{operation['key']}"
    operation["before"] = payment_fingerprint(bill)
    operation["account"] = account
    operation["invoice_currency"] = bill["CurrencyCode"]
    operation["remaining"] = str(due - amount)
    operation["before_paid"] = str(money(bill.get("AmountPaid") or 0))
    operation["prior_payments"] = [payment["PaymentID"] for payment in prior_payments]
    return operation


def inspect_payment(invoice_id: str, operation: dict) -> str:
    live = load_bill(invoice_id)
    if not live:
        return "conflict"
    body = operation["body"]
    invoice_currency = live.get("CurrencyCode")
    account_currency = operation["account"]["CurrencyCode"]
    if (
        not invoice_currency or not account_currency
        or invoice_currency != operation.get("invoice_currency", invoice_currency)
        or (invoice_currency != account_currency) != ("BankAmount" in body)
    ):
        return "conflict"
    payments = live.get("Payments", [])
    if not isinstance(payments, list) or any(
        not isinstance(item, dict) or not item.get("PaymentID") for item in payments
    ):
        raise ValueError("Xero did not return valid payment identifiers.")

    def matches_amounts(payment: dict, *, possible_duplicate: bool = False) -> bool:
        try:
            if money(payment.get("Amount")) != money(body["Amount"]):
                return False
            bank_amount = payment.get("BankAmount")
            if bank_amount is None:
                # Xero can omit the redundant account amount for same-currency payments.
                return invoice_currency == account_currency or possible_duplicate
            return money(bank_amount) == money(body.get("BankAmount", body["Amount"]))
        except ValueError:
            return possible_duplicate

    matches = []
    equivalent = []
    for payment in payments:
        response = xero_client.get(f"Payments/{payment['PaymentID']}").get("Payments", [])
        if len(response) != 1 or not isinstance(response[0], dict) or response[0].get("PaymentID") != payment["PaymentID"]:
            raise ValueError("Xero did not return the expected payment.")
        if response[0].get("Reference") == body["Reference"]:
            matches.append(response[0])
        elif (
            response[0].get("Status") == AUTHORISED
            and (response[0].get("Account") or {}).get("AccountID") == operation["account"]["AccountID"]
            and _as_date(response[0].get("Date", "")) == body["Date"]
            and matches_amounts(response[0], possible_duplicate=True)
        ):
            equivalent.append(response[0])
    if matches:
        if len(matches) != 1:
            return "conflict"
        payment = matches[0]
        account = payment.get("Account") or {}
        try:
            balances_match = (
                money(live.get("AmountDue")) == money(operation["remaining"])
                and money(live.get("AmountPaid")) == money(operation["before_paid"]) + money(body["Amount"])
            )
        except ValueError:
            return "conflict"
        return "confirmed" if (
            payment.get("Status") == AUTHORISED
            and (payment.get("Invoice") or {}).get("InvoiceID") == invoice_id
            and account.get("AccountID") == operation["account"]["AccountID"]
            and _as_date(payment.get("Date", "")) == body["Date"]
            and matches_amounts(payment)
            and balances_match
            and {item["PaymentID"] for item in payments} == {*operation["prior_payments"], payment["PaymentID"]}
        ) else "conflict"
    if equivalent or payment_fingerprint(live) != operation["before"]:
        return "conflict"
    current_account = payment_account(
        {"director_loan": {"account_code": operation["account"]["Code"]}},
        operation["account"]["CurrencyCode"],
    )
    return "absent" if current_account == operation["account"] else "conflict"


def make_operations(bill: dict, patch: dict, status: str | None, evidence: dict | None) -> list[dict]:
    view = bill_view(bill)
    operations = []
    if patch or status:
        body = {
            "InvoiceID": view["InvoiceID"],
            "Type": view.get("Type", "ACCPAY"),
            "Contact": {"ContactID": (patch.get("Contact") or view["Contact"])["ContactID"]},
            "LineItems": view["LineItems"],
        }
        for key in ("CurrencyCode", "CurrencyRate", "LineAmountTypes"):
            if key in view:
                body[key] = view[key]
        if status:
            body["Status"] = status
        for field in EDITABLE_FIELDS:
            if field in patch and field != "Contact":
                body[field] = patch[field]
        for index, delta in enumerate(patch.get("LineItems", [])):
            body["LineItems"][index].update(delta)
        for line in body["LineItems"]:
            for field in ("UnitAmount", "Quantity"):
                if field in line:
                    original = money(line[field])
                    amount = float(original)
                    if not math.isfinite(amount) or Decimal(str(amount)) != original:
                        raise ValueError("Xero's numeric format cannot represent a line amount exactly.")
                    if field == "UnitAmount" and original.normalize().as_tuple().exponent < -4:
                        raise ValueError("Xero supports up to four decimal places for unit amounts.")
                    line[field] = amount
        operations.append(_create_operation("invoice", body))
    if evidence:
        marker = uuid4().hex
        name = f"ecb-fx-{evidence['rate_date']}-{marker}.csv"
        operations.extend([
            _create_operation("csv", {"name": name, "content": evidence["csv"]}),
            _create_operation("history", {
                "Details": (
                    f"ECB reference estimate only: {evidence['currency']} {evidence['foreign_amount']} "
                    f"= {evidence['base_currency']} {evidence['estimated_amount']}; "
                    f"rate {evidence['rate']} on {evidence['rate_date']} [{marker}]"
                )
            }),
        ])
    return operations


def _as_date(value: str) -> str:
    return _parse_xero_date(value) or value[:10]


def _same_value(key: str, actual, expected) -> bool:
    if key in {"CurrencyRate", "Quantity", "UnitAmount", "DiscountRate", "DiscountAmount"}:
        try:
            return Decimal(str(actual)) == Decimal(str(expected))
        except InvalidOperation:
            return False
    if key == "DueDate":
        return _as_date(actual or "") == _as_date(expected)
    if key == "Contact":
        return (actual or {}).get("ContactID") == expected["ContactID"]
    if key == "Tracking":
        def tracking_identity(items):
            return sorted((item.get("Name", ""), item.get("Option", "")) for item in items or [])
        return tracking_identity(actual) == tracking_identity(expected)
    if key == "Reference":
        return (actual or "") == expected
    return actual == expected


def _matches_invoice(live: dict, body: dict) -> bool:
    expected_lines = body["LineItems"]
    actual_lines = live.get("LineItems", [])
    if len(actual_lines) != len(expected_lines):
        return False
    line_match = all(
        _same_value(key, actual.get(key), value)
        for actual, expected in zip(actual_lines, expected_lines, strict=True)
        for key, value in expected.items()
    )
    return line_match and all(
        _same_value(key, live.get(key), value)
        for key, value in body.items() if key != "LineItems"
    )


def inspect_write(invoice_id: str, operation: dict, original_fingerprint: str) -> str:
    """Return confirmed, absent or conflict based on the destination's state."""
    endpoint = f"Invoices/{invoice_id}"
    body = operation["body"]
    if operation["kind"] == "payment":
        return inspect_payment(invoice_id, operation)
    if operation["kind"] == "invoice":
        live = load_bill(invoice_id)
        if live and _matches_invoice(live, body):
            return "confirmed"
        return "absent" if live and fingerprint(live) == original_fingerprint else "conflict"
    if operation["kind"] == "csv":
        attachments = xero_client.get(f"{endpoint}/Attachments").get("Attachments", [])
        if not any(file.get("FileName") == body["name"] for file in attachments):
            return "absent"
        try:
            current, _ = xero_client.get_bytes(f"{endpoint}/Attachments/{body['name']}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return "conflict"
            raise
        return "confirmed" if current == body["content"] else "conflict"
    records = xero_client.get(f"{endpoint}/History").get("HistoryRecords", [])
    return "confirmed" if any(record.get("Details") == body["Details"] for record in records) else "absent"


def send_write(invoice_id: str, operation: dict) -> None:
    endpoint = f"Invoices/{invoice_id}"
    body = operation["body"]
    key = operation["key"]
    if operation["kind"] == "payment":
        response = xero_client.put("Payments", body, idempotency_key=key)
    elif operation["kind"] == "invoice":
        response = xero_client.post(endpoint, body, idempotency_key=key, params={"unitdp": 4})
    elif operation["kind"] == "csv":
        response = xero_client.put_bytes(
            f"{endpoint}/Attachments/{body['name']}", body["content"], "text/csv", body["name"],
            idempotency_key=key,
        )
    else:
        response = xero_client.put(f"{endpoint}/History", {"HistoryRecords": [body]}, idempotency_key=key)
    candidates = [response]
    for name in ("Invoices", "Payments", "Elements", "HistoryRecords", "Attachments"):
        candidates.extend(response.get(name, []))
    if any(item.get("HasErrors") or item.get("ValidationErrors") for item in candidates):
        raise ValueError("Xero returned a validation error.")


def retry_allowed(operation: dict, now: datetime | None = None) -> bool:
    if operation["attempts"] != 1:
        return False
    elapsed = (now or datetime.now(UTC)) - datetime.fromisoformat(operation["started_at"])
    return 0 <= elapsed.total_seconds() < MAX_RETRY_AGE_SECONDS

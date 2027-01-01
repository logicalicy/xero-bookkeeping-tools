"""Validate, create, resume and flag drafts through the existing Xero client."""

import re
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from .. import xero_client
from .models import Draft, Evidence, SalesSettings, StatusNote

_XERO_VALIDATION_MESSAGES = {
    "organisation_mismatch": "The connected Xero organisation differs from .local/sales.json.",
    "base_currency_mismatch": "The Xero base currency differs from .local/sales.json.",
    "period_locked": "The journal date is in a locked Xero period.",
    "unsuitable_account": "Xero account {code} is unavailable or has the wrong type.",
    "unsuitable_tax_code": "Xero tax code {tax} is unavailable for account {code}.",
    "duplicate_reference": "Several Xero journals share this reference. Review them in Xero.",
    "reference_already_used": "An entry with this reference already exists outside draft status. Review it in Xero.",
    "draft_missing": "There is no Xero draft to flag for this payout.",
    "unscoped_payout": "A journal for this payout ID has no provider account in its reference. Review it in Xero before continuing.",
    "cannot_flag_status": "Choose a failed or cancelled payout to flag for review.",
    "cannot_save_status": "Choose pending or succeeded to save a payout fee draft.",
    "unbalanced_lines": "The journal needs at least two non-zero lines that balance.",
    "inexact_amount": "Xero's numeric format cannot represent this journal amount exactly.",
    "draft_status_changed": "The Xero journal is no longer a draft. Review it in Xero.",
    "draft_mismatch": "The existing Xero draft differs from this calculation. Review it in Xero.",
    "draft_unconfirmed": "Xero did not confirm the draft. Review the journal before retrying.",
    "journal_response": "Unexpected Xero response while {operation}. Check Xero for the draft before retrying.",
    "journal_validation": "Xero reported validation errors while {operation}. Check the draft before retrying.",
    "journal_id": "Xero returned a missing or different journal ID. Review the journal in Xero before retrying.",
    "evidence_mismatch": "Source evidence differs from the file on the existing draft. Review it in Xero.",
    "attachment_unconfirmed": "Xero did not confirm the attachment. Check the draft before retrying.",
    "history_unconfirmed": "Xero did not confirm the history note. Check the draft before retrying.",
}
_MISSING_FIELD = object()


def _parse_xero_date(value: str) -> date:
    match = re.fullmatch(r"/Date\((-?[0-9]+)(?:[+-][0-9]{4})?\)/", value)
    if match:
        return datetime.fromtimestamp(int(match.group(1)) / 1000, UTC).date()
    return datetime.fromisoformat(value).date()


def _read_verified_organisation(settings: SalesSettings) -> dict:
    organisations = xero_client.get("Organisation")["Organisations"]
    if len(organisations) != 1 or organisations[0]["OrganisationID"] != settings.xero_organisation_id:
        raise ValueError(_XERO_VALIDATION_MESSAGES["organisation_mismatch"])
    organisation = organisations[0]
    if organisation["BaseCurrency"] != settings.base_currency:
        raise ValueError(_XERO_VALIDATION_MESSAGES["base_currency_mismatch"])
    return organisation


def _validate_open_period(organisation: dict, journal_date: date) -> None:
    for field in ("PeriodLockDate", "EndOfYearLockDate"):
        if organisation.get(field) and journal_date <= _parse_xero_date(organisation[field]):
            raise ValueError(_XERO_VALIDATION_MESSAGES["period_locked"])


def _validate_accounts_and_tax_rates(settings: SalesSettings, draft: Draft) -> None:
    accounts = {item.get("Code"): item for item in xero_client.get("Accounts")["Accounts"]}
    rates = {item["TaxType"]: item for item in xero_client.get("TaxRates")["TaxRates"]}
    account_roles = {
        settings.sales_account: ("Class", "REVENUE", "CanApplyToRevenue"),
        settings.clearing_account: ("Type", "CURRENT", "CanApplyToAssets"),
        settings.fees_account: ("Class", "EXPENSE", "CanApplyToExpenses"),
    }
    for line in draft.lines:
        account = accounts.get(line.code, {})
        field, allowed, tax_flag = account_roles[line.code]
        if account.get("Status") != "ACTIVE" or account.get(field) != allowed or account.get("SystemAccount"):
            raise ValueError(_XERO_VALIDATION_MESSAGES["unsuitable_account"].format(code=line.code))
        rate = rates.get(line.tax, {})
        if rate.get("Status") != "ACTIVE" or rate.get(tax_flag) is not True:
            raise ValueError(_XERO_VALIDATION_MESSAGES["unsuitable_tax_code"].format(tax=line.tax, code=line.code))


def _validate_response_errors(record: dict, operation: str) -> None:
    if record.get("HasErrors") or record.get("ValidationErrors") or record.get("Status") == "ERROR":
        raise ValueError(_XERO_VALIDATION_MESSAGES["journal_validation"].format(operation=operation))


def _read_response_records(response: object, collection: str, operation: str) -> list[dict]:
    message = _XERO_VALIDATION_MESSAGES["journal_response"].format(operation=operation)
    if not isinstance(response, dict):
        raise ValueError(message)
    _validate_response_errors(response, operation)
    records = response.get(collection)
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ValueError(message)
    for record in records:
        _validate_response_errors(record, operation)
    return records


def _read_journal_result(response: dict, operation: str, *, search: bool = False) -> dict | None:
    journals = _read_response_records(response, "ManualJournals", operation)
    if search:
        if len(journals) > 1:
            raise ValueError(_XERO_VALIDATION_MESSAGES["duplicate_reference"])
        if not journals:
            return None
    if len(journals) != 1:
        raise ValueError(_XERO_VALIDATION_MESSAGES["journal_response"].format(operation=operation))
    return journals[0]


def _find_existing_draft(reference: str) -> dict | None:
    response = xero_client.get("ManualJournals", {"where": f'Narration=="{reference}"', "page": 1})
    return _read_journal_result(response, "searching for the draft", search=True)


def _check_unscoped_payout(reference: str | None) -> None:
    if reference and _find_existing_draft(reference) is not None:
        raise ValueError(_XERO_VALIDATION_MESSAGES["unscoped_payout"])


def _record_payout_status(journal_id: str, note: StatusNote) -> None:
    history_path = f"ManualJournals/{journal_id}/History"
    history = _read_response_records(xero_client.get(history_path), "HistoryRecords", "reading journal history")
    if all(row.get("Details") != note.text for row in history):
        response = xero_client.put(
            history_path, {"HistoryRecords": [{"Details": note.text}]},
            idempotency_key=sha256(f"{journal_id}:{note.status}".encode()).hexdigest(),
        )
        saved_notes = _read_response_records(response, "HistoryRecords", "adding the history note")
        if all(row.get("Details") != note.text for row in saved_notes):
            raise ValueError(_XERO_VALIDATION_MESSAGES["history_unconfirmed"])


def flag_draft(
    reference: str, settings: SalesSettings, note: StatusNote, *, unscoped_reference: str | None = None,
) -> str:
    if note.status not in {"failed", "cancelled"}:
        raise ValueError(_XERO_VALIDATION_MESSAGES["cannot_flag_status"])
    _read_verified_organisation(settings)
    journal = _find_existing_draft(reference)
    if journal is None:
        _check_unscoped_payout(unscoped_reference)
        raise ValueError(_XERO_VALIDATION_MESSAGES["draft_missing"])
    journal_id = _resolve_verified_draft(
        journal, {"Narration": reference, "Status": "DRAFT"}, _XERO_VALIDATION_MESSAGES["reference_already_used"],
    )
    _record_payout_status(journal_id, note)
    return journal_id


def _build_journal_rows(draft: Draft) -> list[dict]:
    if len(draft.lines) < 2 or not all(line.amount for line in draft.lines) or sum(line.amount for line in draft.lines):
        raise ValueError(_XERO_VALIDATION_MESSAGES["unbalanced_lines"])
    rows = []
    for line in draft.lines:
        amount = float(line.amount)
        if Decimal(str(amount)) != line.amount:
            raise ValueError(_XERO_VALIDATION_MESSAGES["inexact_amount"])
        rows.append({
            "AccountCode": line.code, "LineAmount": amount, "TaxType": line.tax, "Description": line.description,
        })
    return rows


def _read_line_signature(lines: list[dict]) -> Counter[tuple[str, Decimal, str, str]]:
    signature = Counter()
    for row in lines:
        _validate_response_errors(row, "checking journal lines")
        amount = Decimal(str(row["LineAmount"]))
        if not amount.is_finite():
            raise ValueError(_XERO_VALIDATION_MESSAGES["draft_mismatch"])
        signature[row["AccountCode"], amount, row["TaxType"], row["Description"]] += 1
    return signature


def _read_journal_field(journal: dict, field: str) -> object:
    mismatch = _XERO_VALIDATION_MESSAGES["draft_mismatch"]
    if field == "Date":
        value = journal.get("DateString") or journal.get("Date", _MISSING_FIELD)
        if value is _MISSING_FIELD:
            return value
        try:
            return _parse_xero_date(value).isoformat()
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise ValueError(mismatch) from exc
    value = journal.get(field, _MISSING_FIELD)
    if field != "JournalLines" or value is _MISSING_FIELD:
        return value
    if not isinstance(value, list):
        raise ValueError(mismatch)
    if not value:
        return _MISSING_FIELD
    try:
        return _read_line_signature(value)
    except (AttributeError, KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError(mismatch) from exc


def _verify_journal_fields(journal: dict, journal_id: str, expected: dict, status_error: str) -> bool:
    """Check supplied values and report fields omitted from a sparse response."""
    if journal.get("ManualJournalID") != journal_id:
        raise ValueError(_XERO_VALIDATION_MESSAGES["journal_id"])
    complete = True
    for field, expected_value in expected.items():
        value = _read_journal_field(journal, field)
        if value is _MISSING_FIELD:
            complete = False
            continue
        if field == "JournalLines":
            expected_value = _read_line_signature(expected_value)
        matches = value is expected_value if field == "ShowOnCashBasisReports" else value == expected_value
        if not matches:
            raise ValueError(status_error if field == "Status" else _XERO_VALIDATION_MESSAGES["draft_mismatch"])
    return complete


def _resolve_verified_draft(journal: dict, expected: dict, status_error: str) -> str:
    journal_id = journal.get("ManualJournalID")
    if not isinstance(journal_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", journal_id):
        raise ValueError(_XERO_VALIDATION_MESSAGES["journal_id"])
    if not _verify_journal_fields(journal, journal_id, expected, status_error):
        detail = _read_journal_result(xero_client.get(f"ManualJournals/{journal_id}"), "reading the draft by ID")
        if not _verify_journal_fields(detail, journal_id, expected, _XERO_VALIDATION_MESSAGES["draft_status_changed"]):
            raise ValueError(_XERO_VALIDATION_MESSAGES["draft_unconfirmed"])
    return journal_id


def _select_missing_evidence(evidence_files: tuple[Evidence, ...], existing: set[str]) -> list[Evidence]:
    uploads = []
    for evidence in evidence_files:
        managed = re.compile(rf"{re.escape(evidence.label)}-[0-9a-fA-F]{{64}}\.csv")
        if any(name != evidence.filename and managed.fullmatch(name) for name in existing):
            raise ValueError(_XERO_VALIDATION_MESSAGES["evidence_mismatch"])
        if evidence.filename not in existing:
            uploads.append(evidence)
    return uploads


def _read_attachment_names(response: object, operation: str) -> set[str]:
    records = _read_response_records(response, "Attachments", operation)
    filenames = [record.get("FileName") for record in records]
    if any(not isinstance(name, str) or not name for name in filenames):
        raise ValueError(_XERO_VALIDATION_MESSAGES["journal_response"].format(operation=operation))
    return set(filenames)


def save_draft(
    draft: Draft, settings: SalesSettings, note: StatusNote | None = None, *, unscoped_reference: str | None = None,
) -> str:
    if note is not None and note.status not in {"pending", "succeeded"}:
        raise ValueError(_XERO_VALIDATION_MESSAGES["cannot_save_status"])
    rows = _build_journal_rows(draft)
    organisation = _read_verified_organisation(settings)
    _validate_open_period(organisation, draft.date)
    _validate_accounts_and_tax_rates(settings, draft)
    expected = {
        "Narration": draft.reference, "Date": draft.date.isoformat(), "Status": "DRAFT",
        "LineAmountTypes": "Exclusive", "ShowOnCashBasisReports": settings.show_on_cash_basis,
        "JournalLines": rows,
    }
    journal = _find_existing_draft(draft.reference)
    if journal is None:
        _check_unscoped_payout(unscoped_reference)
        key = sha256(draft.reference.encode()).hexdigest()
        response = xero_client.put("ManualJournals", {"ManualJournals": [expected]}, idempotency_key=key)
        journal = _read_journal_result(response, "creating the draft")
        status_error = _XERO_VALIDATION_MESSAGES["draft_unconfirmed"]
    else:
        status_error = _XERO_VALIDATION_MESSAGES["reference_already_used"]
    journal_id = _resolve_verified_draft(journal, expected, status_error)
    attachment_path = f"ManualJournals/{journal_id}/Attachments"
    existing = _read_attachment_names(xero_client.get(attachment_path), "reading journal attachments")
    uploads = _select_missing_evidence(draft.evidence, existing)
    for evidence in uploads:
        response = xero_client.put_bytes(
            f"{attachment_path}/{evidence.filename}", evidence.contents, "text/csv", evidence.filename,
        )
        if evidence.filename not in _read_attachment_names(response, "uploading the attachment"):
            raise ValueError(_XERO_VALIDATION_MESSAGES["attachment_unconfirmed"])
    if note is not None:
        _record_payout_status(journal_id, note)
    return journal_id

"""Rules for settlement evidence and review choices."""

from datetime import date
from decimal import Decimal, InvalidOperation


def money(value: str | int | float) -> Decimal:
    """Convert a finite, non-negative decimal without binary-float arithmetic."""
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Enter a valid amount.") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Enter a finite, non-negative amount.")
    return result


def statement_settlement(
    invoice_currency: str,
    foreign_amount: str,
    base_currency: str,
    posted_amount: str,
    fee: str,
    posted_date: str,
) -> dict:
    original = money(foreign_amount)
    posted = money(posted_amount)
    charge = money(fee)
    if not original or not posted:
        raise ValueError("The purchase and posted amounts must be positive.")
    try:
        day = date.fromisoformat(posted_date)
    except ValueError:
        raise ValueError("Enter the statement date as YYYY-MM-DD.") from None
    return {
        "source": "statement",
        "invoice_currency": invoice_currency,
        "foreign_amount": str(original),
        "base_currency": base_currency,
        "posted_amount": str(posted),
        "fee": str(charge),
        "posted_date": day.isoformat(),
        "effective_rate": str(posted / original),
    }


def tax_proposal(
    existing: str,
    supplier: str,
    account: str,
    overseas: bool,
    conflict: bool,
    active: set[str],
) -> str | None:
    """Return an eligible purchase tax code or defer to the reviewer."""
    if conflict:
        return None
    if existing:
        return existing if existing in active else None
    configured = {code for code in (supplier, account) if code}
    if configured:
        valid = configured & active
        return next(iter(valid)) if len(configured) == len(valid) == 1 else None
    return "NONE" if overseas and "NONE" in active else None


def active_purchase_taxes(tax_rates: dict, account: dict) -> dict[str, str]:
    account_class = (account.get("Class") or "").lower()
    applicability = {
        "asset": "CanApplyToAssets",
        "equity": "CanApplyToEquity",
        "expense": "CanApplyToExpenses",
        "liability": "CanApplyToLiabilities",
        "revenue": "CanApplyToRevenue",
    }.get(account_class)
    return {
        rate["TaxType"]: name for name, rate in tax_rates.items()
        if rate.get("TaxType") and rate.get("Status", "ACTIVE") == "ACTIVE"
        and (not applicability or rate.get(applicability) is not False)
    }

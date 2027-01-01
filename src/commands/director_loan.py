"""Director loan commands — mark bills as paid and show balance summary."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import click
import httpx
import questionary
from rich.console import Console
from rich.rule import Rule
from rich.table import Table

from ..constants import AUTHORISED
from ..currency import _parse_xero_date
from ..interactive_resolve import money

console = Console()


def _account(config: dict) -> tuple[str, str]:
    loan = config.get("director_loan", {})
    code = str(loan.get("account_code") or "").strip()
    if not code:
        raise click.ClickException("Set director_loan.account_code to your Xero account code in config/xero.config.json.")
    return code, loan.get("account_name") or "Directors Loan Account"


def _currency_code(invoice: dict) -> str:
    code = invoice.get("CurrencyCode")
    if not isinstance(code, str) or not code.strip():
        raise click.ClickException("Xero did not return a currency for a bill or payment. Check the record in Xero.")
    return code.strip()


def _reported_amount(value, field: str) -> Decimal:
    try:
        return money(value)
    except ValueError:
        raise click.ClickException(f"Xero did not return a valid {field} amount. Check the record in Xero.") from None


def register(cli: click.Group, load_audit_config) -> None:
    """Register director loan commands on the CLI group."""

    @cli.command("mark-as-director-loan-payment")
    @click.option(
        "--days",
        default=int(os.environ.get("AUDIT_LOOKBACK_DAYS", 90)),
        show_default=True,
        help="Lookback window (days) to find authorised bills.",
    )
    @click.option("--dry-run", is_flag=True, help="Show what would happen without writing to Xero.")
    def mark_as_director_loan_payment(days: int, dry_run: bool):
        """Select authorised bills and record verified personal payments."""
        from .. import xero_client
        from .review import open_review, run_review

        _account(load_audit_config())
        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y,%m,%d")
        try:
            bills = [bill for bill in xero_client.paginate("Invoices", "Invoices", params={
                "where": f'Type=="ACCPAY" AND Date>=DateTime({since}) AND Status=="{AUTHORISED}"',
                "order": "Date DESC", "unitdp": 4,
            }) if bill.get("AmountDue") is not None and money(bill["AmountDue"]) > 0]
        except (ValueError, KeyError) as exc:
            raise click.ClickException(str(exc)) from None
        except (httpx.HTTPError, RuntimeError):
            raise click.ClickException("Could not fetch authorised bills from Xero. Check the connection and retry.") from None
        if not bills:
            click.echo("No authorised bills with outstanding balances.")
            return
        choices = [questionary.Choice(
            title=f"{bill.get('Contact', {}).get('Name', '')!r} · {_currency_code(bill)} {bill['AmountDue']}",
            value=bill["InvoiceID"],
        ) for bill in bills]
        selected = questionary.checkbox("Select bills to review for personal payment:", choices=choices).ask()
        if not selected:
            return
        with open_review(load_audit_config, dry_run) as workflow:
            for invoice in selected:
                if run_review(workflow, invoice, "payment", False) == "quit":
                    return

    @cli.command("director-loan-balance")
    @click.option("--days", default=365, show_default=True, help="Days back to look for director loan payments.")
    def loan_balance(days: int):
        """Show Directors Loan Account balance — payments made vs. bills still outstanding."""
        from .. import xero_client
        from ..currency import organisation_base_currency

        directors_loan_code, directors_loan_name = _account(load_audit_config())

        def _parse_date(raw: str) -> str:
            return _parse_xero_date(raw) or (raw or "")[:10]

        console.print()

        console.print(f"[bold]Fetching payments from {directors_loan_code} – {directors_loan_name}...[/bold]")
        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        xero_date = since.replace("-", ",")

        try:
            payments = list(xero_client.paginate(
                "Payments", "Payments",
                params={
                    "where": f'Account.Code=="{directors_loan_code}" AND Date>=DateTime({xero_date}) AND Status=="{AUTHORISED}"',
                    "order": "Date DESC",
                },
            ))
        except ValueError:
            raise click.ClickException("Xero returned an invalid payments response. Check the records.") from None
        except (httpx.HTTPError, RuntimeError):
            raise click.ClickException("Could not fetch payments from Xero. Check the connection and retry.") from None

        paid_totals: dict[str, Decimal] = {}
        account_totals: dict[str, Decimal] = {}

        console.print("[bold]Fetching outstanding authorised bills...[/bold]")
        try:
            bills = list(xero_client.paginate(
                "Invoices", "Invoices",
                params={
                    "where": f'Type=="ACCPAY" AND Status=="{AUTHORISED}"',
                    "order": "Date DESC",
                    "unitdp": 4,
                },
            ))
        except ValueError:
            raise click.ClickException("Xero returned an invalid bills response. Check the records.") from None
        except (httpx.HTTPError, RuntimeError):
            raise click.ClickException("Could not fetch authorised bills from Xero. Check the connection and retry.") from None

        outstanding_bills = [b for b in bills if _reported_amount(b.get("AmountDue"), "outstanding bill") > 0]
        outstanding_totals: dict[str, Decimal] = {}

        console.print()

        if payments:
            base_currency = None
            pay_table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 1))
            pay_table.add_column("Date", width=12)
            pay_table.add_column("Supplier", min_width=28)
            pay_table.add_column("Amount", justify="right", width=12)
            pay_table.add_column("DLA amount", justify="right", width=12)
            for p in payments:
                invoice = (p.get("Invoice") or {})
                supplier = (invoice.get("Contact") or {}).get("Name") or "—"
                amount = _reported_amount(p.get("Amount"), "payment")
                currency = _currency_code(invoice)
                paid_totals[currency] = paid_totals.get(currency, Decimal(0)) + amount
                bank_display = "Unavailable"
                account_currency = (p.get("Account") or {}).get("CurrencyCode")
                if not account_currency:
                    if base_currency is None:
                        base_currency = organisation_base_currency()
                    account_currency = base_currency
                account_currency = _currency_code({"CurrencyCode": account_currency})
                if p.get("BankAmount") is not None:
                    bank_amount = _reported_amount(p["BankAmount"], "account-currency payment")
                else:
                    bank_amount = amount if account_currency == currency else None
                if bank_amount is not None:
                    account_totals[account_currency] = account_totals.get(account_currency, Decimal(0)) + bank_amount
                    bank_display = f"{account_currency} {bank_amount:,.2f}"
                pay_table.add_row(
                    _parse_date(p.get("Date", "")) or "—",
                    supplier[:40],
                    f"{currency} {amount:,.2f}",
                    bank_display,
                )
            console.print(f"[bold green]Payments from {directors_loan_code} (last {days} days)[/bold green]")
            console.print(pay_table)
        else:
            console.print(f"[dim]No payments posted from {directors_loan_code} in the last {days} days.[/dim]\n")

        if outstanding_bills:
            bill_table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 1))
            bill_table.add_column("Date", width=12)
            bill_table.add_column("Supplier", min_width=28)
            bill_table.add_column("Amount due", justify="right", width=12)
            bill_table.add_column("Ref", width=24)
            for b in outstanding_bills:
                amount = _reported_amount(b["AmountDue"], "outstanding bill")
                currency = _currency_code(b)
                outstanding_totals[currency] = outstanding_totals.get(currency, Decimal(0)) + amount
                bill_table.add_row(
                    _parse_date(b.get("Date", "")) or "—",
                    (b.get("Contact", {}).get("Name", "—") or "—")[:40],
                    f"{currency} {amount:,.2f}",
                    (b.get("InvoiceNumber") or b.get("Reference") or "")[:24],
                )
            console.print("[bold yellow]Outstanding authorised bills (unpaid)[/bold yellow]")
            console.print(bill_table)
        else:
            console.print("[green]No outstanding authorised bills.[/green]\n")

        for code in sorted(paid_totals.keys() | outstanding_totals.keys()):
            console.print(Rule(f"{code} totals", style="dim"))
            paid = paid_totals.get(code, Decimal(0))
            outstanding = outstanding_totals.get(code, Decimal(0))
            console.print(f"  Paid from {directors_loan_code} (last {days}d): {paid:,.2f}")
            console.print(f"  Still outstanding: {outstanding:,.2f}")
            if code in account_totals:
                console.print(f"  Recorded DLA account-currency payments: {account_totals[code]:,.2f}")
        for code in sorted(account_totals.keys() - (paid_totals.keys() | outstanding_totals.keys())):
            console.print(f"  {code} recorded DLA account-currency payments: {account_totals[code]:,.2f}")
        console.print()

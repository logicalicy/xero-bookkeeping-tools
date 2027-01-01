"""Select one or more bills for the shared interactive review graph."""

from datetime import UTC, datetime, timedelta

import click

from .. import xero_client
from ..constants import DRAFT, SUBMITTED


def _draft_bills(days: int, order: str):
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y,%m,%d")
    return xero_client.paginate("Invoices", "Invoices", params={
        "where": f'Type=="ACCPAY" AND Date>=DateTime({since}) AND (Status=="{DRAFT}" OR Status=="{SUBMITTED}")',
        "order": f"Date {order}",
        "unitdp": 4,
    })


def _pick_bill(days: int, pending: list[str]) -> str | None:
    choices = {str(index): invoice for index, invoice in enumerate(pending, 1)}
    for number, invoice in choices.items():
        click.echo(f"{number}. {invoice} · saved review")
    for bill in _draft_bills(days, "DESC"):
        invoice_id = bill["InvoiceID"]
        if invoice_id in pending:
            continue
        number = str(len(choices) + 1)
        choices[number] = invoice_id
        supplier = (bill.get("Contact") or {}).get("Name", "")
        click.echo(f"{number}. {supplier!r} · {bill.get('CurrencyCode', '')} {bill.get('Total', '')}")
    if not choices:
        click.echo("No draft or submitted bills or saved reviews.")
        return None
    selected = click.prompt("Pick a bill", type=click.Choice([*choices, "q"]), default="q")
    return choices.get(selected)

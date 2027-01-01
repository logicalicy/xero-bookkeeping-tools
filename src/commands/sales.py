"""Preview monthly sales and payout fees or write drafts to Xero."""

from collections.abc import Mapping
from contextlib import contextmanager
from json import JSONDecodeError
from pathlib import Path

import click
import httpx

from ..sales.previews import (
    FlagDraft,
    PayoutBlocked,
    SaveDraft,
    has_pending_payout_warning,
)
from ..sales.provider_contracts import ProviderRegistration
from ..sales.providers import PROVIDERS
from ..sales.review_graph import ReviewChoice, run_sales_review, sales_review_id
from ..sales.workflows import prepare_month, prepare_payout

_XERO_ERROR_MESSAGES = {
    "http_status": "Xero returned HTTP {status}. Check Xero for an existing draft before retrying.",
    "request_failed": "The Xero request failed. Check Xero for an existing draft before retrying.",
    "unexpected_response": "Unexpected Xero response. Check Xero for an existing draft before retrying.",
}
_PROVIDER_ERROR_MESSAGES = {
    "http_status": "The payment provider returned HTTP {status}. Check the account, permissions and inputs.",
    "request_failed": "The payment provider request failed. Retry the preview.",
    "unexpected_response": "Unexpected provider response. Review before drafting.",
}


@contextmanager
def _report_cli_errors(messages: Mapping[str, str]):
    try:
        yield
    except httpx.HTTPStatusError as exc:
        raise click.ClickException(messages["http_status"].format(status=exc.response.status_code)) from None
    except httpx.HTTPError:
        raise click.ClickException(messages["request_failed"]) from None
    except (KeyError, TypeError, JSONDecodeError):
        raise click.ClickException(messages["unexpected_response"]) from None
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None


def _choose_sales_action(action: SaveDraft | FlagDraft) -> ReviewChoice:
    click.echo(f"Xero organisation: {action.settings.xero_organisation_id}")
    if isinstance(action, SaveDraft):
        draft = action.draft
        click.echo(f"Xero journal: {draft.reference} | {draft.date} | {action.settings.base_currency}")
        for line in draft.lines:
            side = "Debit" if line.amount > 0 else "Credit"
            click.echo(f"  {side} {abs(line.amount):,.2f} to {line.code} [VAT {line.tax}] | {line.description}")
        cash_basis = "yes" if action.settings.show_on_cash_basis else "no"
        click.echo(f"Tax basis: exclusive | Show on cash basis reports: {cash_basis}")
        for evidence in draft.evidence:
            click.echo(f"  Evidence: {evidence.filename}")
    else:
        click.echo(f"Xero journal: {action.reference}")
    if action.note is not None:
        click.echo(f"  Status note: {action.note.text}")
    return click.prompt(action.question, type=click.Choice(("y", "n", "pause"), case_sensitive=False), default="n")


def _run_sales_review(review_id: str, *, action: SaveDraft | FlagDraft | None = None, discard: bool = False) -> None:
    click.echo(f"Sales review {review_id}")
    with _report_cli_errors(_XERO_ERROR_MESSAGES):
        result = run_sales_review(review_id, _choose_sales_action, action=action, discard=discard)
    status = result["status"]
    if status == "paused":
        click.echo(f"Review paused. Resume with uv run audit.py sales resume {review_id}")
    elif status == "discarded":
        click.echo("Saved sales review discarded.")
    elif status == "declined":
        click.echo("Sales proposal declined.")
    elif status in {"completed", "flagged"}:
        suffix = " flagged for review." if status == "flagged" else ""
        click.echo(f"Xero draft {result['journal_id']}{suffix}")


def _review_draft(action: SaveDraft | FlagDraft) -> None:
    if isinstance(action, SaveDraft) and not action.draft.lines:
        click.echo("There is no amount to draft.")
        return
    _run_sales_review(sales_review_id(action), action=action)


def register(
    cli: click.Group,
    _load_audit_config,
    *,
    providers: Mapping[str, ProviderRegistration] = PROVIDERS,
) -> None:
    @cli.group()
    def sales():
        """Prepare sales and payout journals."""

    @sales.command("resume")
    @click.argument("review_id")
    @click.option("--discard", is_flag=True, help="End the local review without writing to Xero.")
    def resume(review_id: str, discard: bool) -> None:
        """Reopen a saved preview or continue an approved draft write."""
        _run_sales_review(review_id, discard=discard)

    @sales.command("month")
    @click.option("--provider", type=click.Choice(sorted(providers)), required=True)
    @click.option("--month", "month_value", required=True, metavar="YYYY-MM")
    @click.option("--draft", is_flag=True, help="Review the journal and confirm a Xero draft.")
    def month(provider: str, month_value: str, draft: bool) -> None:
        """Preview the sales activity for a closed month."""
        with _report_cli_errors(_PROVIDER_ERROR_MESSAGES):
            preview = prepare_month(provider, providers[provider].month, month_value, draft)
            for total in preview.activity:
                click.echo(
                    f"{total.currency} sales {total.sales:,.2f}, refunds {total.refunds:,.2f},"
                    f" customer tax {total.customer_tax:,.2f}"
                )
            for total in preview.fees:
                click.echo(f"{total.currency} sales fees {total.amount:,.2f}")
            for issue in preview.issues:
                click.echo(f"Review: {issue}")
            if preview.error:
                raise preview.error
            if not preview.activity:
                click.echo("There is no supported sales activity to draft.")
            if preview.clearing:
                click.echo(f"Monthly change in clearing: {preview.clearing.currency} {preview.clearing.amount:,.2f}")
            if preview.action:
                _review_draft(preview.action)

    payout_factories = {
        name: entry.payout_csv for name, entry in providers.items() if entry.payout_csv is not None
    }

    @sales.command("payout")
    @click.option("--provider", type=click.Choice(sorted(payout_factories)), required=True)
    @click.option("--file", "filename", type=click.Path(path_type=Path), required=True)
    @click.option("--status", type=click.Choice(["pending", "succeeded", "failed", "cancelled"]))
    @click.option("--draft", is_flag=True, help="Review and confirm a draft or a status note in Xero.")
    def payout(provider: str, filename: Path, status: str | None, draft: bool) -> None:
        """Preview a provider payout CSV and prepare its fee journal."""
        with _report_cli_errors(_PROVIDER_ERROR_MESSAGES):
            preview = prepare_payout(provider, payout_factories[provider], filename, status, draft)
            data = preview.payout
            click.echo(f"Payout {data.source_id} | Status: {preview.status or 'unconfirmed'}")
            click.echo(
                f"{data.currency} {data.gross:,.2f} released"
                f" less {data.fee:,.2f} fees = {data.net:,.2f} after fees"
            )
            if data.account_total is not None:
                click.echo(f"Expected bank deposit: {data.account_currency} {data.account_total:,.2f}")
            if has_pending_payout_warning(preview):
                click.echo("This draft needs a succeeded payout before you post it.")
            outcome = preview.outcome
            if outcome == "no-fee":
                click.echo("There is no payout fee to draft.")
            elif isinstance(outcome, PayoutBlocked):
                raise outcome.error
            elif isinstance(outcome, (SaveDraft, FlagDraft)):
                _review_draft(outcome)

"""Render the LangGraph review pauses and collect the reviewer's decisions."""

import logging
import os
from contextlib import contextmanager
from itertools import chain

import click
import httpx

from .. import queue
from ..interactive_resolve import active_purchase_taxes, tax_proposal
from ..review_graph import Review, invoice_actions
from ..review_storage import ReviewStorage


def _show_amounts(view: dict) -> None:
    settlement = view.get("settlement") or {}
    if settlement:
        click.echo(
            f"Statement · {settlement['base_currency']} {settlement['posted_amount']} on "
            f"{settlement['posted_date']} · separate fee {settlement['fee']} · "
            f"{settlement['effective_rate']} {settlement['base_currency']} per {settlement['invoice_currency']}"
        )
        if basis := settlement.get("foreign_amount_basis"):
            click.echo(f"Matched {basis} total · {settlement['invoice_currency']} {settlement['foreign_amount']}")
    estimate = view.get("estimate") or {}
    if estimate:
        click.echo(
            f"ECB estimate for review · {estimate['base_currency']} {estimate['estimated_amount']} "
            f"at {estimate['rate']} on {estimate['rate_date']}"
        )


def _show_diff(view: dict, review: Review) -> None:
    patch = view["patch"]
    bill = view["bill"]
    for key, value in patch.items():
        if key == "LineItems":
            for index, delta in enumerate(value):
                for field, candidate in delta.items():
                    previous = bill["LineItems"][index].get(field)
                    if previous != candidate:
                        click.echo(f"  Line {index + 1} {field}: {previous!r} → {candidate!r}")
        elif key == "Contact":
            contact = review.ref.suppliers[value["ContactID"]]
            click.echo(f"  Supplier: {bill['Contact'].get('Name', '')!r} → {contact.get('Name', '')!r}")
        elif bill.get(key) != value:
            click.echo(f"  {key}: {bill.get(key)!r} → {value!r}")


def _pick_supplier(ref, current: str, proposed: str = "") -> str:
    if current not in ref.suppliers:
        if proposed:
            click.echo(f"Receipt supplier: {proposed!r}")
        while True:
            value = click.prompt("Existing supplier name or contact ID").strip()
            matches = [
                key for key, contact in ref.suppliers.items()
                if key == value or contact.get("Name", "").casefold() == value.casefold()
            ]
            if len(matches) == 1:
                return matches[0]
            click.echo("Choose the exact name or ID of one active supplier in Xero.")
    return current


def _resolve_codes(view: dict, review: Review, answer: dict) -> None:
    bill = view["bill"]
    ref = review.ref
    patch = view["patch"]
    previous_contact = (patch.get("Contact") or bill["Contact"]).get("ContactID", "")
    if not ref.accounts or not ref.tax_rates or not ref.suppliers:
        raise click.ClickException("No active Xero suppliers, accounts or tax rates are available for review.")
    change_supplier = previous_contact in ref.suppliers and click.confirm(
        f"Change supplier {ref.suppliers[previous_contact].get('Name', '')!r}?", default=False,
    )
    answer["contact_id"] = _pick_supplier(
        ref, "" if change_supplier else previous_contact, view["receipt"].get("supplier", ""),
    )
    supplier = ref.suppliers[answer["contact_id"]]
    override_tax = click.confirm("Choose tax codes manually?", default=False)
    override_accounts = click.confirm("Review every account code?", default=False)
    answer["account_codes"], answer["tax_codes"] = {}, {}
    overseas = None
    tax_rules = review.config.get("account_tax_defaults", {})
    pending_lines = patch.get("LineItems", [])
    effective_taxes = []
    for index, original in enumerate(bill["LineItems"]):
        changes = pending_lines[index] if index < len(pending_lines) else {}
        line = {**original, **changes}
        current = line.get("AccountCode") or supplier.get("PurchasesDefaultAccountCode", "")
        if current not in ref.accounts or override_accounts:
            click.echo(f"Line {index + 1}: {line.get('Description', '')!r}")
            current = click.prompt(
                f"Account code for line {index + 1}", type=click.Choice(sorted(ref.accounts)),
                default=current if current in ref.accounts else None,
            )
        answer["account_codes"][str(index)] = current
        eligible = active_purchase_taxes(ref.tax_rates, ref.accounts[current])
        if not eligible:
            raise click.ClickException(f"No active Xero tax codes are available for line {index + 1}.")
        prior_tax = view["tax_choices"].get(str(index))
        if not override_tax and answer["contact_id"] == previous_contact and current == line.get("AccountCode"):
            explicit = prior_tax or original.get("TaxType", "")
        else:
            explicit = original.get("TaxType", "")
        supplier_tax = supplier.get("PurchasesDefaultTaxType", "")
        account_tax = tax_rules.get(current, "")
        conflict = override_tax or (view["receipt"].get("vat_shown") and explicit in {"", "NONE", None})
        if not (explicit or supplier_tax or account_tax or conflict) and overseas is None and "NONE" in eligible:
            overseas = click.confirm("Confirm that this supplier is overseas", default=view["overseas_contact"] == answer["contact_id"])
        default = tax_proposal(explicit or "", supplier_tax, account_tax, bool(overseas), conflict, set(eligible))
        if default is None:
            click.echo(", ".join(f"{code}: {name}" for code, name in sorted(eligible.items())))
            chosen = click.prompt(
                f"Tax code for line {index + 1}", type=click.Choice(sorted(eligible)),
                default=changes.get("TaxType") if changes.get("TaxType") in eligible else None,
            )
            answer["tax_codes"][str(index)] = chosen
        else:
            chosen = default
        effective_taxes.append(chosen)
    answer["overseas"] = bool(overseas)
    answer["tax_conflict"] = override_tax
    if bill.get("LineAmountTypes") == "NoTax" and any(code != "NONE" for code in effective_taxes):
        answer["tax_basis"] = click.prompt(
            "Tax basis for these amounts", type=click.Choice(["Inclusive", "Exclusive"]),
        )


def _collect_settlement(view: dict, answer: dict, review: Review) -> None:
    base = view["base_currency"]
    invoice_currency = view["bill"].get("CurrencyCode", base)
    foreign = view["receipt"].get("currency", invoice_currency) != base or invoice_currency != base
    payer = view["payer"] or click.prompt(
        "Who paid this bill?", type=click.Choice(["company", "personal", "unpaid", "unknown"]), default="unknown",
    )
    if not view["payer"]:
        review.remember_payer(payer)
    answer["payer"] = payer
    has_statement = bool(view["settlement"] and payer == view["payer"])
    totals = view.get("documented_totals") or {}
    totals_differ = view.get("documented_totals_differ", False)
    if payer in {"personal", "company"} and (foreign or payer == "personal") and click.confirm(
        f"Enter {'a replacement' if has_statement else 'a'} matched {base} statement amount?", default=False,
    ):
        basis = ""
        if totals_differ:
            click.echo(
                f"Receipt total · {invoice_currency} {totals['receipt']} | "
                f"Invoice total · {invoice_currency} {totals['invoice']}"
            )
            basis = click.prompt(
                "Which documented total matches the statement?",
                type=click.Choice(["receipt", "invoice", "skip"]), default="skip",
            )
            if basis == "skip":
                return
        answer["statement"] = {
            "foreign_amount_basis": basis,
            "amount": click.prompt(f"Posted purchase amount in {base}, excluding separately listed fees"),
            "fee": click.prompt(f"Separately listed fee in {base}", default="0"),
            "date": click.prompt("Posted date (YYYY-MM-DD)"),
        }
    if (
        payer == "personal" and foreign and view["estimate_enabled"] and totals and not totals_differ
        and not (has_statement or answer.get("statement") or view["estimate"])
    ):
        answer["request_estimate"] = click.confirm("Request a dated ECB estimate for review?", default=False)


def respond(view: dict, review: Review) -> dict:
    bill = view["bill"]
    click.echo(f"\n{bill.get('InvoiceNumber') or bill['InvoiceID']} · {bill['Contact'].get('Name', '')!r}")
    click.echo(f"{bill.get('Status', '')} · {bill.get('CurrencyCode', '')} {bill.get('Total', '')}")
    if view["message"]:
        click.echo(view["message"])
    _show_amounts(view)
    if view["payer"]:
        click.echo(f"Payer: {view['payer']}")
    if view["kind"] == "manual":
        click.echo(f"Xero write needs reconciliation: {view['operation']}. Check Xero before continuing.")
        return {"action": click.prompt("Action", type=click.Choice(["retry", "quit"]), default="quit")}
    if view["kind"] == "approval":
        _show_diff(view, review)
        approved = ["save-draft" if value == "fix" else value for value in invoice_actions(bill.get("Status", ""))]
        if bill.get("Status") == "SUBMITTED":
            click.echo("Save draft returns this bill to Draft. Submit keeps it awaiting approval.")
        action = click.prompt(
            "Final action", type=click.Choice([*approved, "edit", "skip", "reject", "quit"]), default="skip",
        )
        accept = bool(
            action in approved and view["evidence_enabled"] and view["estimate"]
            and click.confirm("Attach the accepted ECB estimate CSV and history note?", default=False)
        )
        return {"action": "fix" if action == "save-draft" else action, "accept_evidence": accept}

    if view["kind"] == "payment_details":
        payer = view["payer"]
        if payer != "personal":
            if payer and not click.confirm(f"Change saved payer ({payer})?", default=False):
                return {"action": "defer", "payer": payer}
            payer = click.prompt("Who paid this bill?", type=click.Choice(["company", "personal", "unpaid", "unknown"]),
                                 default=payer or "unknown")
            review.remember_payer(payer)
            if payer != "personal":
                return {"action": "continue", "payer": payer}
        confirmed_payer = True
        if view.get("confirm_payer"):
            confirmed_payer = click.confirm("The bill details changed. Confirm personal payment?", default=False)
            if not confirmed_payer:
                return {"action": "defer", "payer": payer}
            review.remember_payer(payer)
        click.echo(f"Outstanding: {bill['CurrencyCode']} {view['outstanding']}")
        options = ["enter-evidence", "defer", "decline", "quit"]
        if view["settlement"]:
            options.insert(0, "use-evidence")
        action = click.prompt("Director's loan payment", type=click.Choice(options), default="defer")
        answer = {"action": action, "payer": payer, "confirmed_payer": confirmed_payer}
        if action == "enter-evidence":
            answer["statement"] = {
                "foreign_amount": click.prompt(f"Matched payment amount in {bill['CurrencyCode']}", default=view["outstanding"]),
                "amount": click.prompt(f"Posted purchase amount in {view['base_currency']}, excluding separately listed fees"),
                "fee": click.prompt(f"Separately listed fee in {view['base_currency']}", default="0"),
                "date": click.prompt("Posted date (YYYY-MM-DD)"),
                "remaining_confirmed": bool(view["has_payments"] and click.confirm(
                    "Confirm this is a separate charge against the remaining balance", default=False,
                )),
            }
        return answer

    if view["kind"] == "payment_approval":
        payment = view["payment"]
        click.echo(f"Invoice payment: {bill['CurrencyCode']} {payment['Amount']:.2f}")
        account = view["payment_account"]
        click.echo(f"DLA account {account['Code']} ({account['AccountID']}) · {view['settlement']['base_currency']} "
                   f"{payment.get('BankAmount', payment['Amount']):.2f} on {payment['Date']}")
        click.echo(f"Separate fee: {view['settlement']['fee']} (excluded from bill payment)")
        click.echo(f"Reference: {payment['Reference']}")
        return {"action": click.prompt("Record payment", type=click.Choice(["pay", "edit", "defer", "decline", "quit"]),
                                       default="defer")}

    for issue in view["issues"]:
        click.echo(f"  {issue}")
    _show_diff(view, review)
    choices = ["continue", "edit", "refresh", "skip", "reject", "quit"]
    if view["payer"]:
        choices.insert(1, "change-payer")
    if view["currency_conflict"]:
        click.echo("Invoice and receipt currencies differ. Verify and correct the bill in Xero, then refresh.")
        choices = ["refresh", "skip", "reject", "quit"]
    action = click.prompt("Action", type=click.Choice(choices), default="skip")
    answer = {"action": action}
    if action == "edit":
        answer["instruction"] = click.prompt("Describe the edit")
    if action == "change-payer":
        view = {**view, "payer": ""}
        answer["action"] = "continue"
    if answer["action"] == "continue":
        _resolve_codes(view, review, answer)
        _collect_settlement(view, answer, review)
    return answer


@contextmanager
def open_review(load_audit_config, dry_run: bool):
    try:
        storage = ReviewStorage(dry_run)
        with storage.open() as saver:
            yield Review(load_audit_config(), storage, saver)
    except (httpx.HTTPError, OSError) as exc:
        raise click.ClickException(f"Could not continue review ({type(exc).__name__}). Review progress is saved.") from None
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from None


def run_review(review: Review, invoice: str, entry: str, with_evidence: bool) -> str:
    result = review.run(invoice, entry, with_evidence, respond)
    action = result["result"]
    if action in {"completed", "preview"}:
        preview = action == "preview" or review.storage.dry_run
        click.echo(f"Review {'preview complete' if preview else 'complete'}.")
        if result.get("message"):
            click.echo(result["message"])
        _show_amounts(result)
        if preview:
            return "preview"
        if result.get("payment_disposition") == "verified":
            click.echo("Director's loan payment verified in Xero.")
        elif result.get("payment_disposition") == "deferred":
            click.echo("Payment follow-up saved for later.")
            if result.get("payer") == "personal" and not result.get("settlement"):
                click.echo("Payment amount is still unverified.")
        elif result.get("payer") in {"company", "personal"}:
            click.echo(
                "Use the verified statement charge for reconciliation or reimbursement."
                if result.get("settlement") else "Payment amount is still unverified."
            )
    elif result.get("message"):
        click.echo(result["message"])
    return action


def register(cli: click.Group, load_audit_config) -> None:
    @cli.command()
    @click.argument("invoice_id", required=False)
    @click.option("--pick", is_flag=True, help="Choose a saved review or bill.")
    @click.option("--next", "next_bill", is_flag=True, help="Resume saved reviews, then review bills in date order.")
    @click.option("--days", default=int(os.environ.get("AUDIT_LOOKBACK_DAYS", 90)), show_default=True)
    @click.option("--verbose", "-v", is_flag=True)
    @click.option("--dry-run", is_flag=True, help="Preview without saving progress or writing to Xero.")
    @click.option(
        "--with-fx-evidence/--no-fx-evidence", default=False,
        help="Offer to attach approved ECB estimate evidence.",
    )
    def review(invoice_id: str | None, pick: bool, next_bill: bool, days: int, verbose: bool,
               dry_run: bool, with_fx_evidence: bool):
        """Review queued bills, select one, or resume reviews in order."""
        from .fix_bill import _draft_bills, _pick_bill

        if sum((bool(invoice_id), pick, next_bill)) > 1:
            raise click.UsageError("Choose only one of INVOICE_ID, --pick or --next.")
        if verbose:
            logging.getLogger("src").setLevel(logging.DEBUG)
        pending = [item["id"] for item in queue.list_pending()]
        if not pending and not (invoice_id or pick or next_bill):
            click.echo("Nothing in the queue.")
            return
        with open_review(load_audit_config, dry_run) as workflow:
            saved = workflow.open_invoices()
            if invoice_id or pick:
                selected = invoice_id or _pick_bill(days, saved)
                if selected:
                    run_review(workflow, selected, "fix", with_fx_evidence)
                return
            if next_bill:
                candidates = chain(saved, (bill["InvoiceID"] for bill in _draft_bills(days, "ASC")))
            else:
                candidates = dict.fromkeys([*(invoice for invoice in saved if invoice in pending), *pending])
            processed = set()
            for invoice in candidates:
                if invoice in processed:
                    continue
                processed.add(invoice)
                if run_review(workflow, invoice, "review", with_fx_evidence) == "quit":
                    break
                if next_bill and not click.confirm("Continue to the next bill?", default=True):
                    break

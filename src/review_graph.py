"""Resumable review and approved writes for one Xero bill."""

from __future__ import annotations

import os
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context
from pypdf.errors import PyPdfError

from . import currency, queue, reference_data_loader, review_writes
from .constants import AUTHORISED, DELETED, DRAFT, PAID, SUBMITTED, VOIDED
from .fix_bills import edit_proposal, interpret_receipt, propose_fixes, read_receipt
from .interactive_resolve import (
    active_purchase_taxes,
    money,
    statement_settlement,
    tax_proposal,
)
from .review_storage import ReviewStorage, review_thread
from .validators.bills import validate_bills


def invoice_actions(status: str) -> dict[str, str]:
    if status in {DRAFT, SUBMITTED}:
        return {"fix": DRAFT, "submit": SUBMITTED, "authorise": AUTHORISED}
    return {}


class ReviewState(TypedDict, total=False):
    tenant: str
    invoice_id: str
    entry: str
    evidence_enabled: bool
    bill: dict
    review_fingerprint: str
    receipt_fingerprint: str
    issue_labels: list[str]
    receipt: dict
    patch: dict
    tax_choices: dict[str, str]
    overseas_contact: str
    payer: str
    settlement: dict
    estimate: dict
    evidence_approved: bool
    approved_action: str
    operations: list[dict]
    operation_index: int
    confirmed_error: bool
    result: str
    message: str
    payment_disposition: str
    payer_needs_confirmation: bool
    payment_review_fingerprint: str


def _phase(kind: str, state: ReviewState, **values):
    return interrupt({
        "kind": kind,
        "bill": state["bill"],
        "issues": state["issue_labels"],
        "receipt": state["receipt"],
        "patch": state["patch"],
        "payer": state["payer"],
        "tax_choices": state["tax_choices"],
        "overseas_contact": state["overseas_contact"],
        "settlement": state["settlement"],
        "estimate": {key: value for key, value in state["estimate"].items() if key != "csv"},
        "message": state["message"],
        **values,
    })


def _currency_conflict(bill: dict, receipt: dict) -> bool:
    return bool(receipt.get("currency") and receipt["currency"] != bill.get("CurrencyCode"))


def _documented_totals(bill: dict, receipt: dict) -> dict[str, str]:
    totals = {}
    for source, value in (("receipt", receipt.get("amount")), ("invoice", bill.get("Total"))):
        if value is None or value == "":
            continue
        try:
            amount = money(value)
        except ValueError:
            continue
        if amount > 0:
            totals[source] = str(amount)
    return totals


def _totals_differ(totals: dict[str, str]) -> bool:
    return len({money(total) for total in totals.values()}) > 1


def _same_obligation(previous: dict, current: dict) -> bool:
    if not previous:
        return False
    contact_id = (previous.get("Contact") or {}).get("ContactID")
    if not isinstance(contact_id, str) or not contact_id.strip():
        return False
    try:
        return (
            contact_id == (current.get("Contact") or {}).get("ContactID")
            and previous.get("CurrencyCode") == current.get("CurrencyCode")
            and previous.get("Date") == current.get("Date")
            and money(previous.get("Total")) == money(current.get("Total"))
        )
    except ValueError:
        return False


def _outstanding_balance(bill: dict) -> Decimal | None:
    try:
        return money(bill.get("AmountDue"))
    except ValueError:
        return None


class Review:
    """Use one synchronous graph and a per-invoice lock for interactive review."""

    def __init__(self, config: dict, storage: ReviewStorage, saver):
        self.config = config
        self.storage = storage
        self.saver = saver
        self.tenant = os.environ.get("XERO_TENANT_ID", "").strip()
        if not self.tenant:
            raise ValueError("Set XERO_TENANT_ID before reviewing a bill.")
        self.base_currency = currency.organisation_base_currency()
        estimate = os.environ.get("XERO_AUDIT_ECB_ESTIMATE", "off")
        if estimate not in {"off", "review"}:
            raise ValueError("XERO_AUDIT_ECB_ESTIMATE must be off or review.")
        self.estimate_enabled = estimate == "review"
        self.interrupted_write = False
        self.active_thread = ""
        self._references = None
        self.graph = self._compile()

    @property
    def ref(self):
        if self._references is None:
            self._references = reference_data_loader.load_reference_data()
        return self._references

    def _compile(self):
        graph = StateGraph(ReviewState)
        for node in (
            self.load, self.details, self.approval, self.preflight, self.stage,
            self.send, self.reconcile, self.manual, self.finish,
            self.payment_check, self.payment_details, self.payment_approval,
        ):
            graph.add_node(node)
        graph.add_edge(START, "load")
        graph.add_edge("stage", "send")
        graph.add_edge("send", "reconcile")
        graph.add_edge("finish", END)
        return graph.compile(checkpointer=self.saver)

    def open_invoices(self) -> list[str]:
        if self.storage.dry_run:
            return []
        seen = set()
        active = []
        for saved in self.saver.list(None):
            key = saved.config["configurable"]["thread_id"]
            if key in seen:
                continue
            seen.add(key)
            values = saved.checkpoint["channel_values"]
            if values.get("tenant") == self.tenant and values.get("invoice_id") and (
                values.get("result") == "pending" or values.get("payment_disposition") == "deferred"
            ):
                active.append(values["invoice_id"])
        return active

    def run(self, invoice_id: str, entry: str, evidence: bool, respond) -> dict:
        thread = review_thread(self.tenant, invoice_id)
        self.active_thread = thread
        config = {"configurable": {"thread_id": thread}, "recursion_limit": 500}
        with self.storage.lock(thread), tracing_context(enabled=False):
            past = self.graph.get_state(config)
            self.interrupted_write = past.next == ("send",)
            initial = None if past.next else {
                "tenant": self.tenant,
                "invoice_id": invoice_id,
                "entry": entry,
                "evidence_enabled": evidence,
                "message": "",
            }
            while True:
                result = self.graph.invoke(initial, config, durability="sync")
                pending = result.get("__interrupt__")
                if not pending:
                    return result
                view = pending[0].value
                saved_payer = self.storage.payer(thread)
                if saved_payer and saved_payer != view.get("payer") and view["kind"] in {"details", "payment_details"}:
                    view = {**view, "payer": saved_payer, "settlement": {}, "estimate": {}}
                decision = respond(view, self)
                if decision["action"] in {"skip", "quit"}:
                    return {"result": decision["action"]}
                initial = Command(resume=decision)

    def remember_payer(self, payer: str) -> None:
        self.storage.remember_payer(self.active_thread, payer)

    def load(self, state: ReviewState) -> Command[Literal["details", "finish", "payment_check"]]:
        bill = review_writes.load_bill(state["invoice_id"])
        allowed = {DRAFT, SUBMITTED}
        payer = self.storage.payer(self.active_thread) or state.get("payer", "")
        same_payer = payer == state.get("payer", "")
        if not bill:
            return Command(update={"result": "unavailable", "message": "Xero did not return this bill."}, goto="finish")
        if bill.get("Status") == AUTHORISED and bill.get("Type") == "ACCPAY":
            snapshot = review_writes.bill_view(bill)
            prior = state.get("bill", {})
            identity_changed = bool(prior) and not _same_obligation(prior, snapshot)
            if same_payer and state.get("settlement"):
                receipt_file = read_receipt(bill)
                identity_changed = identity_changed or (
                    state.get("receipt_fingerprint", "") != (receipt_file.digest if receipt_file else "")
                )
            return Command(update={
                "bill": snapshot, "issue_labels": [], "receipt": state.get("receipt", {}),
                "patch": {}, "tax_choices": {}, "overseas_contact": "",
                "payer": payer,
                "settlement": state.get("settlement", {}) if same_payer and not identity_changed else {},
                "estimate": state.get("estimate", {}) if same_payer and not identity_changed else {},
                "payer_needs_confirmation": bool(state.get("payer_needs_confirmation") or identity_changed),
                "review_fingerprint": review_writes.fingerprint(bill),
                "result": "pending", "message": "",
            }, goto="payment_check")
        if bill.get("Status") not in allowed or bill.get("Type", "ACCPAY") != "ACCPAY" or state["entry"] == "payment":
            return Command(
                update={"result": "closed", "bill": review_writes.bill_view(bill),
                        "payment_disposition": "closed" if state.get("payment_disposition") == "deferred"
                        else state.get("payment_disposition", ""),
                        "message": f"Xero status: {bill.get('Status', 'unknown')}"},
                goto="finish",
            )
        snapshot = review_writes.bill_view(bill)
        validation = validate_bills([bill], self.ref)
        issues = validation[0].issues if validation else []
        receipt_file = read_receipt(bill)
        receipt = {}
        message = state.get("message", "")
        if receipt_file:
            try:
                receipt = interpret_receipt(receipt_file.content, receipt_file.media_type)
            except (RuntimeError, ValueError, PyPdfError):
                message = "Receipt interpretation failed. Verify the invoice against its receipt."
        patch = propose_fixes(snapshot, {issue.code for issue in issues}, self.ref, self.config, receipt)
        old_bill = state.get("bill", {})
        same_obligation = (
            _same_obligation(old_bill, snapshot)
            and state.get("receipt_fingerprint") == (receipt_file.digest if receipt_file else "")
        )
        return Command(update={
            "bill": snapshot, "review_fingerprint": review_writes.fingerprint(bill),
            "receipt_fingerprint": receipt_file.digest if receipt_file else "",
            "issue_labels": [f"{issue.code}: {issue.message}" for issue in issues],
            "receipt": receipt, "patch": patch, "tax_choices": {}, "overseas_contact": "",
            "payer": payer,
            "settlement": state.get("settlement", {}) if same_obligation and same_payer else {},
            "estimate": state.get("estimate", {}) if same_obligation and same_payer else {},
            "payment_disposition": state.get("payment_disposition", "") if same_obligation else "",
            "payer_needs_confirmation": bool(state.get("payer_needs_confirmation") or (
                old_bill and not same_obligation and payer == "personal"
            )),
            "evidence_approved": False, "approved_action": "", "operations": [],
            "operation_index": 0, "confirmed_error": False, "result": "pending", "message": message,
        }, goto="details")

    def _validate(self, state: ReviewState, answer: dict, patch: dict) -> tuple[dict, str]:
        bill = state["bill"]
        if _currency_conflict(bill, state["receipt"]):
            raise ValueError("The receipt currency differs from the bill. Verify and correct the bill in Xero, then refresh.")
        bill_currency = bill.get("CurrencyCode")
        if not bill_currency or (
            bill_currency != self.base_currency and not money(bill.get("CurrencyRate") or 0)
        ):
            raise ValueError("Verify the invoice currency and transaction-date rate in Xero, then refresh.")
        previous_contact = (patch.get("Contact") or bill["Contact"]).get("ContactID")
        contact_id = answer.get("contact_id") or previous_contact
        if contact_id not in self.ref.suppliers:
            raise ValueError("Select an existing active supplier. Create new suppliers in Xero.")
        if contact_id != bill["Contact"].get("ContactID"):
            patch["Contact"] = {"ContactID": contact_id}
        else:
            patch.pop("Contact", None)
        supplier = self.ref.suppliers[contact_id]
        account_rules = self.config.get("account_tax_defaults", {})
        lines = bill["LineItems"]
        proposed = patch.get("LineItems", [])
        if not lines or len(proposed) > len(lines):
            raise ValueError("Enter the correct line items in Xero, then refresh.")
        deltas = []
        reviewed_taxes = {}
        overseas = answer.get("overseas", state["overseas_contact"] == contact_id)
        for index, line in enumerate(lines):
            delta = proposed[index].copy() if index < len(proposed) else {}
            line_view = {**line, **delta}
            account_code = (
                answer.get("account_codes", {}).get(str(index)) or line_view.get("AccountCode")
                or supplier.get("PurchasesDefaultAccountCode")
            )
            if account_code not in self.ref.accounts:
                raise ValueError(f"Line {index + 1} needs an active account code.")
            explicit = answer.get("tax_codes", {}).get(str(index))
            same_coding = contact_id == previous_contact and account_code == line_view.get("AccountCode")
            if not explicit and same_coding and not answer.get("tax_conflict"):
                explicit = state["tax_choices"].get(str(index))
            if explicit:
                reviewed_taxes[str(index)] = explicit
            existing = explicit or line.get("TaxType")
            conflict = bool(answer.get("tax_conflict")) or (
                state["receipt"].get("vat_shown") and existing in (None, "", "NONE")
            )
            selected = tax_proposal(
                existing or "",
                supplier.get("PurchasesDefaultTaxType", ""),
                account_rules.get(account_code, ""),
                overseas is True,
                conflict and not explicit,
                set(active_purchase_taxes(self.ref.tax_rates, self.ref.accounts[account_code])),
            )
            if not selected:
                raise ValueError(f"Choose an active tax code for line {index + 1}.")
            if selected != line.get("TaxType"):
                delta["TaxType"] = selected
            else:
                delta.pop("TaxType", None)
            if account_code != line.get("AccountCode"):
                delta["AccountCode"] = account_code
            else:
                delta.pop("AccountCode", None)
            if not money(line_view.get("Quantity", 1)):
                raise ValueError(f"Line {index + 1} needs a positive quantity.")
            money(line_view.get("UnitAmount"))
            deltas.append(delta)
        basis = answer.get("tax_basis") or patch.get("LineAmountTypes")
        if basis is not None and basis not in {"Inclusive", "Exclusive", "NoTax"}:
            raise ValueError("Choose Xero's inclusive or exclusive tax basis.")
        if (basis or bill.get("LineAmountTypes")) == "NoTax" and any(
            delta.get("TaxType", line.get("TaxType")) != "NONE"
            for line, delta in zip(lines, deltas, strict=True)
        ):
            raise ValueError("Select the tax-inclusive or tax-exclusive basis to apply the chosen rate.")
        if basis and basis != bill.get("LineAmountTypes"):
            patch["LineAmountTypes"] = basis
        else:
            patch.pop("LineAmountTypes", None)
        if any(deltas):
            patch["LineItems"] = deltas
        else:
            patch.pop("LineItems", None)
        return reviewed_taxes, contact_id if overseas else ""

    def _settlement(self, state: ReviewState, answer: dict) -> tuple[str, dict, dict]:
        payer = answer.get("payer", self.storage.payer(self.active_thread) or state["payer"])
        if payer not in {"", "company", "personal", "unpaid", "unknown"}:
            raise ValueError("Choose a valid payer.")
        if payer and payer != self.storage.payer(self.active_thread):
            self.remember_payer(payer)
        settlement = dict(state["settlement"]) if payer == state["payer"] else {}
        estimate = dict(state["estimate"]) if payer == "personal" and payer == state["payer"] else {}
        bill = state["bill"]
        source_currency = bill.get("CurrencyCode")
        totals = _documented_totals(bill, state["receipt"])
        totals_differ = _totals_differ(totals)
        if totals_differ and "foreign_amount_basis" not in settlement:
            settlement = {}
            estimate = {}
        if answer.get("statement"):
            evidence = answer["statement"]
            if payer not in {"company", "personal"}:
                raise ValueError("Choose who paid the expense before entering a statement amount.")
            if not totals:
                raise ValueError("A positive documented purchase total is required to match the statement.")
            basis = evidence.get("foreign_amount_basis")
            if totals_differ and basis not in totals:
                raise ValueError("Choose the receipt or invoice total that matches the statement.")
            basis = basis if basis in totals else next(iter(totals))
            settlement = statement_settlement(
                source_currency, totals[basis], self.base_currency, evidence["amount"], evidence["fee"], evidence["date"],
            )
            settlement["foreign_amount_basis"] = basis
            estimate = {}
        if answer.get("request_estimate"):
            if not self.estimate_enabled or payer != "personal" or settlement or source_currency == self.base_currency:
                raise ValueError("ECB estimates are for personally paid foreign expenses with no statement evidence.")
            if totals_differ:
                raise ValueError("The invoice and receipt totals differ. Match a statement charge or leave payment unverified.")
            if not totals:
                raise ValueError("A positive documented purchase total is required for an ECB estimate.")
            day = currency._parse_xero_date(bill.get("Date")) or (bill.get("Date") or "")[:10]
            try:
                day = datetime.fromisoformat(day).date().isoformat()
            except ValueError:
                raise ValueError("A valid transaction date is required for an ECB estimate.") from None
            try:
                rate, rate_date, csv = currency.get_ecb_rate_and_csv(source_currency, self.base_currency, day)
            except (httpx.HTTPError, ValueError):
                raise ValueError("No ECB estimate is available for this currency and date.") from None
            total = money(next(iter(totals.values())))
            estimate = {
                "currency": source_currency, "foreign_amount": str(total), "base_currency": self.base_currency,
                "rate": str(rate), "rate_date": rate_date, "csv": csv,
                "estimated_amount": str((total * Decimal(str(rate))).quantize(Decimal("0.01"))),
            }
        return payer, settlement, estimate

    def details(self, state: ReviewState) -> Command[Literal["details", "approval", "load", "finish"]]:
        totals = _documented_totals(state["bill"], state["receipt"])
        answer = _phase(
            "details", state, base_currency=self.base_currency, estimate_enabled=self.estimate_enabled,
            currency_conflict=_currency_conflict(state["bill"], state["receipt"]),
            documented_totals=totals, documented_totals_differ=_totals_differ(totals),
        )
        action = answer["action"]
        if action == "reject":
            return Command(update={"result": "rejected", "message": ""}, goto="finish")
        if action == "refresh":
            self._references = None
            return Command(update={"message": ""}, goto="load")
        patch = deepcopy(state["patch"])
        try:
            if action == "edit":
                patch = edit_proposal(state["bill"], patch, answer["instruction"], self.ref)
                return Command(update={"patch": patch, "message": "Review the proposed edit."}, goto="details")
            tax_choices, overseas_contact = self._validate(state, answer, patch)
            payer, settlement, estimate = self._settlement(state, answer)
        except (ValueError, TypeError, RuntimeError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "The change could not be validated."
            return Command(update={"message": message}, goto="details")
        message = "ECB estimate ready. Review it alongside the invoice proposal." if answer.get("request_estimate") else ""
        return Command(update={
            "patch": patch, "tax_choices": tax_choices, "overseas_contact": overseas_contact,
            "payer": payer, "settlement": settlement, "estimate": estimate, "message": message,
        }, goto="approval")

    def _has_bill_amount(self, state: ReviewState) -> bool:
        lines = state["bill"]["LineItems"]
        changes = state["patch"].get("LineItems", [])
        try:
            if not any("UnitAmount" in line or "Quantity" in line for line in changes):
                return money(state["bill"].get("Total") or 0) > 0
            total = Decimal(0)
            for index, original in enumerate(lines):
                line = {**original, **(changes[index] if index < len(changes) else {})}
                subtotal = money(line.get("UnitAmount") or 0) * money(line.get("Quantity", 1))
                discount = money(line.get("DiscountRate") or 0)
                if discount > 100:
                    return False
                subtotal -= money(line.get("DiscountAmount") or 0) if line.get("DiscountAmount") else subtotal * discount / 100
                total += subtotal
            return total > 0
        except ValueError:
            return False

    def approval(self, state: ReviewState) -> Command[Literal["details", "approval", "preflight", "finish"]]:
        decision = _phase("approval", state, entry=state["entry"], evidence_enabled=state["evidence_enabled"])
        action = decision["action"]
        if action == "edit":
            return Command(goto="details")
        if action == "reject":
            return Command(update={"result": "rejected"}, goto="finish")
        if action not in invoice_actions(state["bill"].get("Status", "")):
            return Command(update={"message": "Choose a valid invoice action."}, goto="approval")
        if action in {"authorise", "submit"} and not self._has_bill_amount(state):
            return Command(update={"message": "A bill needs a positive amount before submission or authorisation."}, goto="details")
        if self.storage.dry_run:
            return Command(update={"result": "preview", "message": "Preview complete."}, goto="finish")
        return Command(update={
            "approved_action": action,
            "evidence_approved": bool(decision.get("accept_evidence") and state["evidence_enabled"] and state["estimate"]),
        }, goto="preflight")

    def preflight(self, state: ReviewState) -> Command[Literal["load", "details", "reconcile"]]:
        live = review_writes.load_bill(state["invoice_id"])
        receipt_file = read_receipt(live)
        receipt_fingerprint = receipt_file.digest if receipt_file else ""
        if (
            review_writes.fingerprint(live) != state["review_fingerprint"]
            or receipt_fingerprint != state["receipt_fingerprint"]
        ):
            return Command(update={"message": "The bill or receipt changed. Review the new proposal."}, goto="load")
        status = invoice_actions(live.get("Status", "")).get(state["approved_action"])
        evidence = state["estimate"] if state["evidence_approved"] else None
        try:
            operations = review_writes.make_operations(live, state["patch"], status, evidence)
        except ValueError as exc:
            return Command(
                update={"approved_action": "", "evidence_approved": False, "message": str(exc)},
                goto="details",
            )
        return Command(update={"operations": operations}, goto="reconcile")

    def stage(self, state: ReviewState) -> dict:
        operations = deepcopy(state["operations"])
        operation = operations[state["operation_index"]]
        if not operation["attempts"]:
            operation["started_at"] = datetime.now(UTC).isoformat()
        operation["attempts"] += 1
        return {"operations": operations, "confirmed_error": False}

    def send(self, state: ReviewState) -> dict:
        if self.interrupted_write:
            self.interrupted_write = False
            return {"message": "Checking the interrupted Xero write."}
        operation = state["operations"][state["operation_index"]]
        try:
            current = review_writes.inspect_write(state["invoice_id"], operation, state["review_fingerprint"])
            if current == "conflict":
                return {"confirmed_error": True, "message": "The Xero record changed before the write."}
            if current == "confirmed":
                return {}
            if operation["attempts"] > 1:
                elapsed = (datetime.now(UTC) - datetime.fromisoformat(operation["started_at"])).total_seconds()
                if not 0 <= elapsed < review_writes.MAX_RETRY_AGE_SECONDS:
                    return {"confirmed_error": True, "message": "The Xero retry window expired."}
            review_writes.send_write(state["invoice_id"], operation)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            known = status < 500 and status not in {408, 409, 425, 429}
            return {"confirmed_error": known, "message": f"Xero returned HTTP {status}."}
        except httpx.RequestError:
            return {"message": "The Xero request was interrupted."}
        except ValueError:
            return {"confirmed_error": True, "message": "Xero did not accept the request."}
        return {}

    def reconcile(self, state: ReviewState) -> Command[Literal["reconcile", "stage", "manual", "finish", "payment_check"]]:
        index = state["operation_index"]
        if index == len(state["operations"]):
            if any(operation["kind"] == "payment" for operation in state["operations"]):
                return Command(update={"result": "completed", "payment_disposition": "verified", "message": ""}, goto="finish")
            if state.get("approved_action") == "authorise":
                return Command(update={"result": "completed", "message": ""}, goto="payment_check")
            return Command(update={"result": "completed", "message": ""}, goto="finish")
        operation = state["operations"][index]
        try:
            outcome = review_writes.inspect_write(state["invoice_id"], operation, state["review_fingerprint"])
        except (httpx.HTTPError, ValueError):
            return Command(update={"message": "Could not verify the write in Xero."}, goto="manual")
        if outcome == "confirmed":
            return Command(update={"operation_index": index + 1, "message": "", "confirmed_error": False}, goto="reconcile")
        if outcome == "absent" and not state["confirmed_error"] and (
            not operation["attempts"] or review_writes.retry_allowed(operation)
        ):
            return Command(goto="stage")
        reason = state["message"] or "The expected change could not be verified."
        return Command(update={"message": reason}, goto="manual")

    def manual(self, state: ReviewState) -> Command[Literal["reconcile", "manual"]]:
        operation = state["operations"][state["operation_index"]]
        answer = _phase("manual", state, operation=operation["kind"])
        return Command(goto="reconcile" if answer["action"] == "retry" else "manual")

    def payment_check(self, state: ReviewState) -> Command[Literal["payment_details", "finish"]]:
        live = review_writes.load_bill(state["invoice_id"])
        bill = review_writes.bill_view(live)
        done = {"bill": bill, "result": "completed", "message": ""}
        balance = _outstanding_balance(live)
        if live.get("Status") == AUTHORISED and balance is None:
            disposition = state.get("payment_disposition", "")
            if disposition not in {"verified", "declined"} and (state.get("payer") == "personal" or state["entry"] == "payment"):
                disposition = "deferred"
            return Command(update={**done, "payment_disposition": disposition,
                                   "message": "Xero did not return a valid outstanding balance. Check the bill."}, goto="finish")
        if live.get("Status") != AUTHORISED or not balance:
            disposition = state.get("payment_disposition", "")
            return Command(update={**done, "payment_disposition": "closed" if disposition == "deferred" else disposition}, goto="finish")
        if state.get("payment_disposition") in {"verified", "declined"} and state["entry"] != "payment":
            return Command(update=done, goto="finish")
        if state.get("payer") != "personal" and state["entry"] != "payment":
            disposition = state.get("payment_disposition", "")
            return Command(update={**done, "payment_disposition": "closed" if disposition == "deferred" else disposition}, goto="finish")
        try:
            review_writes.payment_account(self.config, self.base_currency)
        except ValueError as exc:
            return Command(update={**done, "message": str(exc), "payment_disposition": "deferred"}, goto="finish")
        if not self.storage.dry_run:
            queue.approve(state["invoice_id"])
        prior = state.get("bill", {})
        changed = bool(prior) and not _same_obligation(prior, bill)
        return Command(update={
            "bill": bill, "result": "pending", "message": "", "review_fingerprint": review_writes.fingerprint(live),
            "payment_disposition": "deferred",
            "payment_review_fingerprint": review_writes.payment_fingerprint(live),
            "settlement": {} if changed or state.get("payment_disposition") == "verified" else state.get("settlement", {}),
            "payer_needs_confirmation": bool(state.get("payer_needs_confirmation") or changed),
        }, goto="payment_details")

    def payment_details(self, state: ReviewState) -> Command[Literal["payment_check", "payment_details", "payment_approval", "finish"]]:
        live = review_writes.load_bill(state["invoice_id"])
        balance = _outstanding_balance(live)
        if live.get("Status") == AUTHORISED and balance is None:
            return Command(update={"result": "completed", "bill": review_writes.bill_view(live),
                                   "payment_disposition": "deferred",
                                   "message": "Xero did not return a valid outstanding balance. Check the bill."}, goto="finish")
        if live.get("Status") != AUTHORISED or not balance:
            return Command(update={"result": "completed", "bill": review_writes.bill_view(live),
                                   "payment_disposition": "closed"}, goto="finish")
        if review_writes.payment_fingerprint(live) != state.get("payment_review_fingerprint"):
            return Command(update={"settlement": {}, "payer_needs_confirmation": True}, goto="payment_check")
        choice = _phase(
            "payment_details", state, base_currency=self.base_currency,
            outstanding=str(live["AmountDue"]),
            has_payments=bool(live.get("Payments") or money(live.get("AmountPaid") or 0)),
            confirm_payer=state.get("payer_needs_confirmation", False),
        )
        action = choice["action"]
        if action in {"decline", "defer"}:
            return Command(update={
                "payer": choice.get("payer", state["payer"]),
                "payment_disposition": "declined" if action == "decline" else "deferred",
                "result": "completed",
            }, goto="finish")
        payer = choice.get("payer", state["payer"])
        if payer in {"company", "personal", "unpaid", "unknown"} and payer != self.storage.payer(self.active_thread):
            self.remember_payer(payer)
        if payer != "personal":
            if payer not in {"company", "unpaid", "unknown"}:
                payer = "unknown"
            return Command(update={"payer": payer, "settlement": {}, "result": "completed",
                                   "payment_disposition": "declined"}, goto="finish")
        if state.get("payer_needs_confirmation") and choice.get("confirmed_payer") is not True:
            return Command(update={"payment_disposition": "deferred", "result": "completed",
                                   "message": "Confirm the payer against the changed bill before payment."}, goto="finish")
        settlement = state.get("settlement", {}) if state.get("payer") == "personal" else {}
        try:
            if evidence := choice.get("statement"):
                settlement = statement_settlement(
                    live["CurrencyCode"], evidence["foreign_amount"], self.base_currency,
                    evidence["amount"], evidence["fee"], evidence["date"],
                )
                settlement["remaining_confirmed"] = evidence.get("remaining_confirmed") is True
            account = review_writes.payment_account(self.config, self.base_currency)
            operation = review_writes.make_payment_operation(live, account, settlement)
            if not choice.get("statement") and money(settlement["foreign_amount"]) != money(live["AmountDue"]):
                raise ValueError("Match the exact outstanding charge before recording a partial payment.")
        except (ValueError, KeyError) as exc:
            return Command(update={
                "payer": payer, "settlement": settlement, "message": str(exc),
                "result": "pending",
            }, goto="payment_details")
        return Command(update={
            "payer": payer, "settlement": settlement, "estimate": {}, "message": "",
            "payer_needs_confirmation": False,
            "operations": [operation], "operation_index": 0, "confirmed_error": False,
        }, goto="payment_approval")

    def payment_approval(self, state: ReviewState) -> Command[Literal["payment_details", "reconcile", "finish"]]:
        operation = state["operations"][0]
        decision = _phase("payment_approval", state, payment=operation["body"], payment_account=operation["account"])
        action = decision["action"]
        if action == "edit":
            return Command(goto="payment_details")
        if action != "pay":
            return Command(update={
                "payment_disposition": "declined" if action == "decline" else "deferred",
                "result": "completed",
            }, goto="finish")
        if self.storage.dry_run:
            return Command(update={"result": "preview"}, goto="finish")
        return Command(update={"payment_disposition": "approved_pending"}, goto="reconcile")

    def finish(self, state: ReviewState) -> dict:
        if self.storage.dry_run:
            return {}
        result = state["result"]
        status = state.get("bill", {}).get("Status")
        if result in {"completed", "closed"} and (
            status in {AUTHORISED, PAID} or state.get("approved_action") == "authorise"
        ):
            queue.approve(state["invoice_id"])
        if result in {"rejected", "unavailable"} or (result == "closed" and status in {VOIDED, DELETED}):
            queue.reject(state["invoice_id"])
        return {}

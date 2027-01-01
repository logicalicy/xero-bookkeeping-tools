from copy import deepcopy
from unittest.mock import Mock

import click
import httpx
import pytest
from click.testing import CliRunner
from rich.console import Console

from src import queue, reference_data_loader, review_writes, xero_client
from src.commands import fix_bill, review, run
from src.fix_bills import Receipt
from src.reference_data_loader import ReferenceData
from src.review_graph import Review
from src.review_storage import ReviewStorage
from src.validators.base import ValidationResult


class Xero:
    def __init__(self):
        self.bill = {
            "InvoiceID": "invoice-test", "Status": "DRAFT", "Type": "ACCPAY", "InvoiceNumber": "EXAMPLE-1",
            "Contact": {"ContactID": "supplier-test", "Name": "Synthetic Supply"},
            "Date": "2026-06-15", "UpdatedDateUTC": "2026-06-15T12:00:00", "Total": 100,
            "CurrencyCode": "USD", "CurrencyRate": 1.28, "LineAmountTypes": "Exclusive",
            "LineItems": [{
                "LineItemID": "line-test", "Description": "Software", "AccountCode": "400",
                "TaxType": "REVERSECHARGES", "Quantity": 1, "UnitAmount": 100,
            }],
        }
        self.attachments = {}
        self.history = []
        self.writes = []
        self.fault = None

    def get(self, endpoint, params=None):
        if endpoint.endswith("/History"):
            return {"HistoryRecords": deepcopy(self.history)}
        if endpoint.endswith("/Attachments"):
            return {"Attachments": [{"FileName": name} for name in self.attachments]}
        return {"Invoices": [deepcopy(self.bill)]}

    def get_bytes(self, endpoint):
        name = endpoint.split("/")[-1]
        if name not in self.attachments:
            request = httpx.Request("GET", "https://example.invalid/attachments")
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError("Missing", request=request, response=response)
        return self.attachments[name], "text/csv"

    def _reply(self, stage, key, status="ok"):
        self.writes.append((stage, key))
        if self.fault == stage:
            raise KeyboardInterrupt
        if status == "lost":
            raise httpx.ReadTimeout("Lost response")
        return {}

    def post(self, endpoint, body, *, idempotency_key, params):
        assert endpoint == "Invoices/invoice-test"
        assert params == {"unitdp": 4}
        assert body.get("CurrencyRate") == self.bill.get("CurrencyRate")
        assert "Date" not in body
        self.bill.update(deepcopy(body))
        return self._reply("invoice", idempotency_key)

    def put_bytes(self, endpoint, data, content_type, filename, *, idempotency_key):
        self.attachments[filename] = data
        return self._reply("csv", idempotency_key)

    def put(self, endpoint, body, *, idempotency_key):
        self.history.extend(body["HistoryRecords"])
        return self._reply("history", idempotency_key)


@pytest.fixture
def xero(monkeypatch, tmp_path):
    fake = Xero()
    for method in ("get", "get_bytes", "post", "put_bytes", "put"):
        monkeypatch.setattr(xero_client, method, getattr(fake, method))
    monkeypatch.setenv("BASE_CURRENCY", "GBP")
    monkeypatch.setenv("XERO_TENANT_ID", "tenant-test")
    monkeypatch.setenv("XERO_AUDIT_CHECKPOINT_PATH", str(tmp_path / "review.sqlite3"))
    monkeypatch.setattr(queue, "QUEUE_PATH", tmp_path / "queue.json")
    monkeypatch.setattr(reference_data_loader, "load_reference_data", lambda: ReferenceData(
        accounts={"400": {"Class": "EXPENSE"}},
        tax_rates={
            "No Tax": {"TaxType": "NONE"},
            "Reverse Charge": {"TaxType": "REVERSECHARGES", "CanApplyToExpenses": True},
        },
        suppliers={"supplier-test": {"Name": "Synthetic Supply"}},
    ))
    queue.enqueue(ValidationResult("Bill", "invoice-test", "EXAMPLE-1"))
    return fake


@pytest.mark.parametrize("action", ["skip", "reject", "quit"])
def test_cli_review_leaves_xero_untouched_without_approval(xero, action):
    cli = click.Group()
    review.register(cli, dict)
    result = CliRunner().invoke(cli, ["review"], input=f"{action}\n")

    assert result.exit_code == 0, result.exception
    assert xero.writes == []
    assert bool(queue.list_pending()) == (action != "reject")


@pytest.mark.parametrize(("response", "pending"), [("empty", False), (404, True), (403, True), ("malformed", True)])
def test_review_removes_only_a_confirmed_missing_bill_from_queue(xero, monkeypatch, response, pending):
    def get(endpoint, params=None):
        if response == "empty":
            return {"Invoices": []}
        if response == "malformed":
            return {"unexpected": []}
        request = httpx.Request("GET", "https://example.invalid/bill")
        reply = httpx.Response(response, request=request)
        raise httpx.HTTPStatusError("Bill request failed", request=request, response=reply)

    monkeypatch.setattr(xero_client, "get", get)
    cli = click.Group()
    review.register(cli, dict)

    result = CliRunner().invoke(cli, ["review"])

    assert result.exit_code == int(pending), result.output
    assert bool(queue.list_pending()) == pending
    assert not xero.writes


@pytest.mark.parametrize(("field", "value", "message"), [
    ("Total", "invalid", "A bill needs a positive amount"),
    ("UnitAmount", "90071992547409.93", "Xero's numeric format cannot represent"),
    ("UnitAmount", "1.23456", "Xero supports up to four decimal places"),
])
def test_review_returns_to_details_if_an_amount_cannot_be_written(xero, field, value, message):
    target = xero.bill if field == "Total" else xero.bill["LineItems"][0]
    target[field] = value

    def choose(view, _):
        if view["message"]:
            assert message in view["message"]
            assert view["kind"] == "details"
            return {"action": "quit"}
        return {"action": "continue" if view["kind"] == "details" else "authorise"}

    storage = ReviewStorage(False)
    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "review", False, choose)

    assert result["result"] == "quit"
    assert not xero.writes
    assert queue.list_pending()


def test_review_next_continues_when_the_operator_accepts_the_default(xero, monkeypatch):
    bills = [xero.bill, {**xero.bill, "InvoiceID": "next-invoice"}]
    monkeypatch.setattr(fix_bill, "_draft_bills", lambda *args: bills)
    review_bill = Mock(return_value="completed")
    monkeypatch.setattr(review, "run_review", review_bill)
    cli = click.Group()
    review.register(cli, dict)

    result = CliRunner().invoke(cli, ["review", "--next"], input="\nn\n")

    assert result.exit_code == 0, result.output
    assert [call.args[1] for call in review_bill.call_args_list] == ["invoice-test", "next-invoice"]


@pytest.mark.parametrize("has_bill_issue", [True, False])
def test_run_suggests_missing_supplier_default_without_xero_writes(xero, monkeypatch, has_bill_issue):
    if not has_bill_issue:
        monkeypatch.setattr("src.validators.bills.validate_bills", lambda *_: [])
    monkeypatch.setattr(run, "console", Console(width=120))
    queue.approve("invoice-test")
    queue.clear_approved()
    monkeypatch.setattr(xero_client, "paginate", lambda *args, **kwargs: [xero.bill])
    cli = click.Group()
    run.register(cli, lambda: {
        "supplier_audit": {"enabled": True, "infer_missing_purchases_account": True},
    })
    runner = CliRunner()

    result = runner.invoke(cli, ["run", "--no-ai"])

    assert result.exit_code == 0, result.output
    assert "Supplier Issues" in result.output
    assert "PurchasesDefaultAccountCode" in result.output
    assert "400" in result.output
    assert bool(queue.list_pending()) == has_bill_issue
    assert xero.writes == []
    for option in ("--auto-correct", "--fix-suppliers"):
        assert runner.invoke(cli, ["run", option]).exit_code == 2


@pytest.mark.parametrize(("basis", "matched_total", "effective_rate"), [
    ("receipt", "98", "0.80"), ("invoice", "100", "0.784"), ("skip", "", ""),
])
def test_cli_statement_requires_documented_total_choice(xero, monkeypatch, basis, matched_total, effective_rate):
    monkeypatch.setenv("XERO_AUDIT_ECB_ESTIMATE", "review")
    lookup = Mock(side_effect=AssertionError("No estimate for an ambiguous total."))
    monkeypatch.setattr("src.currency.get_ecb_rate_and_csv", lookup)
    monkeypatch.setattr("src.review_graph.read_receipt", lambda _: Receipt(b"receipt", "text/plain", "receipt-digest"))
    monkeypatch.setattr("src.review_graph.interpret_receipt", lambda *_: {"amount": "98", "currency": "USD"})
    cli = click.Group()
    review.register(cli, dict)
    choices = ["continue", "n", "n", "n", "personal", "y", basis]
    if basis != "skip":
        choices.extend(["78.40", "1", "2026-06-17"])
    choices.append("authorise")

    result = CliRunner().invoke(cli, ["review"], input="\n".join(choices) + "\n")

    assert result.exit_code == 0, result.output
    assert "Receipt total · USD 98 | Invoice total · USD 100" in result.output
    if basis == "skip":
        assert "Payment amount is still unverified." in result.output
    else:
        assert f"Matched {basis} total · USD {matched_total}" in result.output
        assert "GBP 78.40 on 2026-06-17 · separate fee 1" in result.output
        assert f"{effective_rate} GBP per USD" in result.output
    lookup.assert_not_called()
    assert xero.bill["Date"] == "2026-06-15"
    assert xero.bill["CurrencyRate"] == 1.28
    assert [name for name, _ in xero.writes] == ["invoice"]


@pytest.mark.parametrize(("total", "message"), [
    (-100, "A positive documented purchase total is required for an ECB estimate."),
    (0, "A positive documented purchase total is required for an ECB estimate."),
    (100, "The invoice and receipt totals differ."),
])
def test_ecb_requires_a_positive_unambiguous_total(xero, monkeypatch, total, message):
    xero.bill["Total"] = total
    monkeypatch.setenv("XERO_AUDIT_ECB_ESTIMATE", "review")
    lookup = Mock(side_effect=AssertionError("The graph must validate the amount before looking up a rate."))
    monkeypatch.setattr("src.currency.get_ecb_rate_and_csv", lookup)
    if total > 0:
        monkeypatch.setattr("src.review_graph.read_receipt", lambda _: Receipt(b"receipt", "text/plain", "receipt-digest"))
        monkeypatch.setattr("src.review_graph.interpret_receipt", lambda *_: {"amount": "98", "currency": "USD"})

    def answer(view, _):
        if view["message"]:
            assert message in view["message"]
            return {"action": "quit"}
        return {"action": "continue", "payer": "personal", "request_estimate": True}

    storage = ReviewStorage(True)
    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "review", True, answer)

    assert result["result"] == "quit"
    lookup.assert_not_called()
    assert xero.writes == []


@pytest.mark.parametrize("stage", ["invoice", "csv", "history"])
def test_restart_after_remote_write_never_duplicates_it(xero, monkeypatch, stage):
    monkeypatch.setenv("XERO_AUDIT_ECB_ESTIMATE", "review")
    monkeypatch.setattr("src.currency.get_ecb_rate_and_csv", lambda *args: (0.8, "2026-06-15", b"rate,0.8"))
    xero.fault = stage

    def first(view, _):
        if view["kind"] == "details":
            return {"action": "continue", "payer": "personal", "request_estimate": not view["estimate"]}
        return {"action": "authorise", "accept_evidence": True}

    storage = ReviewStorage(False)
    with storage.open() as saver, pytest.raises(KeyboardInterrupt):
        Review({}, storage, saver).run("invoice-test", "review", True, first)
    assert queue.list_pending()

    xero.fault = None
    with storage.open() as saver:
        workflow = Review({}, storage, saver)
        assert workflow.open_invoices() == ["invoice-test"]
        result = workflow.run("invoice-test", "fix", False, Mock(side_effect=AssertionError("Unexpected prompt")))

    assert result["result"] == "completed"
    assert [name for name, _ in xero.writes] == ["invoice", "csv", "history"]
    assert len({key for _, key in xero.writes}) == 3
    assert queue.list_pending() == []
    assert xero.bill["LineItems"][0]["TaxType"] == "REVERSECHARGES"
    assert xero.bill["CurrencyRate"] == 1.28


def test_bill_change_requires_new_approval(xero):
    def decide(view, _):
        if "changed" in view["message"]:
            return {"action": "quit"}
        if view["kind"] == "approval":
            xero.bill["UpdatedDateUTC"] = "2026-06-15T13:00:00"
            return {"action": "authorise"}
        return {"action": "continue"}

    storage = ReviewStorage(False)
    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "review", False, decide)

    assert result["result"] == "quit"
    assert xero.writes == []
    assert queue.list_pending()


def test_dry_run_approval_does_not_persist_or_send(xero, tmp_path):
    def answer(view, _):
        return {"action": "authorise" if view["kind"] == "approval" else "continue"}

    storage = ReviewStorage(True)
    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "review", True, answer)

    assert result["result"] == "preview"
    assert xero.writes == []
    assert queue.list_pending()
    assert not (tmp_path / "review.sqlite3").exists()


def test_same_invoice_has_one_local_writer(xero):
    storage = ReviewStorage(False)
    with (
        storage.open(),
        storage.lock("thread-test"),
        pytest.raises(ValueError, match="active review"),
        storage.lock("thread-test"),
    ):
        pytest.fail("Acquired a second writer")


def test_payer_persists_after_draft_save_and_reopen(xero, tmp_path):
    observed = []
    storage = ReviewStorage(False)

    def save(view, workflow):
        if view["kind"] == "details":
            workflow.remember_payer("personal")
            return {"action": "continue", "payer": "personal"}
        return {"action": "fix"}

    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "review", False, save)
    assert result["result"] == "completed"
    assert xero.bill["Status"] == "DRAFT"
    assert queue.list_pending()

    def reopen(view, _):
        observed.append(view["payer"])
        return {"action": "quit"}

    with storage.open() as saver:
        Review({}, storage, saver).run("invoice-test", "fix", False, reopen)
    assert observed == ["personal"]
    assert (tmp_path / "review.sqlite3").is_file()


@pytest.mark.parametrize(("status", "action", "expected"), [
    ("DRAFT", "submit", "SUBMITTED"), ("SUBMITTED", "fix", "DRAFT"),
    ("SUBMITTED", "submit", "SUBMITTED"), ("SUBMITTED", "authorise", "AUTHORISED"),
])
def test_review_status_actions_are_independent_of_entry(xero, status, action, expected):
    xero.bill["Status"] = status
    storage = ReviewStorage(False)

    def decide(view, _):
        return {"action": action} if view["kind"] == "approval" else {"action": "continue", "payer": "company"}

    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "fix", False, decide)
    assert result["result"] == "completed"
    assert xero.bill["Status"] == expected
    assert bool(queue.list_pending()) == (expected != "AUTHORISED")


def test_payer_survives_interrupted_cli_evidence_prompt(xero):
    storage = ReviewStorage(False)

    def first(view, workflow):
        workflow.remember_payer("personal")
        raise KeyboardInterrupt

    with storage.open() as saver, pytest.raises(KeyboardInterrupt):
        Review({}, storage, saver).run("invoice-test", "review", False, first)

    def resume(view, _):
        assert view["payer"] == "personal"
        return {"action": "quit"}

    with storage.open() as saver:
        Review({}, storage, saver).run("invoice-test", "fix", False, resume)
    assert not xero.writes


@pytest.mark.parametrize("crash", [False, True])
def test_personal_payment_is_verified_and_recovered_without_duplicate(xero, monkeypatch, crash):
    xero.bill["AmountDue"] = 100
    payments = {}
    config = {"director_loan": {"account_code": "900"}}
    account = {"AccountID": "account-test", "Code": "900", "Status": "ACTIVE",
               "Type": "CURRLIAB", "EnablePaymentsToAccount": True}
    original_get = xero.get
    original_put = xero.put

    def get(endpoint, params=None):
        if endpoint == "Organisation":
            return {"Organisations": [{"BaseCurrency": "GBP"}]}
        if endpoint == "Accounts":
            return {"Accounts": [account]}
        if endpoint.startswith("Payments/"):
            return {"Payments": [payments[endpoint.split("/")[-1]]]}
        return original_get(endpoint, params)

    def put(endpoint, body, *, idempotency_key):
        if endpoint != "Payments":
            return original_put(endpoint, body, idempotency_key=idempotency_key)
        assert body["Amount"] == 100
        assert body["BankAmount"] == 78.4
        assert body["Date"] == "2026-06-17"
        assert body["Account"] == {"AccountID": "account-test"}
        assert "CurrencyRate" not in body
        payments["payment-test"] = {**body, "PaymentID": "payment-test", "Status": "AUTHORISED",
                                     "Account": {"AccountID": "account-test", "Code": "900"}}
        xero.bill.update({"AmountDue": 0, "AmountPaid": 100, "Status": "PAID",
                          "Payments": [{"PaymentID": "payment-test"}]})
        xero.writes.append(("payment", idempotency_key))
        if crash:
            raise KeyboardInterrupt
        return {"Payments": [payments["payment-test"]]}

    monkeypatch.setattr(xero_client, "get", get)
    monkeypatch.setattr(xero_client, "put", put)
    storage = ReviewStorage(False)
    views = []

    def decide(view, _):
        views.append(view["kind"])
        if view["kind"] == "details":
            return {"action": "continue", "payer": "personal", "statement": {
                "amount": "78.40", "date": "2026-06-17", "fee": "1",
            }}
        if view["kind"] == "approval":
            return {"action": "authorise"}
        if view["kind"] == "payment_details":
            return {"action": "use-evidence", "payer": "personal"}
        return {"action": "pay"}

    if crash:
        with storage.open() as saver, pytest.raises(KeyboardInterrupt):
            Review(config, storage, saver).run("invoice-test", "review", False, decide)
        with storage.open() as saver:
            result = Review(config, storage, saver).run("invoice-test", "payment", False, Mock(
                side_effect=AssertionError("Unexpected second payment prompt"),
            ))
    else:
        with storage.open() as saver:
            result = Review(config, storage, saver).run("invoice-test", "review", False, decide)
    assert result["payment_disposition"] == "verified"
    assert [kind for kind, _ in xero.writes] == ["invoice", "payment"]
    assert views == ["details", "approval", "payment_details", "payment_approval"]
    assert not queue.list_pending()


def test_payment_proposal_rejects_estimate_and_overpayment(xero):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 80})
    account = {"Code": "900", "AccountID": "account-test", "CurrencyCode": "GBP"}
    with pytest.raises(ValueError, match="actual personal statement"):
        review_writes.make_payment_operation(xero.bill, account, {"source": "estimate"})
    with pytest.raises(ValueError, match="exceeds"):
        review_writes.make_payment_operation(xero.bill, account, {
            "source": "statement", "invoice_currency": "USD", "base_currency": "GBP",
            "foreign_amount": "100", "posted_amount": "80", "posted_date": "2026-06-17",
        })


@pytest.mark.parametrize(("payer", "action", "offered"), [
    ("company", "defer", False), ("unpaid", "defer", False), ("unknown", "defer", False),
    ("personal", "decline", True), ("personal", "defer", True),
])
def test_personal_payment_followup_and_disposition(xero, monkeypatch, payer, action, offered):
    xero.bill["CurrencyCode"] = "GBP"
    xero.bill["AmountDue"] = 100
    config = {"director_loan": {"account_code": "900"}}
    monkeypatch.setattr(review_writes, "payment_account", lambda *_: {
        "AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP",
    })
    storage = ReviewStorage(False)
    prompts = []

    def decide(view, _):
        prompts.append(view["kind"])
        if view["kind"] == "details":
            return {"action": "continue", "payer": payer}
        if view["kind"] == "approval":
            return {"action": "authorise"}
        return {"action": action}

    with storage.open() as saver:
        workflow = Review(config, storage, saver)
        outcome = workflow.run("invoice-test", "review", False, decide)
        assert ("payment_details" in prompts) == offered
        assert ("invoice-test" in workflow.open_invoices()) == (offered and action == "defer")
        if offered:
            assert outcome["payment_disposition"] == ("declined" if action == "decline" else "deferred")
    assert [kind for kind, _ in xero.writes] == ["invoice"]
    if offered and action == "decline":
        with storage.open() as saver:
            Review(config, storage, saver).run("invoice-test", "fix", False, Mock(
                side_effect=AssertionError("Declined payment was offered again"),
            ))


def test_payment_preflight_detects_external_payment(xero, monkeypatch):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 100})
    account = {"AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP"}
    operation = review_writes.make_payment_operation(xero.bill, account, {
        "source": "statement", "invoice_currency": "USD", "base_currency": "GBP",
        "foreign_amount": "50", "posted_amount": "40", "posted_date": "2026-06-17",
    })
    xero.bill.update({"AmountDue": 50, "Payments": [{"PaymentID": "external"}]})
    get = xero.get

    def read(endpoint, params=None):
        if endpoint == "Payments/external":
            return {"Payments": [{"PaymentID": "external", "Status": "AUTHORISED", "Date": "2026-06-17",
                                  "Account": {"AccountID": "account-test"}, "Amount": 50, "BankAmount": 40}]}
        return get(endpoint, params)

    monkeypatch.setattr(xero_client, "get", read)
    assert review_writes.inspect_payment("invoice-test", operation) == "conflict"
    assert not xero.writes


def test_positive_patch_defaults_missing_quantity_to_one():
    assert Review._has_bill_amount(None, {
        "bill": {"Total": 0, "LineItems": [{"UnitAmount": 0}]},
        "patch": {"LineItems": [{"UnitAmount": 20}]},
    })
    assert not Review._has_bill_amount(None, {
        "bill": {"Total": 0, "LineItems": [{"UnitAmount": 0, "Quantity": None}]},
        "patch": {"LineItems": [{"UnitAmount": 20}]},
    })


def test_missing_contact_does_not_confirm_same_obligation():
    from src.review_graph import _same_obligation

    bill = {"Contact": {}, "CurrencyCode": "GBP", "Date": "2026-06-15", "Total": 10}
    assert not _same_obligation(bill, bill)


@pytest.mark.parametrize("balance", [None, "invalid"])
def test_unverified_outstanding_balance_defers_followup(xero, balance):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": balance})
    storage = ReviewStorage(False)
    with storage.open() as saver:
        workflow = Review({}, storage, saver)
        outcome = workflow.run("invoice-test", "payment", False, Mock(side_effect=AssertionError("Unexpected prompt")))
        assert outcome["payment_disposition"] == "deferred"
        assert "invoice-test" in workflow.open_invoices()
        assert "outstanding balance" in outcome["message"]
    assert not xero.writes


def test_resuming_payment_with_missing_balance_defers(xero, monkeypatch):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 100})
    monkeypatch.setattr(review_writes, "payment_account", lambda *_: {
        "AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP",
    })
    storage = ReviewStorage(False)
    with storage.open() as saver:
        Review({}, storage, saver).run("invoice-test", "payment", False, lambda *_: {"action": "quit"})
    xero.bill.pop("AmountDue")
    with storage.open() as saver:
        outcome = Review({}, storage, saver).run("invoice-test", "payment", False, Mock(
            side_effect=AssertionError("Unexpected prompt"),
        ))
        assert outcome["payment_disposition"] == "deferred"
    assert not xero.writes


@pytest.mark.parametrize(("currency", "missing", "outcome"), [
    ("GBP", "BankAmount", "confirmed"), ("USD", "BankAmount", "conflict"),
    ("GBP", "AmountPaid", "conflict"), ("GBP", "AmountDue", "conflict"),
])
def test_payment_readback_handles_absent_amount_fields(xero, monkeypatch, currency, missing, outcome):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 100, "CurrencyCode": currency})
    account = {"AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP"}
    operation = review_writes.make_payment_operation(xero.bill, account, {
        "source": "statement", "invoice_currency": currency, "base_currency": "GBP",
        "foreign_amount": "100", "posted_amount": "100" if currency == "GBP" else "80",
        "posted_date": "2026-06-17",
    })
    payment = {**operation["body"], "PaymentID": "payment-test", "Status": "AUTHORISED",
               "BankAmount": operation["body"].get("BankAmount", 100)}
    xero.bill.update({"AmountDue": 0, "AmountPaid": 100, "Status": "PAID",
                      "Payments": [{"PaymentID": "payment-test"}]})
    if missing == "BankAmount":
        payment.pop(missing)
    else:
        xero.bill.pop(missing)
    original_get = xero.get
    monkeypatch.setattr(xero_client, "get", lambda endpoint, params=None: (
        {"Payments": [payment]} if endpoint == "Payments/payment-test" else original_get(endpoint, params)
    ))
    assert review_writes.inspect_payment("invoice-test", operation) == outcome


def test_unreadable_existing_payment_amount_requires_reconciliation(xero, monkeypatch):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 50, "AmountPaid": 50,
                      "Payments": [{"PaymentID": "prior-payment"}]})
    account = {"AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP"}
    operation = review_writes.make_payment_operation(xero.bill, account, {
        "source": "statement", "invoice_currency": "USD", "base_currency": "GBP",
        "foreign_amount": "50", "posted_amount": "40", "posted_date": "2026-06-17",
        "remaining_confirmed": True,
    })
    previous = {"PaymentID": "prior-payment", "Status": "AUTHORISED", "Date": "2026-06-17",
                "Account": {"AccountID": "account-test"}, "Amount": None}
    original_get = xero.get
    monkeypatch.setattr(xero_client, "get", lambda endpoint, params=None: (
        {"Payments": [previous]} if endpoint == "Payments/prior-payment" else original_get(endpoint, params)
    ))
    assert review_writes.inspect_payment("invoice-test", operation) == "conflict"


def test_fx_payment_without_approved_bank_amount_cannot_be_confirmed(xero, monkeypatch):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 100})
    account = {"AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP"}
    operation = review_writes.make_payment_operation(xero.bill, account, {
        "source": "statement", "invoice_currency": "USD", "base_currency": "GBP",
        "foreign_amount": "100", "posted_amount": "80", "posted_date": "2026-06-17",
    })
    operation["body"].pop("BankAmount")
    payment = {**operation["body"], "PaymentID": "payment-test", "Status": "AUTHORISED"}
    xero.bill.update({"AmountDue": 0, "AmountPaid": 100, "Status": "PAID",
                      "Payments": [{"PaymentID": "payment-test"}]})
    original_get = xero.get
    monkeypatch.setattr(xero_client, "get", lambda endpoint, params=None: (
        {"Payments": [payment]} if endpoint == "Payments/payment-test" else original_get(endpoint, params)
    ))
    assert review_writes.inspect_payment("invoice-test", operation) == "conflict"


def test_declining_payer_change_defers_payment(monkeypatch):
    monkeypatch.setattr(click, "confirm", lambda *args, **kwargs: False)
    view = {"kind": "payment_details", "bill": {"InvoiceID": "invoice-test", "Status": "AUTHORISED",
            "Contact": {}, "Total": 100, "CurrencyCode": "GBP"}, "payer": "company", "message": "",
            "settlement": {}, "estimate": {}}
    assert review.respond(view, Mock()) == {"action": "defer", "payer": "company"}


def test_payment_preview_does_not_claim_saved_followup(capsys):
    workflow = Mock()
    workflow.run.return_value = {"result": "preview", "payment_disposition": "deferred", "payer": "personal"}
    assert review.run_review(workflow, "invoice-test", "payment", False) == "preview"
    assert "saved for later" not in capsys.readouterr().out


def test_completed_dry_run_returns_preview(capsys):
    workflow = Mock()
    workflow.storage.dry_run = True
    workflow.run.return_value = {"result": "completed", "payment_disposition": "deferred", "payer": "personal"}
    assert review.run_review(workflow, "invoice-test", "payment", False) == "preview"
    assert "preview complete" in capsys.readouterr().out


def test_review_payer_database_waits_for_other_invoice_writes(xero):
    storage = ReviewStorage(False)
    with storage.open():
        assert storage._connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert storage._connection.execute("PRAGMA busy_timeout").fetchone()[0] >= 30_000


def test_review_storage_rejects_unavailable_wal(xero, monkeypatch):
    import sqlite3

    original_connect = sqlite3.connect

    def connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        proxy = Mock(wraps=connection)
        proxy.execute.side_effect = lambda sql, *params: (
            Mock(fetchone=lambda: ("delete",)) if sql == "PRAGMA journal_mode=WAL" else connection.execute(sql, *params)
        )
        return proxy

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(ValueError, match="WAL"), ReviewStorage(False).open():
        pytest.fail("Opened a database without WAL")


def test_verified_partial_payment_can_be_followed_by_explicit_new_payment(xero, monkeypatch):
    xero.bill.update({"Status": "AUTHORISED", "AmountDue": 50})
    monkeypatch.setattr(review_writes, "payment_account", lambda *_: {
        "AccountID": "account-test", "Code": "900", "CurrencyCode": "GBP",
    })
    storage = ReviewStorage(True)
    with storage.open() as saver:
        workflow = Review({}, storage, saver)
        state = {"invoice_id": "invoice-test", "entry": "review", "payer": "personal",
                 "payment_disposition": "verified", "settlement": {"posted_amount": "40"}}
        assert workflow.payment_check(state).goto == "finish"
        explicit = workflow.payment_check({**state, "entry": "payment"})
        assert explicit.goto == "payment_details"
        assert explicit.update["settlement"] == {}


def test_interrupted_edit_resumes_with_saved_proposal(xero, monkeypatch):
    calls = Mock(return_value={"Reference": "new text"})
    monkeypatch.setattr("src.review_graph.edit_proposal", calls)
    storage = ReviewStorage(False)
    decisions = iter([{"action": "edit", "instruction": "Set reference"}, {"action": "quit"}])
    with storage.open() as saver:
        Review({}, storage, saver).run("invoice-test", "review", False, lambda *_: next(decisions))

    observed = []

    def check(view, _):
        observed.append(view["patch"])
        return {"action": "quit"}

    with storage.open() as saver:
        Review({}, storage, saver).run("invoice-test", "review", False, check)

    assert observed == [{"Reference": "new text"}]
    calls.assert_called_once()
    assert xero.writes == []


@pytest.mark.parametrize("allow_retry", [True, False])
def test_unconfirmed_write_retries_only_a_current_key(xero, monkeypatch, allow_retry):
    attempts = []

    def lose_first_response(endpoint, body, *, idempotency_key, params):
        attempts.append(idempotency_key)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("Interrupted before applying")
        return xero.post(endpoint, body, idempotency_key=idempotency_key, params=params)

    if not allow_retry:
        original = review_writes.retry_allowed

        def expired(operation):
            from datetime import datetime, timedelta

            time = datetime.fromisoformat(operation["started_at"]) + timedelta(minutes=7)
            return original(operation, time)

        monkeypatch.setattr(review_writes, "retry_allowed", expired)
    monkeypatch.setattr(xero_client, "post", lose_first_response)

    def answer(view, _):
        if view["kind"] == "manual":
            return {"action": "quit"}
        return {"action": "authorise" if view["kind"] == "approval" else "continue"}

    storage = ReviewStorage(False)
    with storage.open() as saver:
        result = Review({}, storage, saver).run("invoice-test", "review", False, answer)

    assert result["result"] == ("completed" if allow_retry else "quit")
    assert len(attempts) == (2 if allow_retry else 1)
    assert len(set(attempts)) == 1
    assert len(xero.writes) == (1 if allow_retry else 0)


def test_review_reads_base_currency_from_connected_organisation(xero, monkeypatch):
    monkeypatch.delenv("BASE_CURRENCY", raising=False)
    get = Mock(return_value={"Organisations": [{"BaseCurrency": "NZD"}]})
    monkeypatch.setattr(xero_client, "get", get)
    storage = ReviewStorage(True)

    with storage.open() as saver:
        actual = Review({}, storage, saver).base_currency

    assert actual == "NZD"
    get.assert_called_once_with("Organisation")

import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import click
import httpx
import pytest
from click.testing import CliRunner

from audit import cli
from src.commands import sales
from src.review_storage import ReviewStorage
from src.sales import inputs, workflows, xero_drafts
from src.sales.journals import build_monthly_draft, build_payout_fee_draft
from src.sales.models import Activity, SalesMonth, SalesSettings
from src.sales.provider_contracts import ProviderRegistration
from src.sales.providers import PROVIDERS
from src.sales.providers.polar import Polar
from src.sales.xero_drafts import save_draft

PAYOUT = b"""Date,Payout ID,Transaction ID,Description,Currency,Amount,Payout Total,Account Currency,Account Payout Total
2025-01-12T12:00:00Z,batch-one,sale-one,Example app,USD,120.00,100.00,GBP,80.00
2025-01-12T12:00:00Z,batch-one,sale-one,Polar fee,USD,-15.00,100.00,GBP,80.00
2025-02-03T12:00:00Z,batch-one,fee-one,Payment processor fee (payout),USD,-5.00,100.00,GBP,80.00
"""


@pytest.fixture(autouse=True)
def isolate_sales_checkpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("XERO_AUDIT_CHECKPOINT_BACKEND", "sqlite")
    monkeypatch.setenv("XERO_AUDIT_CHECKPOINT_PATH", str(tmp_path / ".audit-state" / "checkpoints.sqlite3"))


def printed_review_id(output: str) -> str:
    match = re.search(r"Sales review (sales-[0-9a-f]{32})", output)
    assert match, output
    return match.group(1)


@pytest.fixture
def settings():
    return SalesSettings(
        xero_organisation_id="example-organisation",
        base_currency="GBP",
        timezone="Europe/London",
        sales_account="200",
        clearing_account="620",
        fees_account="440",
        sales_tax_type="OUTPUT",
        sales_fee_tax_type="NONE",
        payout_fee_tax_type="NONE",
        fee_treatment="expense",
        fx_method="ecb",
        show_on_cash_basis=False,
    )


def fail_on_rate_lookup(*args):
    pytest.fail(f"Unexpected exchange rate lookup: {args}")


def lookup_payout_rate(currency, base, day):
    assert (currency, base, day) == ("USD", "GBP", date(2025, 2, 3))
    return Decimal("0.8"), "2025-02-03"


def test_sales_month_represents_an_inclusive_leap_month():
    month = SalesMonth.parse("2024-02")

    assert (month.first_day, month.last_day) == (date(2024, 2, 1), date(2024, 2, 29))
    assert date(2024, 2, 29) in month
    assert date(2024, 3, 1) not in month


def test_settings_report_overlapping_accounts(settings, monkeypatch, tmp_path):
    local = tmp_path / ".local"
    local.mkdir()
    overlapping = replace(settings, clearing_account=settings.sales_account)
    (local / "sales.json").write_text(json.dumps(asdict(overlapping)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)

    with pytest.raises(ValueError, match=r"^Sales, fees and clearing need separate Xero accounts\.$"):
        inputs.load_settings(required=True)


@pytest.mark.parametrize("optimise", [False, True], ids=["normal", "optimised"])
@pytest.mark.parametrize("check", ["invalid-settings", "unbalanced-draft", "invalid-rate"])
def test_validation_raises_value_error_before_xero(settings, tmp_path, optimise, check):
    local = tmp_path / ".local"
    local.mkdir()
    (local / "sales.json").write_text(
        json.dumps(asdict(replace(settings, timezone="Unknown/Zone"))), encoding="utf-8",
    )
    script = """
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from src.sales import inputs, workflows, xero_drafts
from src.sales.journals import build_monthly_draft
from src.sales.models import Activity, Draft, Line, SalesMonth, SalesSettings

check, local, settings_json = sys.argv[1:]
inputs.LOCAL = Path(local)
settings = SalesSettings(**json.loads(settings_json))

def unexpected_call(*args, **kwargs):
    raise RuntimeError("Validation reached Xero")

for method in ("get", "put", "put_bytes"):
    setattr(xero_drafts.xero_client, method, unexpected_call)

try:
    if check == "invalid-settings":
        workflows.prepare_month("polar", unexpected_call, "2025-02", wants_draft=True)
    elif check == "invalid-rate":
        row = Activity("sale", "order", "sale", date(2025, 2, 1), Decimal(1), "USD", Decimal(0), Decimal(0), "USD")
        build_monthly_draft(
            "polar", "example", SalesMonth.parse("2025-02"), [row], settings, lambda *args: ("NaN", "2025-02-01"),
        )
    else:
        draft = Draft("test", date(2025, 2, 28), (
            Line("200", Decimal("10"), "OUTPUT", "Sales"),
            Line("620", Decimal("-9"), "NONE", "Clearing"),
        ), ())
        xero_drafts.save_draft(draft, settings)
except ValueError as error:
    print(error)
else:
    raise RuntimeError("Validation accepted invalid input")
"""
    command = [sys.executable] + (["-O"] if optimise else [])
    result = subprocess.run(
        [*command, "-c", script, check, str(local), json.dumps(asdict(settings))],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    expected = {
        "invalid-settings": "Choose a valid IANA timezone in .local/sales.json.",
        "unbalanced-draft": "The journal needs at least two non-zero lines that balance.",
        "invalid-rate": "The exchange rate for USD to GBP on 2025-02-01 must be finite and positive.",
    }
    assert result.stdout.strip() == expected[check]


def test_settings_report_first_invalid_value(settings, monkeypatch, tmp_path):
    local = tmp_path / ".local"
    local.mkdir()
    invalid = replace(settings, show_on_cash_basis="false", fee_treatment="other", timezone="Unknown/Zone")
    (local / "sales.json").write_text(json.dumps(asdict(invalid)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)

    with pytest.raises(ValueError, match=r"^Set show_on_cash_basis to true or false\.$"):
        inputs.load_settings(required=True)


def test_payout_csv_rejects_a_symbolic_link(monkeypatch, tmp_path):
    local = tmp_path / ".local"
    inbox = local / "imports" / "polar" / "payouts"
    inbox.mkdir(parents=True)
    source = tmp_path / "payout.csv"
    source.write_bytes(PAYOUT)
    (inbox / "payout.csv").symlink_to(source)
    monkeypatch.setattr(inputs, "LOCAL", local)

    with pytest.raises(ValueError, match="regular file inside"):
        inputs.read_payout_csv("polar", inbox / "payout.csv")


@pytest.mark.parametrize(
    "failure, message",
    [
        ("xero_http", "Xero returned HTTP 503"),
        ("xero_response", "Unexpected Xero response"),
        ("ecb_http", "ECB returned HTTP 503"),
    ],
)
def test_payout_error_names_the_service_that_failed(settings, monkeypatch, tmp_path, failure, message):
    local = tmp_path / ".local"
    inbox = local / "imports" / "polar" / "payouts"
    inbox.mkdir(parents=True)
    (inbox / "payout.csv").write_bytes(PAYOUT.replace(b"2025-02-03", b"2025-02-05"))
    (local / "sales.json").write_text(json.dumps(asdict(settings)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setenv("POLAR_ORGANIZATION_ID", "example-account")
    request = httpx.Request("GET", "https://example.invalid/private-request")
    response = httpx.Response(503, request=request)

    def fetch_rate(*args):
        if failure == "ecb_http":
            response.raise_for_status()
        return 0.8, "2025-02-05", b""

    def read_xero(*args):
        if failure == "xero_response":
            return {}
        if failure == "ecb_http":
            pytest.fail("The exchange-rate failure should stop before Xero is contacted")
        response.raise_for_status()
        return None

    monkeypatch.setattr(workflows, "get_ecb_rate_and_csv", fetch_rate)
    monkeypatch.setattr(xero_drafts.xero_client, "get", read_xero)
    args = ["sales", "payout", "--provider", "polar", "--file", "payout.csv", "--status", "pending", "--draft"]
    workflows._fetch_ecb_rate.cache_clear()
    try:
        result = CliRunner().invoke(cli, args, input="y\n")
    finally:
        workflows._fetch_ecb_rate.cache_clear()

    assert result.exit_code == 1, result.output
    assert f"Error: {message}" in result.output
    assert "private-request" not in result.output


def test_monthly_provider_http_error_names_the_payment_provider(httpx_mock, monkeypatch, tmp_path):
    monkeypatch.setattr(inputs, "LOCAL", tmp_path / ".local")
    monkeypatch.setenv("POLAR_ORGANIZATION_ID", "example-account")
    monkeypatch.setenv("POLAR_ACCESS_TOKEN", "example-token")
    httpx_mock.add_response(url=f"{Polar.API}/organizations/example-account", status_code=503)

    args = ["sales", "month", "--provider", "polar", "--month", "2025-02"]
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 1, result.output
    assert "Error: The payment provider returned HTTP 503" in result.output


def test_registered_monthly_only_provider_can_preview_and_draft(settings, monkeypatch, tmp_path):
    issues = []
    reads = []
    storage_steps = []
    open_storage = ReviewStorage.open
    lock_review = ReviewStorage.lock

    @contextmanager
    def track_open(storage):
        with open_storage(storage) as saver:
            storage_steps.append("open")
            yield saver
        storage_steps.append("close")

    @contextmanager
    def track_lock(storage, review_id):
        with lock_review(storage, review_id):
            storage_steps.append("lock")
            yield
        storage_steps.append("unlock")

    monkeypatch.setattr(ReviewStorage, "open", track_open)
    monkeypatch.setattr(ReviewStorage, "lock", track_lock)

    class Sample:
        account_id = "sample-account"

        @classmethod
        def from_environment(cls):
            assert os.environ["BOOKS_READ_KEY"] == "sample-key"
            return cls()

        def read_activity(self, month, timezone):
            reads.append(month)
            assert (month, timezone) == (SalesMonth.parse("2025-02"), "Europe/London")
            return [
                Activity("sample-one", "sample-order", "sale", date(2025, 2, 2),
                         Decimal("12.50"), "GBP", Decimal("2.50"), Decimal("0.75"), "GBP"),
                Activity("sample-two", "sample-order", "refund", date(2025, 2, 3),
                         Decimal("-2.00"), "GBP", Decimal("-0.40"), Decimal("0"), "GBP"),
            ], issues

    local = tmp_path / ".local"
    local.mkdir()
    (local / "sales.json").write_text(json.dumps(asdict(settings)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setenv("BOOKS_READ_KEY", "sample-key")
    saved = []

    def save(draft, config, note=None, *, unscoped_reference=None):
        saved.append(draft)
        assert config == settings
        assert note is unscoped_reference is None
        return "sample-draft"

    monkeypatch.setattr(xero_drafts, "save_draft", save)
    for method in ("get", "put", "put_bytes"):
        monkeypatch.setattr(xero_drafts.xero_client, method, lambda *args, **kwargs: pytest.fail("Unexpected Xero call"))
    group = click.Group()
    sales.register(group, None, providers={**PROVIDERS, "sample": ProviderRegistration(Sample.from_environment)})
    runner = CliRunner()
    args = ["sales", "month", "--provider", "sample", "--month", "2025-02"]

    preview = runner.invoke(group, args)
    assert preview.exit_code == 0, preview.output
    assert not (tmp_path / ".audit-state").exists()
    assert preview.output.splitlines() == [
        "GBP sales 12.50, refunds 2.00, customer tax 2.10",
        "GBP sales fees 0.75",
        "Monthly change in clearing: GBP 9.75",
    ]
    declined = runner.invoke(group, args + ["--draft"], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert declined.output.count("Create or resume this draft") == 1
    assert saved == []
    assert storage_steps == ["lock", "open", "close", "unlock"]

    paused = runner.invoke(group, args + ["--draft"], input="pause\n")
    assert paused.exit_code == 0, paused.output
    review_id = printed_review_id(paused.output)
    assert f"sales resume {review_id}" in paused.output
    assert saved == []
    reads_before_resume = len(reads)

    confirmed = runner.invoke(group, ["sales", "resume", review_id], input="y\n")
    assert confirmed.exit_code == 0, confirmed.output
    assert "Xero draft sample-draft" in confirmed.output
    assert len(reads) == reads_before_resume
    draft, = saved
    assert draft.reference == "Sample sales 2025-02 [d59ade7394b4d0ab0b0d93231594a85f]"
    assert sha256(draft.evidence[0].contents).hexdigest() == (
        "bc0fd57729e88d0a12b3d2d2a4b156a3f076ce756c6f6e5a3ccf2fdb051f11d4"
    )

    payout = runner.invoke(group, ["sales", "payout", "--provider", "sample", "--file", "payout.csv"])
    assert payout.exit_code == 2, payout.output
    assert "Invalid value for '--provider'" in payout.output

    issues.append("Sample activity needs review.")
    blocked = runner.invoke(group, args + ["--draft"], input="y\n")
    assert blocked.exit_code == 1
    assert blocked.output.splitlines() == [
        "GBP sales 12.50, refunds 2.00, customer tax 2.10",
        "GBP sales fees 0.75",
        "Review: Sample activity needs review.",
        "Error: Resolve the flagged activity in your accounting review before drafting this month.",
    ]
    assert saved == [draft]


@pytest.mark.parametrize("failure", ["before-journal", "journal-reply"])
def test_sales_resumes_an_approved_payout_after_an_interruption(settings, monkeypatch, tmp_path, failure):
    local = tmp_path / ".local"
    inbox = local / "imports/polar/payouts"
    inbox.mkdir(parents=True)
    csv = inbox / "payout.csv"
    csv.write_bytes(PAYOUT)
    (local / "sales.json").write_text(json.dumps(asdict(settings)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setenv("POLAR_ORGANIZATION_ID", "example-account")
    monkeypatch.setattr(workflows, "_fetch_ecb_rate", lookup_payout_rate)
    journals, files, notes = [], {}, []
    organisation_id = settings.xero_organisation_id
    interrupt_once = failure == "before-journal"

    def get(path, params=None):
        nonlocal interrupt_once
        if path == "Organisation":
            if interrupt_once:
                interrupt_once = False
                raise httpx.ReadError("lost connection before journal creation")
            return {"Organisations": [{"OrganisationID": organisation_id, "BaseCurrency": "GBP"}]}
        if path == "Accounts":
            return {"Accounts": [
                {"Code": "440", "Status": "ACTIVE", "Class": "EXPENSE"},
                {"Code": "620", "Status": "ACTIVE", "Type": "CURRENT"},
            ]}
        if path == "TaxRates":
            return {"TaxRates": [{
                "TaxType": "NONE", "Status": "ACTIVE", "CanApplyToExpenses": True, "CanApplyToAssets": True,
            }]}
        if path == "ManualJournals":
            return {"ManualJournals": [row for row in journals if row["Narration"] in params["where"]]}
        if path == "ManualJournals/example-draft/Attachments":
            return {"Attachments": [{"FileName": name} for name in files]}
        if path == "ManualJournals/example-draft/History":
            return {"HistoryRecords": notes}
        pytest.fail(f"Unexpected read: {path}")

    def put(path, payload, *, idempotency_key):
        if path == "ManualJournals":
            assert not journals
            journals.append(dict(payload["ManualJournals"][0], ManualJournalID="example-draft"))
            if failure == "journal-reply":
                raise httpx.ReadError("lost reply after journal creation")
            return {"ManualJournals": journals}
        assert path == "ManualJournals/example-draft/History"
        notes.extend(payload["HistoryRecords"])
        return {"HistoryRecords": notes}

    def upload(path, content, mime, filename):
        assert filename not in files
        files[filename] = content
        return {"Attachments": [{"FileName": filename}]}

    for method, implementation in (("get", get), ("put", put), ("put_bytes", upload)):
        monkeypatch.setattr(xero_drafts.xero_client, method, implementation)
    runner = CliRunner()
    command = ["sales", "payout", "--provider", "polar", "--file", "payout.csv", "--status", "succeeded", "--draft"]
    interrupted = runner.invoke(cli, command, input="y\n")
    assert interrupted.exit_code == 1, interrupted.output
    assert "The Xero request failed" in interrupted.output
    review_id = printed_review_id(interrupted.output)
    csv.unlink()
    (local / "sales.json").unlink()
    monkeypatch.setattr(workflows, "_fetch_ecb_rate", fail_on_rate_lookup)

    organisation_id = "different-organisation"
    refused = runner.invoke(cli, ["sales", "resume", review_id])
    assert refused.exit_code == 1, refused.output
    assert not files and not notes
    organisation_id = settings.xero_organisation_id

    resumed = runner.invoke(cli, ["sales", "resume", review_id])
    assert resumed.exit_code == 0, resumed.output
    assert "Xero draft example-draft" in resumed.output
    assert len(journals) == 1
    assert journals[0]["Status"] == "DRAFT"
    assert len(notes) == 1
    assert PAYOUT in files.values()

    monkeypatch.setattr(xero_drafts.xero_client, "get", lambda *args: pytest.fail("Unexpected Xero read"))
    completed = runner.invoke(cli, ["sales", "resume", review_id])
    assert completed.exit_code == 0, completed.output
    assert "Xero draft example-draft" in completed.output


@pytest.mark.parametrize(
    "contents, message",
    [
        (PAYOUT, None),
        (b"\xef\xbb\xbf" + PAYOUT, None),
        (PAYOUT.replace(b"GBP,80.00", b"GBP,80", 1), None),
        (PAYOUT.replace(b"-5.00", b"-6.00"), "do not add up"),
        (PAYOUT.replace(b"batch-one,fee-one", b"batch-two,fee-one"), "one payout"),
        (PAYOUT.replace(b"USD,-5.00", b"EUR,-5.00"), "single settlement currency"),
    ],
)
def test_payout_totals_and_fee_evidence(contents, message):
    if message:
        with pytest.raises(ValueError, match=message):
            Polar("example-account").read_payout(contents)
        return
    payout = Polar("example-account").read_payout(contents)
    assert (payout.gross, payout.fee, payout.net) == (Decimal(105), Decimal(5), Decimal(100))
    assert (payout.account_currency, payout.account_total) == ("GBP", Decimal(80))
    assert payout.fee_date == date(2025, 2, 3)
    assert payout.evidence == contents


def test_month_converts_sales_and_fees_separately_and_rounds_each_row(settings):
    day = date(2025, 2, 2)
    activity = [
        Activity(source_id, source_id, "sale", day, Decimal("0.01"), "USD",
                 Decimal(0), Decimal("0.01"), "EUR")
        for source_id in ("sale-one", "sale-two")
    ]

    def lookup(currency, base, lookup_day):
        assert (base, lookup_day) == ("GBP", day)
        return {"USD": Decimal("0.5"), "EUR": Decimal("1.5")}[currency], day.isoformat()

    monthly = build_monthly_draft("polar", "example-account", SalesMonth.parse("2025-02"), activity, settings, lookup)

    assert [(line.code, line.amount) for line in monthly.draft.lines] == [
        ("200", Decimal("-0.02")), ("440", Decimal("0.04")), ("620", Decimal("-0.02")),
    ]


def test_month_groups_sales_and_fees_by_their_own_currency(monkeypatch):
    day = date(2025, 2, 2)
    activity = [
        Activity("sale-one", "order-one", "sale", day, Decimal(20), "USD", Decimal(4), Decimal(1), "GBP"),
        Activity("sale-two", "order-two", "sale", day, Decimal(10), "EUR", Decimal(2), Decimal(2), "GBP"),
        Activity("refund", "order-three", "refund", day, Decimal(-10), "USD", Decimal(-2), Decimal(0), "USD"),
        Activity("sale-three", "order-four", "sale", day, Decimal(10), "USD", Decimal(1), Decimal(3), "EUR"),
    ]

    class Sample:
        def read_activity(self, month, timezone):
            return activity, []

    monkeypatch.setattr(inputs, "load_settings", lambda required: None)
    preview = workflows.prepare_month("sample", Sample, "2025-02", wants_draft=False)

    assert [(row.currency, row.sales, row.refunds, row.customer_tax) for row in preview.activity] == [
        ("EUR", Decimal(10), Decimal(0), Decimal(2)),
        ("USD", Decimal(30), Decimal(10), Decimal(3)),
    ]
    assert [(row.currency, row.amount) for row in preview.fees] == [("EUR", Decimal(3)), ("GBP", Decimal(3))]


@pytest.mark.parametrize("invalid_day", [date(2025, 2, 2), date(2025, 3, 1)])
def test_month_validates_all_activity_before_looking_up_rates(settings, invalid_day):
    row = Activity(
        "sale-one", "order-one", "sale", date(2025, 2, 2), Decimal(25), "USD",
        Decimal(5), Decimal(0), "USD",
    )
    with pytest.raises(ValueError, match="duplicate or out-of-period"):
        build_monthly_draft(
            "polar", "example-account", SalesMonth.parse("2025-02"),
            [row, replace(row, day=invalid_day)], settings, fail_on_rate_lookup,
        )


@pytest.mark.parametrize("rate", ["0", "-0.8", "Infinity", "NaN", "sNaN", "invalid"])
def test_payout_rejects_invalid_exchange_rates_before_calculation(settings, rate):
    payout = Polar("example-account").read_payout(PAYOUT)
    with pytest.raises(ValueError, match="finite and positive"):
        build_payout_fee_draft("polar", "example-account", payout, settings, lambda *args: (rate, "2025-02-03"))


@pytest.mark.parametrize("treatment, revenue", [("expense", "-88.00"), ("reduce_sales", "-83.00")])
def test_month_excludes_checkout_tax_and_uses_refund_month(settings, treatment, revenue):
    activity = [
        Activity("sale-one", "order-one", "sale", date(2025, 2, 2), Decimal(100), "GBP",
                 Decimal(20), Decimal(5), "GBP"),
        Activity("refund-one", "older-order", "refund", date(2025, 2, 3), Decimal(-12), "GBP",
                 Decimal(-3), Decimal(0), "GBP"),
    ]
    month = build_monthly_draft(
        "polar", "example-account", SalesMonth.parse("2025-02"), activity,
        replace(settings, fee_treatment=treatment), fail_on_rate_lookup,
    )
    draft = month.draft
    assert draft.date == date(2025, 2, 28)
    assert str(draft.lines[0].amount) == revenue
    assert sum(line.amount for line in draft.lines) == 0
    assert draft.lines[-1].amount == Decimal("83.00")
    assert b"older-order" in draft.evidence[0].contents


@pytest.mark.parametrize("ambiguous", [True, False])
def test_polar_uses_payment_date_and_keeps_refund_tax_separate(httpx_mock, ambiguous):
    root = "https://api.polar.sh/v1"
    httpx_mock.add_response(url=f"{root}/organizations/example-account", json={"id": "example-account"})
    payment = {
        "id": "payment-one", "order_id": "order-one", "organization_id": "example-account",
        "created_at": "2025-01-31T23:59:00Z" if ambiguous else "2025-02-01T00:00:00Z",
        "modified_at": "2025-02-01T00:01:00Z",
        "status": "succeeded", "amount": 1200, "currency": "gbp",
    }
    refund = {
        "id": "refund-one", "order_id": "old-order", "organization_id": "example-account",
        "created_at": "2025-02-02T09:00:00Z", "status": "succeeded", "amount": 400,
        "tax_amount": 80, "currency": "gbp",
    }
    for endpoint, items in (("payments", [payment]), ("refunds", [refund]), ("disputes", [])):
        httpx_mock.add_response(
            url=httpx.URL(f"{root}/{endpoint}/", params={
                "organization_id": "example-account", "page": 1, "limit": 100,
            }),
            json={"items": items, "pagination": {"max_page": 1}},
            match_headers={"Polar-Version": "2026-10"},
        )
    if not ambiguous:
        httpx_mock.add_response(url=f"{root}/orders/order-one", json={
            "id": "order-one", "currency": "gbp", "billing_reason": "purchase", "net_amount": 1000,
            "tax_amount": 200, "total_amount": 1200, "applied_balance_amount": 0,
            "platform_fee_amount": 50, "platform_fee_currency": "gbp",
        })
    activity, issues = Polar("example-account", "test-token").read_activity(
        SalesMonth.parse("2025-02"), "Europe/London"
    )
    assert activity[-1].amount == Decimal(-4)
    assert activity[-1].customer_tax == Decimal("-0.8")
    if ambiguous:
        assert len(activity) == 1
        assert "payment-one" in issues[0]
    else:
        assert not issues
        assert activity[0].amount == Decimal(10)
        assert activity[0].fee == Decimal("0.5")


@pytest.mark.parametrize("currency, amount, issue", [
    ("jpy", 400, "unsupported currency"),
    (None, 400, "unsupported currency"),
    ("gbp", "400", "invalid amount in minor units"),
    ("gbp", True, "invalid amount in minor units"),
    ("gbp", -400, "invalid amount in minor units"),
])
def test_polar_reports_the_refund_currency_or_amount_issue(httpx_mock, currency, amount, issue):
    root = Polar.API
    httpx_mock.add_response(url=f"{root}/organizations/example-account", json={"id": "example-account"})
    refund = {
        "id": "refund-one", "order_id": "order-one", "organization_id": "example-account",
        "created_at": "2025-02-02T09:00:00Z", "status": "succeeded", "amount": amount,
        "tax_amount": 80, "currency": currency,
    }
    for endpoint, records in (("payments", []), ("refunds", [refund]), ("disputes", [])):
        httpx_mock.add_response(
            url=httpx.URL(f"{root}/{endpoint}/", params={
                "organization_id": "example-account", "page": 1, "limit": 100,
            }),
            json={"items": records, "pagination": {"max_page": 1}},
        )

    activity, issues = Polar("example-account", "test-token").read_activity(SalesMonth.parse("2025-02"), "Europe/London")

    assert activity == []
    assert issues == [f"Refund refund-one: {issue}."]


@pytest.mark.parametrize("resource", ["payments", "refunds"])
def test_polar_rejects_null_payment_and_refund_organisation(httpx_mock, resource):
    httpx_mock.add_response(url=f"{Polar.API}/organizations/example-account", json={"id": "example-account"})
    resources = ["payments"] if resource == "payments" else ["payments", "refunds"]
    for endpoint in resources:
        httpx_mock.add_response(
            url=httpx.URL(f"{Polar.API}/{endpoint}/", params={
                "organization_id": "example-account", "page": 1, "limit": 100,
            }),
            json={
                "items": [{"id": "other", "organization_id": None, "status": "failed"}] if endpoint == resource else [],
                "pagination": {"max_page": 1},
            },
        )

    with pytest.raises(ValueError, match=f"Unexpected account or duplicate ID in Polar {resource}"):
        Polar("example-account", "example-token").read_activity(SalesMonth.parse("2025-02"), "Europe/London")


@pytest.mark.parametrize("response", [
    {"items": {}, "pagination": {"max_page": 1}},
    {"items": [], "pagination": {"max_page": True}},
    {"items": [{"organization_id": "example-account"}], "pagination": {"max_page": 1}},
    {"items": [{"id": [], "organization_id": "example-account"}], "pagination": {"max_page": 1}},
])
def test_polar_rejects_malformed_activity_pages(httpx_mock, response):
    httpx_mock.add_response(url=f"{Polar.API}/organizations/example-account", json={"id": "example-account"})
    httpx_mock.add_response(
        url=httpx.URL(f"{Polar.API}/payments/", params={
            "organization_id": "example-account", "page": 1, "limit": 100,
        }),
        json=response,
    )

    with pytest.raises(ValueError, match="Unexpected Polar payments page"):
        Polar("example-account", "example-token").read_activity(SalesMonth.parse("2025-02"), "Europe/London")


def test_polar_flags_disputes_that_overlap_month_with_no_organisation(httpx_mock):
    httpx_mock.add_response(url=f"{Polar.API}/organizations/example-account", json={"id": "example-account"})
    disputes = [{
        "id": "overlapping", "created_at": "2025-01-31T23:59:00Z", "modified_at": "2025-03-01T00:01:00Z",
    }, {
        "id": "earlier", "created_at": "2025-01-31T23:59:00Z", "organization_id": None,
    }]
    for endpoint in ("payments", "refunds", "disputes"):
        httpx_mock.add_response(
            url=httpx.URL(f"{Polar.API}/{endpoint}/", params={
                "organization_id": "example-account", "page": 1, "limit": 100,
            }),
            json={"items": disputes if endpoint == "disputes" else [], "pagination": {"max_page": 1}},
        )

    assert Polar("example-account", "example-token").read_activity(SalesMonth.parse("2025-02"), "Europe/London") == (
        [], ["Dispute overlapping: check the balance impact in Polar."],
    )


@pytest.mark.parametrize("case, account, status, fee, draft, warning, detail, exit_code", [
    ("preview-only", "", "pending", True, False, False, None, 0),
    ("no-fee", "example-account", "pending", False, True, True, "There is no payout fee to draft.", 0),
    ("missing-account", "", "pending", True, True, False, "Error: Set POLAR_ORGANIZATION_ID", 1),
    ("missing-status", "example-account", None, True, True, False, "Error: Set POLAR_ORGANIZATION_ID", 1),
    ("blocked-calculation", "example-account", "pending", True, True, True, "Error: Rate unavailable.", 1),
    ("save-pending", "example-account", "pending", True, True, True, "and save a pending payout draft", 0),
    ("save-succeeded", "example-account", "succeeded", True, True, False, "and save a succeeded payout draft", 0),
    ("flag-failed", "example-account", "failed", False, True, False, "and flag its existing Xero draft as failed?", 0),
    ("flag-cancelled", "example-account", "cancelled", False, True, False, "and flag its existing Xero draft as cancelled?", 0),
])
def test_payout_preview_and_decline_never_contact_xero(
    settings, monkeypatch, tmp_path, case, account, status, fee, draft, warning, detail, exit_code,
):
    local = tmp_path / ".local"
    inbox = local / "imports/polar/payouts"
    inbox.mkdir(parents=True)
    no_fee_csv = b"\n".join(PAYOUT.splitlines()[:-1]).replace(b",100.00,GBP,80.00", b",105.00,GBP,84.00")
    (inbox / "payout.csv").write_bytes(PAYOUT if fee else no_fee_csv)
    (local / "sales.json").write_text(json.dumps(asdict(settings)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setenv("POLAR_ORGANIZATION_ID", account)

    def lookup(*args):
        if case == "blocked-calculation":
            raise ValueError("Rate unavailable.")
        if case.startswith("save-"):
            return lookup_payout_rate(*args)
        return fail_on_rate_lookup(*args)

    def unexpected_xero_call(*args, **kwargs):
        pytest.fail("Preview or decline contacted Xero")

    monkeypatch.setattr(workflows, "_fetch_ecb_rate", lookup)
    for method in ("get", "put", "put_bytes"):
        monkeypatch.setattr(xero_drafts.xero_client, method, unexpected_xero_call)
    args = ["sales", "payout", "--provider", "polar", "--file", "payout.csv"]
    if status:
        args += ["--status", status]
    if draft:
        args.append("--draft")

    result = CliRunner().invoke(cli, args, input="n\n")

    assert result.exit_code == exit_code, result.output
    lines = result.output.splitlines()
    assert lines[0] == f"Payout batch-one | Status: {status or 'unconfirmed'}"
    assert lines[2].startswith("Expected bank deposit: GBP")
    expected_warning = "This draft needs a succeeded payout before you post it."
    if warning:
        assert lines[3] == expected_warning
    else:
        assert expected_warning not in lines
    if detail:
        assert detail in result.output
    else:
        assert len(lines) == 3


@pytest.mark.parametrize("expected", [
    "envelope", "attachment-order", "flag-failed", "flag-cancelled", "exact-amount", "detail-lookup",
    "fx-only-existing", "attachment-accepted-timeout", "history-accepted-timeout",
    "conflicting-evidence",
])
def test_retry_resumes_payout_without_duplicate(settings, monkeypatch, tmp_path, expected):
    payout = Polar("example-account").read_payout(PAYOUT)
    draft = build_payout_fee_draft("polar", "example-account", payout, settings, lookup_payout_rate)
    assert draft.reference == "Polar payout fee [5f7e0d0431ae06662734d68a4301cbfb]"
    expected_files = [
        "payout-8faf1bda2950dc556b9e0fa2da3253bff8e15d65bfe2e68ba4297051d37868b1.csv",
        "payout-fx-0ec16dc0576dab83e51cb66d4bb0fbb6926bce54497daff1cc677e2e6e84cc7c.csv",
    ]
    assert [evidence.filename for evidence in draft.evidence] == expected_files
    entries, attachments, notes = [], [], []

    def get(path, params=None):
        if path == "Organisation":
            return {"Organisations": [{"OrganisationID": "example-organisation", "BaseCurrency": "GBP"}]}
        if path == "Accounts":
            return {"Accounts": [
                {"Code": "440", "Status": "ACTIVE", "Class": "EXPENSE"},
                {"Code": "620", "Status": "ACTIVE", "Type": "CURRENT"},
            ]}
        if path == "TaxRates":
            return {"TaxRates": [{
                "TaxType": "NONE", "Status": "ACTIVE", "CanApplyToExpenses": True, "CanApplyToAssets": True,
            }]}
        if path == "ManualJournals":
            assert params["page"] == 1
            return {"ManualJournals": [
                dict(row, JournalLines=[]) if expected == "detail-lookup" else row
                for row in entries if params["where"] == f'Narration=="{row["Narration"]}"'
            ]}
        if path == "ManualJournals/draft-one":
            return {"ManualJournals": entries}
        if path.endswith("/Attachments"):
            return {"Attachments": attachments}
        if path.endswith("/History"):
            return {"HistoryRecords": notes}
        raise AssertionError(path)

    def put(path, payload, *, idempotency_key):
        if path.endswith("/History"):
            note_text = payload["HistoryRecords"][0]["Details"]
            status = next(
                status for status in ("pending", "succeeded", "failed", "cancelled")
                if Polar.build_payout_status_note(status).text == note_text
            )
            assert idempotency_key == sha256(f"draft-one:{status}".encode()).hexdigest()
            notes.extend(payload["HistoryRecords"])
            if expected == "history-accepted-timeout" and len(notes) == 1:
                raise httpx.ReadError("response lost after history write")
            return {"HistoryRecords": payload["HistoryRecords"]}
        if expected == "exact-amount":
            pytest.fail("An inexact amount reached Xero")
        assert list(payload) == ["ManualJournals"]
        assert idempotency_key == sha256(draft.reference.encode()).hexdigest()
        entry = dict(payload["ManualJournals"][0], ManualJournalID="draft-one")
        entries.append(entry)
        return {"ManualJournals": [entry]}

    def upload(path, data, mime, filename):
        if not attempts:
            attempts.append(False)
            if expected == "attachment-accepted-timeout":
                attachments.append({"FileName": filename})
            if expected != "history-accepted-timeout":
                raise httpx.ReadError("interrupted")
        attachments.append({"FileName": filename})
        return {"Attachments": [{"FileName": filename}]}

    attempts = []
    for method, implementation in (("get", get), ("put", put), ("put_bytes", upload)):
        monkeypatch.setattr(f"src.sales.xero_drafts.xero_client.{method}", implementation)
    if expected == "exact-amount":
        amount = Decimal("90071992547409.93")
        draft = replace(draft, lines=(replace(draft.lines[0], amount=amount), replace(draft.lines[1], amount=-amount)))
        with pytest.raises(ValueError, match="exactly"):
            save_draft(draft, settings)
        return
    with pytest.raises(httpx.ReadError):
        save_draft(draft, settings, note=Polar.build_payout_status_note("pending"))
    if expected == "attachment-order":
        assert notes == []
    if expected == "fx-only-existing":
        attachments.append({"FileName": expected_files[1]})
    if expected == "conflicting-evidence":
        attachments.extend({"FileName": name} for name in (expected_files[0], f"payout-{'f' * 64}.csv"))
        with pytest.raises(ValueError, match="Source evidence differs"):
            save_draft(draft, settings, note=Polar.build_payout_status_note("pending"))
        assert len(attachments) == 2
        assert notes == []
        return
    save_draft(draft, settings, note=Polar.build_payout_status_note("pending"))
    if expected in {"flag-failed", "flag-cancelled"}:
        status = expected.removeprefix("flag-")
        local = tmp_path / ".local"
        inbox = local / "imports/polar/payouts"
        inbox.mkdir(parents=True)
        corrected = b"\n".join(PAYOUT.splitlines()[:-1]).replace(b",100.00,GBP,80.00", b",105.00,GBP,84.00")
        (inbox / "payout.csv").write_bytes(corrected)
        (local / "sales.json").write_text(json.dumps(asdict(settings)), encoding="utf-8")
        monkeypatch.setattr(inputs, "LOCAL", local)
        monkeypatch.setattr(workflows, "_fetch_ecb_rate", fail_on_rate_lookup)
        monkeypatch.setenv("POLAR_ORGANIZATION_ID", "example-account")
        args = ["sales", "payout", "--provider", "polar", "--file", "payout.csv", "--status", status, "--draft"]
        result = CliRunner().invoke(cli, args, input="y\n")
        assert result.exit_code == 0, result.output
        assert "Xero draft draft-one flagged for review." in result.output
        assert notes[-1]["Details"] == {
            "failed": "Polar payout failed. Review this fee draft and any fees returned before posting.",
            "cancelled": "Polar payout was cancelled. Review this fee draft and any fees returned before posting.",
        }[status]
        assert len(entries) == 1
        assert len(attachments) == 2
        return
    save_draft(draft, settings, note=Polar.build_payout_status_note("succeeded"))
    assert len(entries) == 1
    assert [attachment["FileName"] for attachment in attachments] == (
        expected_files[::-1] if expected == "fx-only-existing" else expected_files
    )
    assert notes == [
        {"Details": "Pending payout. Wait for Polar to mark the payout Succeeded before you post this journal."},
        {"Details": "Polar payout succeeded (confirmed by the operator)."},
    ]


@pytest.mark.parametrize("unscoped_journal", [False, True])
def test_payout_id_is_scoped_to_provider_account(settings, monkeypatch, tmp_path, unscoped_journal):
    local = tmp_path / ".local"
    inbox = local / "imports/polar/payouts"
    inbox.mkdir(parents=True)
    (inbox / "payout.csv").write_bytes(PAYOUT)
    (local / "sales.json").write_text(json.dumps(asdict(settings)), encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setattr(workflows, "_fetch_ecb_rate", lookup_payout_rate)
    old_reference = "Polar payout fee [1f4d2337c69e624397a26da84d89b7f5]"
    entries = [{"Narration": old_reference, "ManualJournalID": "old-journal"}] if unscoped_journal else []
    attachments = {}
    notes = {}

    def get(endpoint, params=None):
        if endpoint == "Organisation":
            return {"Organisations": [{"OrganisationID": "example-organisation", "BaseCurrency": "GBP"}]}
        if endpoint == "Accounts":
            return {"Accounts": [
                {"Code": "440", "Status": "ACTIVE", "Class": "EXPENSE"},
                {"Code": "620", "Status": "ACTIVE", "Type": "CURRENT"},
            ]}
        if endpoint == "TaxRates":
            return {"TaxRates": [{
                "TaxType": "NONE", "Status": "ACTIVE", "CanApplyToExpenses": True, "CanApplyToAssets": True,
            }]}
        if endpoint == "ManualJournals":
            return {"ManualJournals": [
                entry for entry in entries if params["where"] == f'Narration=="{entry["Narration"]}"'
            ]}
        if endpoint.endswith("/Attachments"):
            return {"Attachments": attachments.get(endpoint, [])}
        if endpoint.endswith("/History"):
            return {"HistoryRecords": notes.get(endpoint, [])}
        raise AssertionError(endpoint)

    def put(endpoint, payload, *, idempotency_key):
        assert not unscoped_journal, "The unscoped journal must block writes."
        if endpoint.endswith("/History"):
            notes.setdefault(endpoint, []).extend(payload["HistoryRecords"])
            return payload
        entry = dict(payload["ManualJournals"][0], ManualJournalID=f"draft-{len(entries) + 1}")
        entries.append(entry)
        return {"ManualJournals": [entry]}

    def upload(endpoint, content, mime, filename):
        assert not unscoped_journal, "The unscoped journal must block uploads."
        entry = {"FileName": filename}
        attachments.setdefault(endpoint.rsplit("/", 1)[0], []).append(entry)
        return {"Attachments": [entry]}

    for method, implementation in (("get", get), ("put", put), ("put_bytes", upload)):
        monkeypatch.setattr(xero_drafts.xero_client, method, implementation)
    runner = CliRunner()
    args = ["sales", "payout", "--provider", "polar", "--file", "payout.csv", "--draft", "--status"]

    monkeypatch.setenv("POLAR_ORGANIZATION_ID", "example-account")
    first = runner.invoke(cli, [*args, "succeeded"], input="y\n")
    if unscoped_journal:
        held = runner.invoke(cli, [*args, "failed"], input="y\n")
        assert held.exit_code == 1
        assert "A review for this journal is already saved" in held.output
        discarded = runner.invoke(cli, ["sales", "resume", printed_review_id(first.output), "--discard"])
        assert discarded.exit_code == 0, discarded.output
        assert "Saved sales review discarded." in discarded.output
        flagged = runner.invoke(cli, [*args, "failed"], input="y\n")
        for result in (first, flagged):
            assert result.exit_code == 1
            assert "has no provider account in its reference" in result.output
        assert entries == [{"Narration": old_reference, "ManualJournalID": "old-journal"}]
        return

    assert first.exit_code == 0, first.output
    monkeypatch.setenv("POLAR_ORGANIZATION_ID", "different-account")
    missing = runner.invoke(cli, [*args, "failed"], input="y\n")
    assert missing.exit_code == 1
    assert "There is no Xero draft to flag" in missing.output
    discarded = runner.invoke(cli, ["sales", "resume", printed_review_id(missing.output), "--discard"])
    assert discarded.exit_code == 0, discarded.output
    second = runner.invoke(cli, [*args, "succeeded"], input="y\n")
    assert second.exit_code == 0, second.output
    flagged = runner.invoke(cli, [*args, "failed"], input="y\n")
    assert flagged.exit_code == 0, flagged.output
    assert len({entry["Narration"] for entry in entries}) == 2
    assert len(notes["ManualJournals/draft-1/History"]) == 1
    assert len(notes["ManualJournals/draft-2/History"]) == 2


@pytest.mark.parametrize("response_problem, message, expected_detail_reads", [
    ("sparse-create", None, 1),
    ("bad-search", "searching for the draft", 0),
    ("empty-create", "creating the draft", 0),
    ("multiple-create", "creating the draft", 0),
    ("wrong-reference", "differs from this calculation", 0),
    ("wrong-cash-basis", "differs from this calculation", 0),
    ("wrong-status", "did not confirm the draft", 0),
    ("line-validation-errors", "validation errors while checking journal lines", 0),
    ("envelope-validation-errors", "validation errors while creating the draft", 0),
    ("empty-detail", "reading the draft by ID", 1),
    ("detail-validation-errors", "validation errors while reading the draft by ID", 1),
    ("wrong-detail-id", "missing or different journal ID", 1),
    ("wrong-detail-status", "no longer a draft", 1),
    ("missing-detail-lines", "did not confirm the draft", 1),
    ("missing-tax-flag", "tax code NONE is unavailable", 0),
    ("non-boolean-tax-flag", "tax code NONE is unavailable", 0),
    ("bad-attachment-list", "reading journal attachments", 0),
    ("attachment-list-errors", "validation errors while reading journal attachments", 0),
    ("attachment-write-errors", "validation errors while uploading the attachment", 0),
    ("wrong-attachment", "did not confirm the attachment", 0),
])
def test_save_verifies_journal_response_before_attachments(
    settings, monkeypatch, response_problem, message, expected_detail_reads,
):
    payout = Polar("example-account").read_payout(PAYOUT)
    draft = build_payout_fee_draft("polar", "example-account", payout, settings, lookup_payout_rate)
    calls = []
    journal = {}

    def get(path, params=None):
        calls.append(path)
        if path == "Organisation":
            return {"Organisations": [{"OrganisationID": "example-organisation", "BaseCurrency": "GBP"}]}
        if path == "Accounts":
            return {"Accounts": [
                {"Code": "440", "Status": "ACTIVE", "Class": "EXPENSE"},
                {"Code": "620", "Status": "ACTIVE", "Type": "CURRENT"},
            ]}
        if path == "TaxRates":
            rate = {"TaxType": "NONE", "Status": "ACTIVE", "CanApplyToExpenses": True}
            if response_problem != "missing-tax-flag":
                rate["CanApplyToAssets"] = 1 if response_problem == "non-boolean-tax-flag" else True
            return {"TaxRates": [rate]}
        if path == "ManualJournals":
            return {} if response_problem == "bad-search" else {"ManualJournals": []}
        if path == "ManualJournals/draft-one":
            if response_problem == "empty-detail":
                return {"ManualJournals": []}
            if response_problem == "detail-validation-errors":
                return {"ManualJournals": [dict(journal, HasErrors=True)]}
            if response_problem == "wrong-detail-id":
                return {"ManualJournals": [dict(journal, ManualJournalID="another-draft")]}
            if response_problem == "wrong-detail-status":
                return {"ManualJournals": [dict(journal, Status="POSTED")]}
            if response_problem == "missing-detail-lines":
                return {"ManualJournals": [dict(journal, JournalLines=[])]}
            return {"ManualJournals": [journal]}
        if path == "ManualJournals/draft-one/Attachments":
            if response_problem == "bad-attachment-list":
                return {"Attachments": {}}
            if response_problem == "attachment-list-errors":
                return {"Attachments": [], "HasErrors": True}
            if response_problem in {"attachment-write-errors", "wrong-attachment"}:
                return {"Attachments": []}
            if message is None:
                return {"Attachments": [{"FileName": evidence.filename} for evidence in draft.evidence]}
        pytest.fail(f"Unexpected Xero read: {path}")

    def put(path, payload, *, idempotency_key):
        assert path == "ManualJournals"
        journal.update(payload["ManualJournals"][0], ManualJournalID="draft-one")
        if response_problem == "empty-create":
            return {"ManualJournals": []}
        if response_problem == "multiple-create":
            return {"ManualJournals": [journal, journal]}
        if response_problem == "wrong-reference":
            return {"ManualJournals": [dict(journal, Narration="wrong reference")]}
        if response_problem == "wrong-cash-basis":
            return {"ManualJournals": [dict(journal, ShowOnCashBasisReports=0)]}
        if response_problem == "wrong-status":
            return {"ManualJournals": [dict(journal, Status="POSTED")]}
        if response_problem == "line-validation-errors":
            rows = journal["JournalLines"]
            lines = [dict(rows[0], ValidationErrors=[{"Message": "example"}]), *rows[1:]]
            return {"ManualJournals": [dict(journal, JournalLines=lines)]}
        if response_problem == "envelope-validation-errors":
            return {"ManualJournals": [journal], "HasErrors": True}
        if expected_detail_reads:
            sparse = {key: value for key, value in journal.items() if key != "ShowOnCashBasisReports"}
            return {"ManualJournals": [sparse]}
        return {"ManualJournals": [journal]}

    monkeypatch.setattr(xero_drafts.xero_client, "get", get)
    monkeypatch.setattr(xero_drafts.xero_client, "put", put)
    def upload(path, data, mime, filename):
        if response_problem == "attachment-write-errors":
            return {"Attachments": [], "Status": "ERROR"}
        if response_problem == "wrong-attachment":
            return {"Attachments": [{"FileName": "unexpected.csv"}]}
        pytest.fail(f"Unexpected upload: {path}")

    monkeypatch.setattr(xero_drafts.xero_client, "put_bytes", upload)
    if message:
        with pytest.raises(ValueError, match=message):
            save_draft(draft, settings)
    else:
        assert save_draft(draft, settings) == "draft-one"
    assert calls.count("ManualJournals/draft-one") == expected_detail_reads


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_flag_checks_draft_reference_before_accessing_history(settings, monkeypatch, status):
    calls = []

    def get(path, params=None):
        calls.append(path)
        if path == "Organisation":
            return {"Organisations": [{"OrganisationID": "example-organisation", "BaseCurrency": "GBP"}]}
        if path == "ManualJournals":
            return {"ManualJournals": [{"ManualJournalID": "draft-one", "Status": "DRAFT", "Narration": "other"}]}
        pytest.fail(f"Unexpected Xero read: {path}")

    monkeypatch.setattr(xero_drafts.xero_client, "get", get)
    for method in ("put", "put_bytes"):
        monkeypatch.setattr(xero_drafts.xero_client, method, lambda *args, **kwargs: pytest.fail("Unexpected write"))
    with pytest.raises(ValueError, match="differs from this calculation"):
        xero_drafts.flag_draft("expected", settings, Polar.build_payout_status_note(status))
    assert calls == ["Organisation", "ManualJournals"]


@pytest.mark.parametrize("list_response, write_response, message", [
    ({"HistoryRecords": {}}, None, "reading journal history"),
    ({"HistoryRecords": [], "HasErrors": True}, None, "validation errors while reading journal history"),
    ({"HistoryRecords": []}, {"HistoryRecords": []}, "did not confirm the history note"),
])
def test_flag_verifies_history_responses(settings, monkeypatch, list_response, write_response, message):
    def get(path, params=None):
        if path == "Organisation":
            return {"Organisations": [{"OrganisationID": "example-organisation", "BaseCurrency": "GBP"}]}
        if path == "ManualJournals":
            return {"ManualJournals": [{"ManualJournalID": "draft-one", "Status": "DRAFT", "Narration": "expected"}]}
        assert path == "ManualJournals/draft-one/History"
        return list_response

    def put(path, payload, *, idempotency_key):
        if write_response is None:
            pytest.fail("Unexpected write after an invalid history response")
        assert path == "ManualJournals/draft-one/History"
        return write_response

    monkeypatch.setattr(xero_drafts.xero_client, "get", get)
    monkeypatch.setattr(xero_drafts.xero_client, "put", put)
    with pytest.raises(ValueError, match=message):
        xero_drafts.flag_draft("expected", settings, Polar.build_payout_status_note("failed"))


def test_payout_preview_and_draft_use_the_configured_timezone(settings, tmp_path, monkeypatch):
    local = tmp_path / ".local"
    inbox = local / "imports/polar/payouts"
    inbox.mkdir(parents=True)
    (inbox / "payout.csv").write_bytes(PAYOUT.replace(b"2025-02-03T12:00:00Z", b"2025-02-03T18:00:00Z"))
    (local / "sales.json").write_text(
        json.dumps(asdict(replace(settings, timezone="Asia/Tokyo"))), encoding="utf-8",
    )
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setattr(workflows, "_fetch_ecb_rate", fail_on_rate_lookup)
    csv_path = Path("payout.csv")

    def create_reader():
        return Polar("example-account")

    preview = workflows.prepare_payout("polar", create_reader, csv_path, "pending", wants_draft=False)
    assert preview.payout.fee_date == date(2025, 2, 4)
    assert preview.outcome == "preview-only"

    def read_rate(currency, base, day):
        assert (currency, base, day) == ("USD", "GBP", preview.payout.fee_date)
        return Decimal("0.8"), day.isoformat()

    monkeypatch.setattr(workflows, "_fetch_ecb_rate", read_rate)
    pending = workflows.prepare_payout("polar", create_reader, csv_path, "pending", wants_draft=True)
    assert pending.payout.fee_date == preview.payout.fee_date
    assert isinstance(pending.outcome, workflows.SaveDraft)
    assert pending.outcome.draft.date == preview.payout.fee_date


def test_payout_preview_still_works_with_invalid_draft_settings(tmp_path, monkeypatch):
    local = tmp_path / ".local"
    inbox = local / "imports/polar/payouts"
    inbox.mkdir(parents=True)
    (inbox / "payout.csv").write_bytes(PAYOUT)
    (local / "sales.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.setattr(workflows, "_fetch_ecb_rate", fail_on_rate_lookup)
    csv_path = Path("payout.csv")

    def create_reader():
        return Polar("example-account")

    preview = workflows.prepare_payout("polar", create_reader, csv_path, "pending", wants_draft=False)
    assert preview.payout.fee_date == date(2025, 2, 3)
    assert preview.outcome == "preview-only"

    with pytest.raises(ValueError, match=r"Invalid \.local/sales\.json"):
        workflows.prepare_payout("polar", create_reader, csv_path, "pending", wants_draft=True)


def test_wrong_xero_organisation_and_payout_preview_have_no_writes(settings, tmp_path, monkeypatch):
    def wrong_org(path, params=None):
        assert path == "Organisation"
        return {"Organisations": [{"OrganisationID": "another-organisation", "BaseCurrency": "GBP"}]}

    monkeypatch.setattr("src.sales.xero_drafts.xero_client.get", wrong_org)
    payout = Polar("example-account").read_payout(PAYOUT)
    with pytest.raises(ValueError, match="Xero organisation"):
        save_draft(build_payout_fee_draft("polar", "example-account", payout, settings, lookup_payout_rate), settings)

    local = tmp_path / ".local"
    inbox = local / "imports/polar/payouts"
    inbox.mkdir(parents=True)
    (inbox / "payout.csv").write_bytes(PAYOUT)
    monkeypatch.setattr(inputs, "LOCAL", local)
    monkeypatch.delenv("POLAR_ORGANIZATION_ID", raising=False)
    result = CliRunner().invoke(cli, ["sales", "payout", "--provider", "polar", "--file", "payout.csv"])
    assert result.exit_code == 0, result.output
    assert "105.00" in result.output
    assert "100.00" in result.output

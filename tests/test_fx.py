import pytest


@pytest.mark.parametrize(
    ("original", "amount", "fee", "expected_rate"),
    [("100", "78.40", "1", "0.784"), ("75", "60", "0", "0.8")],
)
def test_posted_amount_and_fee_are_separate(original, amount, fee, expected_rate):
    from src.interactive_resolve import statement_settlement

    result = statement_settlement("USD", original, "GBP", amount, fee, "2026-06-15")

    assert result["posted_amount"] == amount
    assert result["fee"] == fee
    assert result["effective_rate"] == expected_rate
    assert result["source"] == "statement"


@pytest.mark.parametrize(
    ("existing", "supplier", "account", "overseas", "conflict", "expected"),
    [
        ("INPUT2", "", "", True, False, "INPUT2"),
        ("REVERSECHARGES", "", "", True, False, "REVERSECHARGES"),
        ("", "REVERSECHARGES", "", True, False, "REVERSECHARGES"),
        ("", "", "INPUT2", True, False, "INPUT2"),
        ("", "", "", True, False, "NONE"),
        ("", "", "", False, False, None),
        ("", "", "", True, True, None),
        ("", "NONE", "INPUT2", True, False, None),
    ],
)
def test_tax_proposal_preserves_explicit_treatment(
    existing, supplier, account, overseas, conflict, expected,
):
    from src.interactive_resolve import tax_proposal

    active = {"INPUT2", "NONE", "REVERSECHARGES"}
    actual = tax_proposal(existing, supplier, account, overseas, conflict, active)

    assert actual == expected


@pytest.mark.parametrize(
    ("amount", "fee", "date"),
    [("NaN", "0", "2026-06-15"), ("0", "0", "2026-06-15"), ("1", "-1", "2026-06-15"), ("1", "0", "")],
)
def test_statement_requires_posted_amount_date_and_valid_fee(amount, fee, date):
    from src.interactive_resolve import statement_settlement

    with pytest.raises(ValueError):
        statement_settlement("USD", "100", "GBP", amount, fee, date)


@pytest.mark.parametrize("command", ["director-loan-balance", "mark-as-director-loan-payment"])
def test_director_loan_requires_organisation_specific_account(command, monkeypatch):
    import click
    from click.testing import CliRunner

    from src.commands import director_loan

    def fail_on_request(*args, **kwargs):
        pytest.fail("Accessed Xero before the director loan account was configured")

    monkeypatch.setattr("src.xero_client.get", fail_on_request)
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": ""}})
    result = CliRunner().invoke(cli, [command])

    assert result.exit_code == 1
    assert "Set director_loan.account_code" in result.output


@pytest.mark.parametrize("record", ["payment", "outstanding", "selected"])
def test_director_loan_stops_before_reporting_or_paying_an_amount_without_currency(monkeypatch, record):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    bill = {"InvoiceID": "sample-invoice", "AmountDue": 25, "Contact": {"Name": "Synthetic Supply"}}
    payments = [{"Amount": 25, "Invoice": bill}] if record == "payment" else []
    invoices = [] if record == "payment" else [bill]
    monkeypatch.setattr(
        xero_client, "get", lambda endpoint, **_: {"Payments": payments} if endpoint == "Payments" else {"Invoices": invoices},
    )
    monkeypatch.setattr(xero_client, "post", lambda *args, **kwargs: pytest.fail("Unexpected Xero payment."))

    class Selection:
        def ask(self):
            return [0]

    monkeypatch.setattr(director_loan.questionary, "checkbox", lambda *args, **kwargs: Selection())
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    command = "mark-as-director-loan-payment" if record == "selected" else "director-loan-balance"

    result = CliRunner().invoke(cli, [command], input="\nn\n")

    assert result.exit_code == 1, result.output
    assert "Xero did not return a currency" in result.output
    assert "Net:" not in result.output


def test_director_loan_groups_paid_amounts_by_normalised_invoice_currency(monkeypatch):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    data = {
        "Payments": {"Payments": [
            {"Amount": 10, "Invoice": {"CurrencyCode": "GBP"}},
            {"Amount": 15, "Invoice": {"CurrencyCode": " GBP "}},
        ]},
        "Invoices": {"Invoices": []},
    }
    monkeypatch.setenv("BASE_CURRENCY", "GBP")
    monkeypatch.setattr(xero_client, "get", lambda endpoint, **_: data[endpoint])
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})

    result = CliRunner().invoke(cli, ["director-loan-balance"])

    assert result.exit_code == 0, result.output
    assert "Paid from 900 (last 365d): 25.00" in result.output
    assert "Recorded DLA account-currency payments: 25.00" in result.output


def test_director_loan_selection_reports_network_failure(monkeypatch):
    import click
    import httpx
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    def unavailable(*args, **kwargs):
        raise httpx.ReadTimeout("Network unavailable")

    monkeypatch.setattr(xero_client, "paginate", unavailable)
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    result = CliRunner().invoke(cli, ["mark-as-director-loan-payment"])
    assert result.exit_code == 1
    assert "Error: Could not fetch" in result.output


def test_director_loan_balance_reports_invalid_amount(monkeypatch):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    monkeypatch.setattr(xero_client, "paginate", lambda endpoint, *args, **kwargs: (
        [{"Amount": "invalid", "Invoice": {"CurrencyCode": "GBP"}}] if endpoint == "Payments" else []
    ))
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    result = CliRunner().invoke(cli, ["director-loan-balance"])
    assert result.exit_code == 1
    assert "Error:" in result.output and "amount" in result.output.lower()


def test_director_loan_balance_includes_account_currency_for_foreign_invoice(monkeypatch):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    monkeypatch.setattr(xero_client, "paginate", lambda endpoint, *args, **kwargs: (
        [{"Amount": 100, "BankAmount": 78.4, "Invoice": {"CurrencyCode": "USD"},
          "Account": {"CurrencyCode": "GBP"}}] if endpoint == "Payments" else []
    ))
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    result = CliRunner().invoke(cli, ["director-loan-balance"])
    assert result.exit_code == 0, result.output
    assert "GBP recorded DLA account-currency payments: 78.40" in result.output


@pytest.mark.parametrize(("invoice_currency", "same_currency"), [("GBP", True), ("USD", False)])
def test_director_loan_balance_handles_missing_bank_amount(monkeypatch, invoice_currency, same_currency):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    monkeypatch.setattr(xero_client, "paginate", lambda endpoint, *args, **kwargs: (
        [{"Amount": 25, "Invoice": {"CurrencyCode": invoice_currency},
          "Account": {"CurrencyCode": "GBP"}}] if endpoint == "Payments" else []
    ))
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    result = CliRunner().invoke(cli, ["director-loan-balance"])
    assert result.exit_code == 0, result.output
    assert ("Recorded DLA account-currency payments: 25.00" in result.output) == same_currency
    assert ("Unavailable" in result.output) != same_currency


def test_director_loan_balance_reports_missing_balance_instead_of_skipping(monkeypatch):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    monkeypatch.setattr(xero_client, "paginate", lambda endpoint, *args, **kwargs: (
        [{"CurrencyCode": "GBP"}] if endpoint == "Invoices" else []
    ))
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    result = CliRunner().invoke(cli, ["director-loan-balance"])
    assert result.exit_code == 1
    assert "valid outstanding bill amount" in result.output


def test_director_loan_balance_reports_invalid_response(monkeypatch):
    import click
    from click.testing import CliRunner

    from src import xero_client
    from src.commands import director_loan

    def malformed(*args, **kwargs):
        raise ValueError("Invalid response")

    monkeypatch.setattr(xero_client, "paginate", malformed)
    cli = click.Group()
    director_loan.register(cli, lambda: {"director_loan": {"account_code": "900"}})
    result = CliRunner().invoke(cli, ["director-loan-balance"])
    assert result.exit_code == 1
    assert "invalid payments response" in result.output


def test_standalone_config_requires_explicit_account_mappings():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    public = root / "public"
    path = (public if public.is_dir() else root) / "config/xero.config.json"
    config = json.loads(path.read_text())

    assert config["account_tax_defaults"] == {}
    assert not config["director_loan"]["account_code"]

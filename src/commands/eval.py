"""Run reproducible receipt and edit evaluations using synthetic cases."""

import json
import os
from pathlib import Path

import click
import httpx

from .. import ai_handler
from ..eval_reports import score_case as score_case
from ..fix_bills import edit_proposal, interpret_receipt, propose_fixes
from ..interactive_resolve import statement_settlement, tax_proposal
from ..reference_data_loader import ReferenceData


def evaluate_case(inputs: dict, *, complete=None) -> dict:
    receipt = interpret_receipt(inputs["receipt"].encode(), "text/plain", complete=complete)
    bill = {
        "Contact": {}, "Reference": "example", "CurrencyCode": inputs.get("bill_currency"), "LineItems": inputs.get("lines") or [
            {"Description": "", "AccountCode": inputs["account"], "TaxType": inputs["tax"]},
        ],
    }
    ref = ReferenceData(
        accounts={"400": {}, "410": {}},
        suppliers={"fixture-supplier": {"Name": "Synthetic Supply", "PurchasesDefaultAccountCode": "400"}},
    )
    codes = {"MISSING_SUPPLIER", "MISSING_ACCOUNT_CODE", "MISSING_DESCRIPTION"}
    config = {"auto_correct": {code: {"enabled": True} for code in codes}}
    patch = propose_fixes(bill, codes, ref, config, receipt, allow_model=False)
    revised = edit_proposal(bill, patch, inputs["edit"], ref, complete=complete) if inputs.get("edit") else patch
    def effective_lines(proposal):
        deltas = proposal.get("LineItems", [])
        return [{**line, **(deltas[index] if index < len(deltas) else {})}
                for index, line in enumerate(bill["LineItems"])]

    lines = effective_lines(revised)
    initial = effective_lines(patch)
    line = lines[0]
    supplier = revised.get("Contact", {}).get("ContactID", "")
    taxes = [tax_proposal(
        item.get("TaxType", ""), "", "", inputs["overseas"],
        bool(receipt.get("vat_shown") and item.get("TaxType") in {"", "NONE", None}),
        {"NONE", "INPUT2", "REVERSECHARGES"},
    ) for item in lines]
    tax = taxes[0]
    currency_conflict = bool(bill["CurrencyCode"] and receipt.get("currency") != bill["CurrencyCode"])
    rate = ""
    if inputs["posted_amount"] and receipt.get("currency") and receipt.get("amount"):
        settlement = statement_settlement(
            receipt["currency"], receipt["amount"], "GBP", inputs["posted_amount"], inputs["fee"], "2026-06-15",
        )
        rate = settlement["effective_rate"]
    return {
        "supplier": supplier, "currency": receipt.get("currency", ""), "amount": receipt.get("amount", ""),
        "account": line["AccountCode"], "tax": tax,
        "needs_review": currency_conflict or not (supplier and all(item["AccountCode"] for item in lines) and all(taxes)),
        "description": line["Description"], "reference": revised.get("Reference", bill["Reference"]),
        "unchanged": revised.get("Contact") == patch.get("Contact") and all(
            actual.get(key) == previous.get(key)
            for actual, previous in zip(lines, initial, strict=True)
            for key in ("AccountCode", "TaxType", "Quantity", "UnitAmount")
        ),
        "effective_rate": rate,
        "currency_conflict": currency_conflict, "vat_shown": receipt.get("vat_shown", False),
        "line_descriptions": [item.get("Description") for item in lines],
        "line_accounts": [item.get("AccountCode") for item in lines], "line_taxes": taxes,
    }


def _model() -> str:
    provider = os.environ.get("XERO_AUDIT_AI_PROVIDER", "").strip().lower()
    if provider == "openai" or (not provider and not os.environ.get("ANTHROPIC_API_KEY")):
        return f"openai/{ai_handler.OPENAI_MODEL}"
    return f"anthropic/{ai_handler.TEXT_MODEL}"


def _print_run(run: dict) -> None:
    click.echo(f"Fixtures {run['fixture_revision'][:16]} · {run['model']}")
    passed = 0
    for case in run["cases"]:
        failed = [score["key"] for score in case["scores"] if not score["score"]]
        if failed or case["error"]:
            click.echo(f"FAIL · {case['name']} · {', '.join(failed)}")
        else:
            click.echo(f"PASS · {case['name']}")
            passed += 1
    if passed != len(run["cases"]):
        raise click.ClickException(f"{passed}/{len(run['cases'])} cases passed.")


def register(cli: click.Group) -> None:
    @cli.command("eval")
    @click.option("--offline", is_flag=True, help="Exercise deterministic logic with fixed synthetic model responses.")
    @click.option("--output", type=click.Path(path_type=Path), help="New directory for observation JSON and review report.")
    @click.option("--replay", type=click.Path(path_type=Path), help="Re-score frozen local observations.")
    @click.option("--export", "export_path", type=click.Path(path_type=Path), help="Export frozen synthetic observations.")
    @click.option("--dry-run", is_flag=True, help="Validate the export and show its approval digest without network access.")
    @click.option("--approve", help="Exact export digest from the dry-run preview.")
    @click.option("--enqueue", type=click.Path(path_type=Path), help="Enqueue the experiment in a human review queue.")
    @click.option("--import-labels", type=click.Path(path_type=Path), help="Import complete human rubric labels.")
    def evaluate(offline, output, replay, export_path, dry_run, approve, enqueue, import_labels):
        """Score synthetic receipt and review cases without connecting to Xero."""
        from langsmith import tracing_context

        from tests.eval_fixtures import CASES, OFFLINE_RESPONSES

        from ..eval_hosted import HostedReview, build_payload, save_result
        from ..eval_reports import collect_run, digest, load_run, save_run

        backend = os.environ.get("XERO_AUDIT_EVAL_BACKEND", "local").strip().lower()
        if backend not in {"local", "langsmith"}:
            raise click.ClickException("XERO_AUDIT_EVAL_BACKEND must be local or langsmith.")
        if sum(bool(value) for value in (offline, replay, export_path, enqueue, import_labels)) > 1:
            raise click.UsageError("Choose one evaluation operation.")
        if (dry_run or approve) and not export_path:
            raise click.UsageError("--dry-run and --approve require --export.")
        if output and (export_path or enqueue or import_labels):
            raise click.UsageError("--output applies to local evaluation and replay.")
        try:
            if replay:
                run = load_run(replay, CASES)
                if output:
                    click.echo(f"Observations: {save_run(output, run)}")
                _print_run(run)
                return
            if export_path or enqueue or import_labels:
                receipt_path = enqueue or import_labels
                observations = export_path or receipt_path.parent / "observations.json"
                payload = build_payload(load_run(observations, CASES))
                if dry_run:
                    click.echo(json.dumps({"experiment": payload["experiment_name"], "dataset": payload["dataset_name"],
                                           "cases": len(payload["results"]), "approval_digest": digest(payload),
                                           "payload": payload}, indent=2))
                    return
                if export_path and approve != digest(payload):
                    raise ValueError("Preview the exact export with --dry-run and pass its digest with --approve.")
                if backend != "langsmith":
                    raise ValueError("Set XERO_AUDIT_EVAL_BACKEND=langsmith for explicit hosted operations.")
                hosted = HostedReview()
                if export_path:
                    result = hosted.upload(payload)
                    path = observations.parent / "langsmith-receipt.json"
                    save_result(path, result)
                    click.echo(f"Verified experiment receipt: {path}")
                else:
                    receipt = json.loads(receipt_path.read_text())
                    if enqueue:
                        click.echo(f"Enqueued {hosted.enqueue(receipt, payload)} cases.")
                    else:
                        path = observations.parent / "human-review.langsmith.json"
                        save_result(path, hosted.import_labels(receipt, payload))
                        click.echo(f"Imported human labels: {path}")
                return
            if backend == "langsmith" and not offline:
                raise ValueError("Run local evaluation first, then use --export with the frozen observations.")

            def run_case(case):
                if not offline:
                    return evaluate_case(case["inputs"])
                responses = iter(OFFLINE_RESPONSES[case["name"]])
                return evaluate_case(case["inputs"], complete=lambda **_: json.dumps(next(responses)))

            with tracing_context(enabled=False):
                run = collect_run(CASES, "offline-fixture" if offline else _model(), run_case)
            directory = output or Path(".audit-state/evals") / run["run_id"]
            path = save_run(directory, run)
            click.echo(f"Observations: {path}")
            _print_run(run)
        except (RuntimeError, ValueError, OSError, KeyError, TypeError, httpx.HTTPError) as exc:
            if isinstance(exc, httpx.HTTPError):
                raise click.ClickException("The LangSmith request failed. Local observations are available.") from None
            raise click.ClickException(str(exc)) from None

import json
from unittest.mock import Mock
from uuid import uuid4

import pytest
from click.testing import CliRunner
from langsmith import Client

from audit import cli
from src.commands import eval as audit_eval
from tests.eval_fixtures import CASES, OFFLINE_RESPONSES


def test_local_eval_uses_shared_code_and_does_not_upload(monkeypatch, tmp_path):
    from src import ai_handler

    mock = Mock(side_effect=[json.dumps(response) for case in CASES for response in OFFLINE_RESPONSES[case["name"]]])
    monkeypatch.setattr(ai_handler, "complete_prompt", mock)
    upload = Mock(side_effect=AssertionError("Local eval must not upload."))
    monkeypatch.setattr(Client, "evaluate", upload)
    monkeypatch.setenv("XERO_AUDIT_EVAL_BACKEND", "local")

    result = CliRunner().invoke(cli, ["eval", "--output", str(tmp_path / "run")])

    assert result.exit_code == 0, result.output
    assert result.output.count("PASS") == len(CASES)
    upload.assert_not_called()


def test_offline_and_replay_do_not_call_provider_or_hosted(monkeypatch, tmp_path):
    from src import ai_handler
    provider = Mock(side_effect=AssertionError("Unexpected provider call"))
    network = Mock(side_effect=AssertionError("Unexpected network call"))
    monkeypatch.setattr(ai_handler, "complete_prompt", provider)
    monkeypatch.setattr("httpx.request", network)
    monkeypatch.setenv("XERO_AUDIT_EVAL_BACKEND", "local")
    directory = tmp_path / "offline"
    runner = CliRunner()
    result = runner.invoke(cli, ["eval", "--offline", "--output", str(directory)])
    assert result.exit_code == 0, result.output
    assert (directory / "report.md").is_file()
    result = runner.invoke(cli, ["eval", "--replay", str(directory / "observations.json")])
    assert result.exit_code == 0, result.output
    provider.assert_not_called()
    network.assert_not_called()


@pytest.mark.parametrize("error", [KeyError("field"), StopIteration()])
def test_collection_records_bad_case_without_losing_other_observations(error):
    from src.eval_reports import collect_run

    evaluate = Mock(side_effect=[error, CASES[1]["expected"]])
    run = collect_run(CASES[:2], "offline-fixture", evaluate)
    assert run["cases"][0]["error"] is True
    assert not any(score["score"] for score in run["cases"][0]["scores"])
    assert run["cases"][1]["error"] is False


def test_evaluation_parents_private_and_parent_alias_supported(tmp_path):
    import os
    import stat

    from src.eval_reports import collect_run, load_run, save_run

    old_umask = os.umask(0o022)
    try:
        directory = tmp_path / "new-state" / "evals" / "run"
        run = collect_run(CASES, "offline-fixture", lambda case: case["expected"])
        observations = save_run(directory, run)
        for path in (directory, directory.parent, directory.parent.parent):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700
    finally:
        os.umask(old_umask)
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    assert load_run(alias / observations.name, CASES) == run
    file_alias = directory / "alias.json"
    file_alias.symlink_to(observations)
    with pytest.raises(ValueError):
        load_run(file_alias, CASES)
    with pytest.raises(ValueError):
        load_run(directory / ".." / "run" / observations.name, CASES)


def test_annotation_queue_reuses_existing_feedback_configs(monkeypatch):
    from src.eval_hosted import QUEUE_NAME, RUBRIC, HostedReview

    workspace, queue_id = str(uuid4()), str(uuid4())
    names = [f"xero_human_{field}" for field in RUBRIC]
    categories = [{"value": 1, "label": "Pass"}, {"value": 0, "label": "Fail"}, {"value": 2, "label": "N/A"}]
    writes = []

    def call(method, path, *, data=None, params=None):
        if path == "/v1/workspaces/current/stats":
            return {"tenant_id": workspace}
        if path == "/v1/annotation-queues" and method == "GET":
            return []
        if path == "/v1/feedback-configs" and method == "GET":
            return [{"feedback_key": name, "tenant_id": workspace,
                     "feedback_config": {"type": "categorical", "categories": categories}} for name in names]
        if path == "/v1/annotation-queues" and method == "POST":
            writes.append(path)
            return {"id": queue_id, "tenant_id": workspace, "name": QUEUE_NAME, "rubric_items": data["rubric_items"]}
        pytest.fail(f"Unexpected request: {method} {path}")

    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", workspace)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://eu.api.smith.langchain.com")
    monkeypatch.setattr(HostedReview, "call", lambda self, *args, **kwargs: call(*args, **kwargs))
    assert HostedReview().queue() == queue_id
    assert writes == ["/v1/annotation-queues"]


def test_evaluation_preserves_established_parent_permissions(tmp_path):
    import stat

    from src.eval_reports import collect_run, save_run

    parent = tmp_path / "existing"
    parent.mkdir()
    parent.chmod(0o755)
    run = collect_run(CASES, "offline-fixture", lambda case: case["expected"])
    directory = parent / "run"
    save_run(directory, run)
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_import_rejects_conflicting_human_labels(monkeypatch):
    from src.eval_hosted import HostedReview

    run_id = str(uuid4())
    hosted = HostedReview.__new__(HostedReview)
    monkeypatch.setattr(hosted, "verify_receipt", lambda *_: [{"id": run_id, "name": "case"}])
    monkeypatch.setattr(hosted, "call", lambda *args, **kwargs: [
        {"key": "xero_human_supplier", "score": score, "run_id": run_id, "feedback_source": {"type": "app"}}
        for score in (0, 1)
    ])
    with pytest.raises(ValueError, match="exactly one human grade"):
        hosted.import_labels({}, {})


def test_export_requires_frozen_synthetic_observations_and_exact_approval(monkeypatch, tmp_path):
    from src.eval_reports import collect_run, save_run
    monkeypatch.setenv("XERO_AUDIT_EVAL_BACKEND", "langsmith")
    request = Mock(side_effect=AssertionError("Unexpected network call"))
    monkeypatch.setattr("httpx.request", request)
    run = collect_run(CASES, "openai/synthetic-test", lambda case: case["expected"])
    path = save_run(tmp_path / "run", run)
    runner = CliRunner()
    preview = runner.invoke(cli, ["eval", "--export", str(path), "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "approval_digest" in preview.output
    denied = runner.invoke(cli, ["eval", "--export", str(path), "--approve", "wrong"])
    assert denied.exit_code == 1
    assert "digest" in denied.output
    request.assert_not_called()


def test_hosted_dataset_refuses_unreviewed_inputs(monkeypatch):
    from src.eval_hosted import HostedReview, build_payload
    from src.eval_reports import collect_run
    workspace, dataset = str(uuid4()), str(uuid4())
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", workspace)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://eu.api.smith.langchain.com")
    payload = build_payload(collect_run(CASES, "openai/synthetic-test", lambda case: case["expected"]))
    request = Mock(side_effect=[
        {"tenant_id": workspace}, [{"id": dataset, "name": payload["dataset_name"]}],
        [{"inputs": {"unexpected": True}, "outputs": {}}],
    ])
    monkeypatch.setattr(HostedReview, "call", request)
    hosted = HostedReview()
    with pytest.raises(ValueError, match="differs from the synthetic fixtures"):
        hosted.upload(payload)
    assert all(call.args[0] == "GET" for call in request.call_args_list)


def test_wrong_workspace_blocks_content_access(monkeypatch):
    from src.eval_hosted import HostedReview
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", str(uuid4()))
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://eu.api.smith.langchain.com")
    request = Mock(return_value={"tenant_id": str(uuid4())})
    monkeypatch.setattr(HostedReview, "call", request)
    with pytest.raises(ValueError, match="identity mismatch"):
        HostedReview()
    request.assert_called_once_with("GET", "/v1/workspaces/current/stats")


def test_hosted_export_queue_and_import_are_replayable(monkeypatch, tmp_path):
    from src.eval_hosted import RUBRIC, HostedReview, build_payload, save_result
    from src.eval_reports import collect_run

    workspace, dataset, experiment, queue_id = (str(uuid4()) for _ in range(4))
    payload = build_payload(collect_run(CASES, "openai/synthetic-test", lambda case: case["expected"]))
    rows = [{
        "id": str(uuid4()), "name": item["run_name"], "project_id": experiment,
        "start_time": item["start_time"], "inputs": item["inputs"], "outputs": item["actual_outputs"],
        "feedback_stats": {score["key"]: {"n": 1, "avg": score["score"]} for score in item["evaluation_scores"]},
    } for item in payload["results"]]
    writes = []
    queued = set()
    labelled = False

    def call(method, path, *, data=None, params=None):
        if path == "/v1/workspaces/current/stats":
            return {"tenant_id": workspace}
        if path == "/v1/datasets":
            return [{"id": dataset, "name": payload["dataset_name"]}] if "upload" in writes else []
        if path == "/v1/examples":
            return [{"inputs": item["inputs"], "outputs": item["expected_outputs"]} for item in payload["results"]]
        if path == "/v2/sessions":
            return {"items": [{
                "id": experiment, "name": payload["experiment_name"], "tenant_id": workspace,
                "reference_dataset_id": dataset, "extra": {"metadata": payload["experiment_metadata"]},
            }] if "upload" in writes else []}
        if path == "/v1/datasets/upload-experiment":
            assert data == payload
            writes.append("upload")
            return {}
        if path == "/v2/runs/query":
            return {"items": rows}
        if path == "/v1/annotation-queues":
            return [{"id": queue_id}]
        if path == "/v1/feedback-configs" and method == "GET":
            return [{"feedback_key": f"xero_human_{field}", "tenant_id": workspace,
                     "feedback_config": {"type": "categorical", "categories": [
                         {"value": 1, "label": "Pass"}, {"value": 0, "label": "Fail"}, {"value": 2, "label": "N/A"},
                     ]}} for field in RUBRIC]
        if path == f"/v1/annotation-queues/{queue_id}":
            from src.eval_hosted import QUEUE_NAME
            return {"id": queue_id, "tenant_id": workspace, "name": QUEUE_NAME,
                    "rubric_items": [{"feedback_key": f"xero_human_{field}"} for field in RUBRIC]}
        if path.endswith("/queues"):
            return [{"id": queue_id}] if path.split("/")[-2] in queued else []
        if path == "/v1/feedback":
            return [
                {"key": f"xero_human_{field}", "score": 1, "run_id": params["run"],
                 "feedback_source": {"type": "app"}, "comment": "Reviewed synthetic evidence"}
                for field in RUBRIC
            ] if labelled else []
        if path == f"/v1/platform/annotation-queues/{queue_id}/items":
            assert params == {"extend_trace_retention": "false"}
            queued.update(item["run_id"] for item in data["items"])
            writes.append("enqueue")
            return {}
        raise AssertionError(path)

    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", workspace)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://eu.api.smith.langchain.com")
    monkeypatch.setattr(HostedReview, "call", lambda self, *args, **kwargs: call(*args, **kwargs))
    hosted = HostedReview()
    receipt = hosted.upload(payload)
    assert hosted.upload(payload) == receipt
    assert hosted.enqueue(receipt, payload) == len(CASES)
    assert hosted.enqueue(receipt, payload) == 0
    labelled = True
    labels = hosted.import_labels(receipt, payload)
    assert len(labels["cases"]) == len(CASES)
    path = tmp_path / "labels.json"
    save_result(path, labels)
    save_result(path, labels)
    assert writes == ["upload", "enqueue"]


def test_both_targets_score_equivalent_amounts():
    result = audit_eval.score_case({"amount": "100.00", "tax": "NONE"}, {"amount": "100", "tax": "INPUT2"})

    assert result == [{"key": "amount", "score": True}, {"key": "tax", "score": False}]

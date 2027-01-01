"""Check the dependency directions that let us add sales providers independently."""

import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parents[1]


def iter_imported_names(path: Path) -> Iterator[tuple[int, str]]:
    package = ".".join(path.relative_to(APP_ROOT).parts[:-1])
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.name)
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Import):
            for name in statement.names:
                yield statement.lineno, name.name
        elif isinstance(statement, ast.ImportFrom):
            source = statement.module or ""
            if statement.level:
                source = resolve_name("." * statement.level + source, package)
            for name in statement.names:
                yield statement.lineno, f"{source}.{name.name}"


@pytest.mark.parametrize(
    "paths, forbidden",
    [
        (
            ("src/sales/models.py", "src/sales/journals.py"),
            (
                "click", "httpx", "src.commands", "src.currency", "src.sales.inputs",
                "src.sales.provider_contracts", "src.sales.providers", "src.sales.workflows", "src.sales.xero_drafts",
                "src.xero_client",
            ),
        ),
        (
            ("src/sales/provider_contracts.py",),
            ("click", "httpx", "src"),
        ),
        (
            ("src/sales/workflows.py",),
            ("click", "langgraph", "src.commands", "src.sales.providers", "src.sales.review_graph", "src.xero_client"),
        ),
        (
            ("src/sales/review_graph.py",),
            ("click", "src.commands", "src.sales.providers", "src.sales.xero_drafts", "src.xero_client"),
        ),
        (
            ("src/sales/previews.py",),
            (
                "click", "httpx", "src.commands", "src.currency", "src.sales.inputs",
                "src.sales.journals", "src.sales.providers", "src.sales.workflows",
                "src.sales.xero_drafts", "src.xero_client",
            ),
        ),
        (
            ("src/sales/inputs.py",),
            (
                "click", "httpx", "src.commands", "src.currency", "src.sales.providers",
                "src.sales.workflows", "src.sales.xero_drafts", "src.xero_client",
            ),
        ),
        (
            ("src/sales/xero_drafts.py",),
            ("click", "src.commands", "src.sales.providers"),
        ),
        (
            ("src/sales/providers/*.py",),
            (
                "click", "src.commands", "src.sales.inputs", "src.sales.journals",
                "src.sales.workflows", "src.sales.xero_drafts", "src.xero_client",
            ),
        ),
        (
            ("src/sales/providers/polar_payout_csv.py",),
            ("httpx", "src.sales.providers.polar"),
        ),
        (
            ("src/commands/sales.py",),
            ("src.sales.providers", "src.sales.xero_drafts", "src.xero_client"),
        ),
    ],
    ids=[
        "journal-calculation", "provider-contracts", "workflow", "review-graph", "preview-records",
        "local-inputs", "xero-writer", "provider", "polar-csv", "click",
    ],
)
def test_sales_dependencies_follow_module_boundaries(paths, forbidden):
    violations = []
    for pattern in paths:
        matching_paths = sorted(APP_ROOT.glob(pattern))
        assert matching_paths, f"Missing sales architecture target: {pattern}"
        for path in matching_paths:
            for line, name in iter_imported_names(path):
                if is_forbidden_import(path.relative_to(APP_ROOT).as_posix(), name, forbidden):
                    violations.append(f"{path.relative_to(APP_ROOT)}:{line} imports {name}")
    assert not violations, "\n".join(violations)


def is_forbidden_import(path: str, name: str, forbidden: tuple[str, ...]) -> bool:
    if path == "src/commands/sales.py" and name == "src.sales.providers.PROVIDERS":
        return False
    if path == "src/sales/provider_contracts.py" and (
        name == "src.sales.models" or name.startswith("src.sales.models.")
    ):
        return False
    # Access through a parent package can bypass a restriction on the submodule.
    if name in {"src", "src.*", "src.sales", "src.sales.*"}:
        return True
    return any(name == module or name.startswith(f"{module}.") for module in forbidden)

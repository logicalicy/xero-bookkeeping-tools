"""Read local sales settings and payout files within the project."""

import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import SalesSettings

LOCAL = Path(__file__).resolve().parents[2] / ".local"
MAX_CSV_SIZE = 25_000_000

_SETTINGS_ERROR_MESSAGES = {
    "missing_file": "Create .local/sales.json with your approved accounting settings.",
    "invalid_file": "Invalid .local/sales.json. Check the documented settings.",
    "missing_text_value": "Every sales setting except show_on_cash_basis must be a non-empty string.",
    "invalid_cash_basis": "Set show_on_cash_basis to true or false.",
    "unsupported_fee_or_fx_method": "Choose the approved fee treatment and ECB exchange-rate method.",
    "unsupported_base_currency": "This release supports GBP, USD or EUR as the Xero base currency.",
    "overlapping_accounts": "Sales, fees and clearing need separate Xero accounts.",
    "invalid_timezone": "Choose a valid IANA timezone in .local/sales.json.",
}


def _validate_local_path(path: Path) -> None:
    relative_parts = path.relative_to(LOCAL).parts
    path_component = LOCAL
    for part in ("", *relative_parts):
        path_component = path_component / part
        if path_component.is_symlink():
            raise ValueError("Use a regular file inside the project’s .local directory.")


def read_payout_csv(provider: str, filename: Path) -> bytes:
    inbox = LOCAL / "imports" / provider / "payouts"
    if filename == Path(filename.name):
        filename = inbox / filename
    filename = Path(os.path.abspath(filename))
    if filename.parent != inbox or filename.suffix.lower() != ".csv":
        raise ValueError(f"Choose a CSV in .local/imports/{provider}/payouts/.")
    _validate_local_path(filename)
    if not filename.is_file() or filename.stat().st_size > MAX_CSV_SIZE:
        raise ValueError("Choose an existing payout CSV of no more than 25 MB.")
    return filename.read_bytes()


def load_settings(*, required: bool) -> SalesSettings | None:
    settings_path = LOCAL / "sales.json"
    _validate_local_path(settings_path)
    if not required and not settings_path.is_file():
        return None
    try:
        settings = SalesSettings(**json.loads(settings_path.read_text(encoding="utf-8")))
    except FileNotFoundError as exc:
        raise ValueError(_SETTINGS_ERROR_MESSAGES["missing_file"]) from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(_SETTINGS_ERROR_MESSAGES["invalid_file"]) from exc
    _validate_setting_types(settings)
    _validate_accounting_settings(settings)
    return settings


def _validate_setting_types(settings: SalesSettings) -> None:
    text_settings = {
        key: value for key, value in vars(settings).items() if key != "show_on_cash_basis"
    }
    if any(not isinstance(value, str) or not value.strip() for value in text_settings.values()):
        raise ValueError(_SETTINGS_ERROR_MESSAGES["missing_text_value"])
    if not isinstance(settings.show_on_cash_basis, bool):
        raise ValueError(_SETTINGS_ERROR_MESSAGES["invalid_cash_basis"])


def _validate_accounting_settings(settings: SalesSettings) -> None:
    if settings.fee_treatment not in {"expense", "reduce_sales"} or settings.fx_method != "ecb":
        raise ValueError(_SETTINGS_ERROR_MESSAGES["unsupported_fee_or_fx_method"])
    if settings.base_currency not in {"GBP", "USD", "EUR"}:
        raise ValueError(_SETTINGS_ERROR_MESSAGES["unsupported_base_currency"])
    account_codes = {settings.sales_account, settings.clearing_account, settings.fees_account}
    if len(account_codes) != 3:
        raise ValueError(_SETTINGS_ERROR_MESSAGES["overlapping_accounts"])
    try:
        ZoneInfo(settings.timezone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(_SETTINGS_ERROR_MESSAGES["invalid_timezone"]) from exc

"""Explicit capabilities for each registered sales provider."""

from ..provider_contracts import ProviderRegistration
from .polar import Polar

PROVIDERS = {
    "polar": ProviderRegistration(month=Polar.create_monthly_reader, payout_csv=Polar.create_payout_csv_reader),
}

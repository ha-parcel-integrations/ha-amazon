"""Tests for the shared device info."""

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_orders.const import DOMAIN
from custom_components.amazon_orders.device import build_device_info


def test_account_details_stay_out_of_the_device_name():
    entry = MockConfigEntry(
        domain=DOMAIN, title="amazon.de · Jane Doe", data={"country": "amazon.de"}
    )
    assert build_device_info(entry)["name"] == "Amazon (amazon.de)"

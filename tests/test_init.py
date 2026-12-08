"""Tests for Amazon setup and unload."""

import asyncio
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_orders.account.errors import (
    AmazonApiError,
    AmazonAuthError,
)
from custom_components.amazon_orders.const import (
    CONF_COUNTRY,
    CONF_DEVICE_SERIAL,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)

from .payloads import ACTIVE_CODE, COUNTRY, active_record

PARCELS = (
    "custom_components.amazon_orders.account.client.AmazonClient.async_get_parcels"
)


def _entry(country: str = COUNTRY) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=country,
        unique_id=country,
        data={
            CONF_COUNTRY: country,
            CONF_REFRESH_TOKEN: "refresh",
            CONF_DEVICE_SERIAL: "SERIAL",
        },
    )


async def test_setup_and_unload(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    with patch(PARCELS, new=AsyncMock(return_value=[active_record()])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED

    incoming = hass.states.get("sensor.amazon_amazon_nl_incoming_parcels")
    assert incoming is not None
    assert incoming.state == "1"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_two_countries_set_up_independently(hass):
    first, second = _entry(), _entry("amazon.de")
    first.add_to_hass(hass)
    second.add_to_hass(hass)

    with patch(PARCELS, new=AsyncMock(return_value=[])):
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()

    assert second.state is ConfigEntryState.LOADED

    # #42: each device links to its own storefront's orders.
    devices = dr.async_get(hass)
    for entry in (first, second):
        device = next(
            d
            for d in dr.async_entries_for_config_entry(devices, entry.entry_id)
            if (DOMAIN, entry.entry_id) in d.identifiers
        )
        assert device is not None
        assert device.configuration_url == (
            f"https://www.{entry.data[CONF_COUNTRY]}/your-orders/orders"
        )

    assert first.runtime_data.client is not second.runtime_data.client
    assert first.runtime_data.session is not second.runtime_data.session
    assert first.runtime_data.client._domain == "amazon.nl"
    assert second.runtime_data.client._domain == "amazon.de"


async def test_rejected_sign_in_starts_reauth(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    with patch(PARCELS, new=AsyncMock(side_effect=AmazonAuthError("HTTP 400"))):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(
        flow["context"]["source"] == "reauth"
        for flow in hass.config_entries.flow.async_progress()
    )


@pytest.mark.parametrize(
    "error",
    [AmazonApiError("HTTP 500"), aiohttp.ClientError("boom")],
)
async def test_outage_retries_instead_of_reauth(hass, error):
    """A 5xx must retry with backoff — never push the user into reauth."""
    entry = _entry()
    entry.add_to_hass(hass)

    with patch(PARCELS, new=AsyncMock(side_effect=error)):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()


async def test_failed_platform_setup_closes_the_session(hass):
    """Every failed-setup path must close the per-entry session, or each retry
    leaks one."""
    entry = _entry()
    entry.add_to_hass(hass)

    with (
        patch(PARCELS, new=AsyncMock(return_value=[active_record()])),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(side_effect=RuntimeError("platform blew up")),
        ),
        patch("aiohttp.ClientSession.close", new=AsyncMock()) as close,
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    close.assert_awaited()


async def test_per_parcel_sensor_spawn_and_remove(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    parcels = AsyncMock(return_value=[active_record()])
    with patch(PARCELS, new=parcels):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        registry = er.async_get(hass)
        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{ACTIVE_CODE}"
        )

        # The next poll returns a different parcel: the summary sensor spawns a
        # new per-parcel sensor and removes the stale one via the registry.
        parcels.return_value = [active_record("AMZNL000000000222")]
        await entry.runtime_data.coordinator.async_request_refresh()
        await hass.async_block_till_done()

        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_AMZNL000000000222"
        )
        assert (
            registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_{ACTIVE_CODE}"
            )
            is None
        )


async def test_stale_parcel_sensors_are_swept_on_setup(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stale = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_AMZNL000000009999",
        config_entry=entry,
    )

    with patch(PARCELS, new=AsyncMock(return_value=[active_record()])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert registry.async_get(stale.entity_id) is None


async def test_pickup_sensors_are_registered_and_not_swept(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    restored = {
        suffix: registry.async_get_or_create(
            "sensor", DOMAIN, f"{entry.entry_id}_{suffix}", config_entry=entry
        ).entity_id
        for suffix in ("en_route_to_pickup_point", "awaiting_pickup")
    }

    with patch(PARCELS, new=AsyncMock(return_value=[active_record()])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    for suffix, entity_id in restored.items():
        assert registry.async_get(entity_id) is not None, suffix
        assert hass.states.get(entity_id).state == "0", suffix


async def test_unload_keeps_the_session_when_platforms_refuse_to_unload(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(PARCELS, new=AsyncMock(return_value=[])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        new=AsyncMock(return_value=False),
    ):
        assert not await hass.config_entries.async_unload(entry.entry_id)

    assert not entry.runtime_data.session.closed
    await entry.runtime_data.coordinator.async_shutdown()
    await entry.runtime_data.session.close()


async def test_unreadable_line_is_not_counted_by_the_incoming_sensor(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    unreadable = active_record("AMZNL000000000777")
    unreadable.update(
        tracking_id=None,
        track_path=None,
        milestone=None,
        events=[],
        order_status="Gibberish",
        shipment_id="SHIPunread1",
    )

    with patch(PARCELS, new=AsyncMock(return_value=[active_record(), unreadable])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get("sensor.amazon_amazon_nl_incoming_parcels").state == "1"


AUTH = "custom_components.amazon_orders"


async def _remove(hass, entry):
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert hass.config_entries.async_get_entry(entry.entry_id) is None


async def test_removal_deregisters_the_device(hass):
    with (
        patch(f"{AUTH}.refresh_access_token", AsyncMock(return_value="tok")) as refresh,
        patch(f"{AUTH}.deregister_device", AsyncMock(return_value=True)) as dereg,
    ):
        await _remove(hass, _entry())

    assert refresh.await_args.args[1:] == (COUNTRY, "refresh")
    assert dereg.await_args.args[1:] == (COUNTRY, "tok")


async def test_removal_survives_a_refused_deregistration(hass, caplog):
    caplog.set_level("DEBUG")
    with (
        patch(f"{AUTH}.refresh_access_token", AsyncMock(return_value="tok")),
        patch(f"{AUTH}.deregister_device", AsyncMock(return_value=False)),
    ):
        await _remove(hass, _entry())

    assert "did not accept" in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        AmazonAuthError("HTTP 401"),
        AmazonApiError("HTTP 500"),
        aiohttp.ServerDisconnectedError(),
        TimeoutError(),
    ],
    ids=["rejected", "outage", "network", "timeout"],
)
async def test_removal_survives_a_failed_token_refresh(hass, error):
    with (
        patch(f"{AUTH}.refresh_access_token", AsyncMock(side_effect=error)),
        patch(f"{AUTH}.deregister_device", AsyncMock()) as dereg,
    ):
        await _remove(hass, _entry())

    dereg.assert_not_awaited()


async def test_removal_survives_a_network_error_on_deregister(hass):
    with (
        patch(f"{AUTH}.refresh_access_token", AsyncMock(return_value="tok")),
        patch(
            f"{AUTH}.deregister_device",
            AsyncMock(side_effect=aiohttp.ServerDisconnectedError()),
        ),
    ):
        await _remove(hass, _entry())


async def test_removal_gives_up_after_the_timeout(hass):
    async def hang(*_):
        await asyncio.sleep(60)

    with (
        patch(f"{AUTH}.DEREGISTER_TIMEOUT", 0.01),
        patch(f"{AUTH}.refresh_access_token", hang),
    ):
        await _remove(hass, _entry())


async def test_removal_without_a_refresh_token_skips_amazon(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, title=COUNTRY, unique_id=COUNTRY, data={CONF_COUNTRY: COUNTRY}
    )
    with patch(f"{AUTH}.refresh_access_token", AsyncMock()) as refresh:
        await _remove(hass, entry)

    refresh.assert_not_awaited()

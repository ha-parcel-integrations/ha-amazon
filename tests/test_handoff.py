"""Tests for handing parcels over to the suite's carrier integrations."""

import logging
from unittest.mock import AsyncMock, patch

import voluptuous as vol
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_orders.const import (
    CONF_COUNTRY,
    CONF_DEVICE_SERIAL,
    CONF_HAND_OFF,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from custom_components.amazon_orders.handoff import HandOff, issue_id

from .payloads import (
    ACTIVE_CODE,
    COUNTRY,
    active_record,
    delivered_record,
    untracked_record,
)

PARCELS = (
    "custom_components.amazon_orders.account.client.AmazonClient.async_get_parcels"
)
DRAGONFLY_CODE = ACTIVE_CODE
DHL_CODE = "AMZNL000000000003"
CONTENTS = "Example Widget, Blue"


def _record(code: str = ACTIVE_CODE, carrier_code: str | None = "DRAGONFLY") -> dict:
    record = active_record(code)
    record["carrier_code"] = carrier_code
    return record


def _entry(**options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=COUNTRY,
        unique_id=COUNTRY,
        data={
            CONF_COUNTRY: COUNTRY,
            CONF_REFRESH_TOKEN: "refresh",
            CONF_DEVICE_SERIAL: "SERIAL",
        },
        options=options,
    )


def _register(
    hass,
    domain: str,
    service: str,
    error: Exception | None = None,
    schema: vol.Schema | None = None,
):
    """Stand in for a carrier integration's service; returns the call log."""
    calls: list[dict] = []

    async def handler(call):
        calls.append(dict(call.data))
        if error is not None:
            raise error

    hass.services.async_register(domain, service, handler, schema=schema)
    return calls


async def _setup(hass, records, **options):
    entry = _entry(**options)
    entry.add_to_hass(hass)
    fetch = AsyncMock(return_value=records)
    with patch(PARCELS, new=fetch):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, fetch


async def _refresh(hass, entry, fetch, records):
    fetch.return_value = records
    with patch(PARCELS, new=fetch):
        await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


def _incoming(hass) -> str:
    return hass.states.get("sensor.amazon_amazon_nl_incoming_parcels").state


async def test_a_parcel_is_handed_off_once_and_hidden_here(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])

    assert track == [{"tracking_code": DRAGONFLY_CODE, "contents": CONTENTS}]
    assert _incoming(hass) == "0"

    # Remembered, so the next poll neither calls the service nor shows it again.
    await _refresh(hass, entry, fetch, [_record()])
    assert len(track) == 1
    assert _incoming(hass) == "0"


async def test_each_carrier_gets_its_own_service_call(hass):
    dragonfly = _register(hass, "dragonfly", "track_parcel")
    dhl = _register(hass, "dhl", "track_parcel")
    colis = _register(hass, "colis_prive", "track_parcel")
    await _setup(
        hass,
        [
            _record(DRAGONFLY_CODE),
            _record(DHL_CODE, "DHL_CONNECT"),
            _record("AMZNL000000000004", "COLIS_PRIVE_BELU"),
        ],
    )
    assert [c["tracking_code"] for c in dragonfly] == [DRAGONFLY_CODE]
    assert [c["tracking_code"] for c in dhl] == [DHL_CODE]
    assert [c["tracking_code"] for c in colis] == ["AMZNL000000000004"]


async def test_a_bpost_parcel_goes_to_bpost_whatever_amazon_s_casing(hass):
    bpost = _register(hass, "bpost", "track_parcel")
    await _setup(
        hass,
        [_record("AMZNL000000000006", "BPOST"), _record("AMZNL000000000007", "Bpost")],
    )
    assert [c["tracking_code"] for c in bpost] == [
        "AMZNL000000000006",
        "AMZNL000000000007",
    ]
    assert _incoming(hass) == "0"


async def test_a_bpost_account_raises_no_issue_and_keeps_the_parcel_here(hass):
    MockConfigEntry(domain="bpost").add_to_hass(hass)
    await _setup(hass, [_record("AMZNL000000000006", "BPOST")])

    # The account lists the parcel itself; the aggregator de-duplicates.
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id("bpost")) is None
    assert _incoming(hass) == "1"


async def test_a_usps_parcel_goes_to_usps(hass):
    usps = _register(hass, "usps", "track_parcel")
    await _setup(hass, [_record("9400100000000000000001", "USPS")])
    assert usps == [{"tracking_code": "9400100000000000000001", "contents": CONTENTS}]
    assert _incoming(hass) == "0"


async def test_an_equick_parcel_goes_to_equick(hass):
    # #89: amazon.de names Equick as the carrier.
    equick = _register(hass, "equick", "track_parcel")
    await _setup(hass, [_record("EQKPT0000000000YQ", "Equick")])
    assert equick == [{"tracking_code": "EQKPT0000000000YQ", "contents": CONTENTS}]
    assert _incoming(hass) == "0"


async def test_a_poste_italiane_parcel_goes_to_poste_italiane(hass):
    # #110: amazon.it names Poste Italiane in the header.
    poste = _register(hass, "poste_italiane", "track_parcel")
    await _setup(hass, [_record("XX000000000IT", "POSTE_ITALIANE")])
    assert poste == [{"tracking_code": "XX000000000IT", "contents": CONTENTS}]
    assert _incoming(hass) == "0"


async def test_an_airmee_parcel_stays_listed_here(hass):
    # #126: airmee takes a tracking-link token, not the id Amazon gives.
    airmee = _register(hass, "airmee", "track_parcel")
    await _setup(hass, [_record("XX000000000", "Airmee")])
    assert airmee == []
    assert _incoming(hass) == "1"


async def test_a_royal_mail_parcel_stays_listed_here(hass):
    # #85: no integration can look a Royal Mail code up.
    await _setup(hass, [_record("XX000000000GB", "Royal")])
    assert _incoming(hass) == "1"


async def test_a_yunexpress_parcel_goes_to_yunexpress(hass):
    # #29: amazon.ca names YunExpress as the carrier.
    yun = _register(hass, "yunexpress", "track_parcel")
    await _setup(hass, [_record("YT0000000000000000", "YunExpress")])
    assert yun == [{"tracking_code": "YT0000000000000000", "contents": CONTENTS}]
    assert _incoming(hass) == "0"


async def test_a_la_poste_parcel_goes_to_laposte(hass):
    # #74: amazon.fr names La Poste in the header, so it is no guess.
    laposte = _register(hass, "laposte", "track_parcel")
    await _setup(hass, [_record("6A00000000001", "LA_POSTE")])
    assert laposte == [{"tracking_code": "6A00000000001", "contents": CONTENTS}]
    assert _incoming(hass) == "0"


async def test_amazon_fr_colis_prive_id_is_split_into_number_and_postcode(hass):
    # amazon.fr's id already ends with the delivery postcode, which colis_prive
    # would otherwise append a second time.
    colis = _register(hass, "colis_prive", "track_parcel")
    await _setup(hass, [_record("51005800000175001", "COLIS_PRIVE_BELU")])
    assert colis == [
        {
            "tracking_code": "510058000001",
            "country": "fr",
            "postal_code": "75001",
            "contents": CONTENTS,
        }
    ]
    assert _incoming(hass) == "0"


async def test_a_belgian_colis_prive_id_names_belgium_on_amazon_com_be(hass):
    colis = _register(hass, "colis_prive", "track_parcel")
    record = _record("5100580000014000", "COLIS_PRIVE_BELU")
    record["domain"] = "amazon.com.be"
    await _setup(hass, [record])
    assert colis == [
        {
            "tracking_code": "510058000001",
            "postal_code": "4000",
            "country": "be",
            "contents": CONTENTS,
        }
    ]


async def test_a_b_marked_belgian_colis_prive_id_drops_the_b(hass):
    # #118: amazon.com.be writes "B" before the postcode; sent whole, the
    # postcode reached Colis Privé twice and the parcel read as not found.
    colis = _register(hass, "colis_prive", "track_parcel")
    record = _record("510058000001B4000", "COLIS_PRIVE_BELU")
    record["domain"] = "amazon.nl"
    await _setup(hass, [record])
    assert colis == [
        {
            "tracking_code": "510058000001",
            "postal_code": "4000",
            "country": "be",
            "contents": CONTENTS,
        }
    ]


async def test_a_four_digit_postcode_off_amazon_com_be_names_no_country(hass):
    colis = _register(hass, "colis_prive", "track_parcel")
    record = _record("5100580000011000", "COLIS_PRIVE_BELU")
    record["domain"] = "amazon.nl"
    await _setup(hass, [record])
    assert colis == [
        {
            "tracking_code": "510058000001",
            "postal_code": "1000",
            "contents": CONTENTS,
        }
    ]


async def test_a_plain_dpd_parcel_goes_to_dpd_without_an_issue(hass):
    # #73: amazon.fr's plain DPD; DPD only takes codes onto a myDPD account.
    dpd = _register(hass, "dpd", "track_parcel")
    await _setup(hass, [_record("01234567890123", "DPD")])
    assert dpd == [{"tracking_code": "01234567890123", "contents": CONTENTS}]
    assert _incoming(hass) == "0"


async def test_dpd_without_its_service_raises_no_issue(hass):
    await _setup(hass, [_record("01234567890123", "DPD")])
    assert not ir.async_get(hass).issues
    assert _incoming(hass) == "1"


async def test_dpd_germany_is_handed_off_to_dpd(hass):
    dpd = _register(hass, "dpd", "track_parcel")
    await _setup(hass, [_record("01234567890123", "DPDDE")])
    assert [call["tracking_code"] for call in dpd] == ["01234567890123"]
    assert _incoming(hass) == "0"


async def test_dpd_germany_without_its_service_raises_no_issue(hass):
    await _setup(hass, [_record("01234567890123", "DPDDE")])
    assert not ir.async_get(hass).issues
    assert _incoming(hass) == "1"


async def test_usps_without_its_service_raises_no_issue(hass):
    # Only an API Tracking entry takes codes; an inbox-only user is not nagged.
    MockConfigEntry(domain="usps").add_to_hass(hass)
    entry, fetch = await _setup(hass, [_record("9400100000000000000001", "USPS")])
    await _refresh(hass, entry, fetch, [_record("9400100000000000000001", "USPS")])
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id("usps")) is None
    assert _incoming(hass) == "1"


async def test_a_guessed_carrier_is_shown_here_not_handed_off(hass):
    laposte = _register(hass, "laposte", "track_parcel")
    record = _record("6A00000000001", "LA_POSTE")
    record["carrier_guessed"] = True
    await _setup(hass, [record])
    assert laposte == []
    assert _incoming(hass) == "1"
    assert not ir.async_get(hass).issues


async def test_missing_carrier_raises_one_issue_per_carrier_domain(hass):
    entry, fetch = await _setup(
        hass,
        [
            _record(DRAGONFLY_CODE),
            _record("AMZNL000000000004"),
            _record(DHL_CODE, "DHL_CONNECT"),
        ],
    )
    registry = ir.async_get(hass)

    # Two Dragonfly parcels, one issue; the parcels stay listed here.
    assert registry.async_get_issue(DOMAIN, issue_id("dragonfly")) is not None
    assert registry.async_get_issue(DOMAIN, issue_id("dhl")) is not None
    assert registry.async_get_issue(DOMAIN, issue_id("colis_prive")) is None
    issue = registry.async_get_issue(DOMAIN, issue_id("dragonfly"))
    assert issue.learn_more_url == (
        "https://ha-parcel-integrations.github.io/carriers/#dragonfly"
    )
    assert issue.translation_placeholders["carrier"] == "Dragonfly"
    assert not issue.is_fixable
    assert _incoming(hass) == "3"

    # Parcels going away does not clear it (an ignored issue must stay ignored).
    await _refresh(hass, entry, fetch, [])
    assert registry.async_get_issue(DOMAIN, issue_id("dragonfly")) is not None

    # It clears when the carrier's service appears, and the parcel moves over.
    track = _register(hass, "dragonfly", "track_parcel")
    await _refresh(hass, entry, fetch, [_record(DRAGONFLY_CODE)])
    assert registry.async_get_issue(DOMAIN, issue_id("dragonfly")) is None
    assert registry.async_get_issue(DOMAIN, issue_id("dhl")) is not None
    assert track == [{"tracking_code": DRAGONFLY_CODE, "contents": CONTENTS}]


async def test_an_account_integration_covering_the_carrier_raises_no_issue(hass):
    MockConfigEntry(domain="dhl_nl").add_to_hass(hass)
    await _setup(hass, [_record(DHL_CODE, "DHL_CONNECT")])

    # No hand-off possible, but dhl_nl already lists the parcel: nothing to fix.
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id("dhl")) is None
    assert _incoming(hass) == "1"


async def test_a_carrier_outside_the_table_is_left_alone(hass):
    """An account-based carrier (no track_parcel) or an unknown one: no call, no issue."""
    entry, _ = await _setup(
        hass, [_record(carrier_code="POSTNL"), _record("AMZNL000000000005", "NOVEL")]
    )
    assert not ir.async_get(hass).issues
    assert _incoming(hass) == "2"
    assert entry.runtime_data.coordinator.handoff._handed == {}


async def test_amazon_logistics_and_stand_in_barcodes_are_never_handed_off(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    stand_in = untracked_record()
    stand_in["carrier_code"] = "DRAGONFLY"
    stand_in["order_status"] = "Shipped"
    own = _record("AMZNL000000000006", None)
    await _setup(hass, [own, stand_in])

    assert track == []
    assert not ir.async_get(hass).issues


async def test_a_delivered_parcel_is_not_handed_off(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    await _setup(hass, [delivered_record()])
    assert track == []


async def test_a_refused_code_warns_once_and_stays_listed(hass, caplog):
    track = _register(
        hass, "dragonfly", "track_parcel", ServiceValidationError("not valid")
    )
    entry, fetch = await _setup(hass, [_record()])
    await _refresh(hass, entry, fetch, [_record()])

    assert len(track) == 1  # not retried until a reload
    assert _incoming(hass) == "1"
    warnings = [
        r
        for r in caplog.records
        if r.name == "custom_components.amazon_orders.handoff"
        and DRAGONFLY_CODE in r.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert "by hand" in warnings[0].getMessage()


async def test_a_carrier_schema_without_the_fields_keeps_the_poll_going(hass):
    """An older carrier release refusing ``contents`` must not fail every poll."""
    track = _register(
        hass,
        "dragonfly",
        "track_parcel",
        schema=vol.Schema({vol.Required("tracking_code"): str}),
    )
    entry, fetch = await _setup(hass, [_record()])
    await _refresh(hass, entry, fetch, [_record()])

    assert track == []
    assert entry.runtime_data.coordinator.last_update_success
    assert _incoming(hass) == "1"


async def test_a_vanished_line_is_never_untracked(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])
    assert track

    # A restart reads only part of the order list; that must not untrack.
    await _refresh(hass, entry, fetch, [])
    await _refresh(hass, entry, fetch, [_record()])
    assert untrack == []
    assert len(track) == 1
    assert _incoming(hass) == "0"


async def test_a_long_gone_code_is_forgotten(hass):
    _register(hass, "dragonfly", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])
    handoff = entry.runtime_data.coordinator.handoff

    await _refresh(hass, entry, fetch, [])
    assert DRAGONFLY_CODE in handoff._handed

    handoff._handed[DRAGONFLY_CODE]["since"] = "2020-01-01T00:00:00+00:00"
    await _refresh(hass, entry, fetch, [])
    assert handoff._handed == {}


async def test_an_old_code_still_listed_is_kept(hass):
    _register(hass, "dragonfly", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])
    handoff = entry.runtime_data.coordinator.handoff

    handoff._handed[DRAGONFLY_CODE]["since"] = "2020-01-01T00:00:00+00:00"
    await _refresh(hass, entry, fetch, [_record()])
    assert DRAGONFLY_CODE in handoff._handed


async def test_a_delivered_parcel_stays_with_the_carrier(hass):
    _register(hass, "dragonfly", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [delivered_record(DRAGONFLY_CODE)])
    assert _incoming(hass) == "0"
    assert DRAGONFLY_CODE in entry.runtime_data.coordinator.handoff._handed


async def test_turning_the_option_off_shows_parcels_again_without_untracking(hass):
    _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])
    assert _incoming(hass) == "0"

    hass.config_entries.async_update_entry(entry, options={CONF_HAND_OFF: False})
    with patch(PARCELS, new=AsyncMock(return_value=[_record()])):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert untrack == []
    assert _incoming(hass) == "1"
    assert entry.runtime_data.coordinator.handoff._handed == {}


async def test_with_the_option_off_nothing_is_handed_off(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    await _setup(hass, [_record()], **{CONF_HAND_OFF: False})
    assert track == []
    assert not ir.async_get(hass).issues
    assert _incoming(hass) == "1"


async def test_nothing_is_handed_off_before_home_assistant_started(hass, caplog):
    track = _register(hass, "dragonfly", "track_parcel")
    hass.set_state(CoreState.starting)
    entry, _ = await _setup(hass, [_record(), _record(DHL_CODE, "DHL_CONNECT")])

    # Neither a call nor an issue: the carrier's service may just be late.
    assert track == []
    assert not ir.async_get(hass).issues
    assert _incoming(hass) == "2"

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    assert track == [{"tracking_code": DRAGONFLY_CODE, "contents": CONTENTS}]
    assert _incoming(hass) == "1"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id("dhl")) is not None

    # Saving the options reloads the entry after the start listener fired.
    with patch(PARCELS, new=AsyncMock(return_value=[_record()])):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_turning_hand_off_off_takes_effect_on_the_reload(hass):
    _register(hass, "dragonfly", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])
    assert _incoming(hass) == "0"

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(PARCELS, new=fetch):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "delivered": {
                    "delivered_filter_type": "days",
                    "delivered_filter_amount": 7,
                },
                "history": {"include_history": False},
                "hand_off": {CONF_HAND_OFF: False},
                "live_tracking": {"live_tracking": False},
            },
        )
        await hass.async_block_till_done()

    assert entry.runtime_data.coordinator.handoff.enabled is False
    assert _incoming(hass) == "1"


async def test_the_remembered_codes_survive_a_reload(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    entry, _ = await _setup(hass, [_record()])
    assert len(track) == 1

    with patch(PARCELS, new=AsyncMock(return_value=[_record()])):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert len(track) == 1
    assert _incoming(hass) == "0"


async def test_the_carrier_issue_goes_with_the_last_amazon_entry(hass):
    entry, _ = await _setup(hass, [_record(DHL_CODE, "DHL_CONNECT")])
    other = MockConfigEntry(domain=DOMAIN, unique_id=f"{COUNTRY}:OTHER")
    other.add_to_hass(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id("dhl")) is not None

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id("dhl")) is not None

    assert await hass.config_entries.async_remove(other.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id("dhl")) is None


async def test_removing_the_entry_forgets_the_stored_state(hass):
    _register(hass, "dragonfly", "track_parcel")
    entry, _ = await _setup(hass, [_record()])
    handoff = HandOff(hass, entry.entry_id, entry.options)
    with patch.object(handoff._store, "async_remove", new=AsyncMock()):
        await handoff.async_remove()

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_parcel_without_contents_is_handed_off_with_the_code_only(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    record = _record()
    record["items"] = []
    await _setup(hass, [record])
    assert track == [{"tracking_code": DRAGONFLY_CODE}]


async def test_the_users_own_contents_go_with_the_hand_off(hass):
    track = _register(hass, "dragonfly", "track_parcel")
    hass.set_state(CoreState.starting)
    entry, fetch = await _setup(hass, [_record()])
    entry.runtime_data.coordinator.contents_store.async_set(
        DRAGONFLY_CODE, "Birthday present"
    )
    await _refresh(hass, entry, fetch, [_record()])
    assert track == []
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert track == [{"tracking_code": DRAGONFLY_CODE, "contents": "Birthday present"}]


# ---- A package Amazon now ships under a new tracking id ----
NEW_CODE = "TYZZZ0000000000YQ"


async def test_a_relabelled_package_untracks_its_old_code(hass, caplog):
    """Same order, shipment and package, new real tracking id: the old code goes."""
    track = _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])
    assert len(track) == 1

    caplog.set_level(logging.INFO)
    # The seller relabelled the package with a courier no integration covers.
    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])

    assert untrack == [{"tracking_code": DRAGONFLY_CODE}]
    assert _incoming(hass) == "1"  # the new code is shown here
    assert "untracked" in caplog.text

    # Forgotten: another poll calls nothing again.
    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])
    assert len(untrack) == 1


async def test_a_relabelled_package_warns_once_that_it_is_assumed(hass, caplog):
    """The ids staying the same over a relabel is unconfirmed: one WARNING, no id in it."""
    _register(hass, "dragonfly", "track_parcel")
    _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])
    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])

    warnings = [
        r
        for r in caplog.records
        if r.levelname == "WARNING" and "new tracking code" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert DRAGONFLY_CODE not in warnings[0].getMessage()
    assert NEW_CODE not in warnings[0].getMessage()


async def test_a_relabel_with_new_ids_is_surfaced_not_acted_on(hass, caplog):
    """If Amazon changed the package ids, nothing matches: one WARNING, no untrack."""
    _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])

    moved = _record(NEW_CODE, "TOPYOU")
    moved["shipment_id"] = "SHIPnew"
    await _refresh(hass, entry, fetch, [moved])
    await _refresh(hass, entry, fetch, [moved])

    assert untrack == []
    warnings = [
        r
        for r in caplog.records
        if r.levelname == "WARNING"
        and "under other shipment or package ids" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "github.com" in warnings[0].getMessage()
    assert DRAGONFLY_CODE not in warnings[0].getMessage()


async def test_a_second_package_while_the_code_is_listed_warns_nothing(hass, caplog):
    """The handed-off code still listed: a new package of the order is no hint."""
    _register(hass, "dragonfly", "track_parcel")
    _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])

    other = _record(NEW_CODE, "TOPYOU")
    other["shipment_id"] = "SHIPother"
    await _refresh(hass, entry, fetch, [_record(), other])

    assert "under other shipment or package ids" not in caplog.text


async def test_an_invalid_untrack_call_is_logged_not_raised(hass, caplog):
    """A carrier whose untrack service rejects the call (vol.Invalid) must not fail the poll."""
    _register(hass, "dragonfly", "track_parcel")
    _register(
        hass,
        "dragonfly",
        "untrack_parcel",
        error=vol.Invalid("tracking_code not tracked"),
    )
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])

    assert "did not untrack superseded code" in caplog.text
    assert _incoming(hass) == "1"


async def test_a_relabelled_package_is_handed_off_under_its_new_code(hass):
    """When the new courier is in the table too, the new code goes there."""
    dragonfly = _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    dhl = _register(hass, "dhl", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [_record(DHL_CODE, "DHL_CONNECT")])

    assert len(dragonfly) == 1
    assert untrack == [{"tracking_code": DRAGONFLY_CODE}]
    assert [c["tracking_code"] for c in dhl] == [DHL_CODE]
    assert _incoming(hass) == "0"


async def test_a_code_missing_from_the_list_is_never_untracked(hass):
    """After a restart the order list is incomplete: absence proves nothing."""
    _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [])

    assert untrack == []


async def test_another_package_of_the_same_order_untracks_nothing(hass):
    """Only the same order, shipment and package counts as the same parcel."""
    _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])

    other = _record(NEW_CODE, "TOPYOU")
    other["shipment_id"] = "SHIPother"
    await _refresh(hass, entry, fetch, [_record(), other])

    assert untrack == []


async def test_a_new_stand_in_barcode_untracks_nothing(hass):
    """A package without a real tracking id is no evidence of a new label."""
    _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry, fetch = await _setup(hass, [_record()])

    stand_in = _record(None, None)
    stand_in["tracking_id"] = None
    stand_in["barcode_source"] = "shipment_key"
    await _refresh(hass, entry, fetch, [stand_in])

    assert untrack == []


async def test_a_hand_off_stored_without_its_package_is_left_alone(hass, hass_storage):
    """Hand-offs remembered before this change carry no package key."""
    entry = _entry()
    hass_storage[f"{DOMAIN}.hand_off.{entry.entry_id}"] = {
        "version": 1,
        "key": f"{DOMAIN}.hand_off.{entry.entry_id}",
        "data": {
            "handed": {
                DRAGONFLY_CODE: {
                    "domain": "dragonfly",
                    "since": "2026-12-01T00:00:00+00:00",
                }
            }
        },
    }
    _register(hass, "dragonfly", "track_parcel")
    untrack = _register(hass, "dragonfly", "untrack_parcel")
    entry.add_to_hass(hass)
    fetch = AsyncMock(return_value=[_record(NEW_CODE, "TOPYOU")])
    with patch(PARCELS, new=fetch):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert untrack == []


async def test_a_carrier_without_untrack_is_warned_about(hass, caplog):
    """No untrack_parcel service: one warning, and the code is forgotten here."""
    _register(hass, "dragonfly", "track_parcel")
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])

    assert "no untrack_parcel service" in caplog.text
    assert _incoming(hass) == "1"


async def test_a_refused_untrack_is_logged(hass, caplog):
    """The carrier refusing the untrack is a warning, never an error."""
    _register(hass, "dragonfly", "track_parcel")
    _register(hass, "dragonfly", "untrack_parcel", error=ServiceValidationError("nope"))
    entry, fetch = await _setup(hass, [_record()])

    await _refresh(hass, entry, fetch, [_record(NEW_CODE, "TOPYOU")])

    assert "did not untrack superseded code" in caplog.text
    assert _incoming(hass) == "1"


async def test_turning_hand_off_off_clears_the_carrier_issue(hass):
    entry, _ = await _setup(hass, [_record(DHL_CODE, "DHL_CONNECT")])
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id("dhl")) is not None

    hass.config_entries.async_update_entry(entry, options={CONF_HAND_OFF: False})
    with patch(PARCELS, new=AsyncMock(return_value=[_record(DHL_CODE, "DHL_CONNECT")])):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id("dhl")) is None

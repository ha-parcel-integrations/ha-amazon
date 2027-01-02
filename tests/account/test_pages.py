"""Tests for the HTML page parsers."""

import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from custom_components.amazon_orders.account.pages import (
    _day_month,
    arrival_days,
    build_record,
    business_card_count,
    business_cards_found,
    business_history_failed,
    is_track_page_path,
    live_token_rejected,
    looks_signed_out,
    orders_chunk_link,
    page_timezone,
    parse_business_cards,
    parse_business_shell,
    parse_delivery_photo,
    parse_live_location,
    parse_order_tiles,
    parse_seller,
    parse_track_link,
)
from custom_components.amazon_orders.account.pages import (
    delivery_window as _delivery_window,
)
from custom_components.amazon_orders.account.pages import (
    parse_track_page as _parse_track_page,
)
from custom_components.amazon_orders.account.parcels import normalize_parcel
from custom_components.amazon_orders.const import ParcelStatus

from ..payloads import (
    ACTIVE_CODE,
    ACTIVE_SHIPMENT,
    BUSINESS_TOKEN,
    COUNTRY,
    DELIVERED_EVENTS,
    DELIVERED_SHIPMENT,
    DRIVER_LAT,
    DRIVER_LON,
    FAKE_MAP_TRACKING,
    FAKE_MAPS_KEY,
    FAKE_PHOTO_URL,
    FEEDBACK_PATH,
    HOME_LAT,
    LIVE_TOKEN,
    LIVE_TOKEN_REFUSED,
    ORDER_ID,
    business_card,
    business_history,
    business_order_path,
    business_shell,
    business_tracker_path,
    live_answer,
    order_details_page,
    orders_page,
    pop_page,
    progress_tracker_path,
    tile,
    track_page,
    track_path,
)

TODAY = date(2026, 10, 5)


def _resolved(name: object) -> ZoneInfo | None:
    """What the client resolves a page's zone to before parsing."""
    try:
        return ZoneInfo(name) if isinstance(name, str) and name else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def parse_track_page(page: str, today: date):
    return _parse_track_page(page, today, _resolved(page_timezone(page)))


def delivery_window(state: dict, read_at: datetime):
    return _delivery_window(state, read_at, _resolved(state.get("timezone")))


# ---------------------------------------------------------------------------
# order lines
# ---------------------------------------------------------------------------


def test_delivered_tile_is_parsed_from_its_label():
    page = orders_page(
        tile(DELIVERED_SHIPMENT, "Delivered 3 October", "Left with a neighbour")
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.order_id == ORDER_ID
    assert parsed.shipment_id == DELIVERED_SHIPMENT
    assert parsed.package_id == "1"
    assert parsed.title == "Example Widget, Blue"
    assert parsed.status_text == "Delivered 3 October"
    assert parsed.status_note == "Left with a neighbour"
    assert parsed.placed_on == date(2026, 10, 2)
    assert parsed.delivered_on == date(2026, 10, 3)
    assert parsed.delivered is True
    assert parsed.key == (ORDER_ID, DELIVERED_SHIPMENT, "1")
    assert parsed.pop_path.startswith("/-/en/your-orders/pop?")


def test_a_us_line_reads_its_month_first_dates(caplog):
    # amazon.com writes both dates month-first: "Order placed November 8, 2026,
    # Delivered November 9" (ha-amazon #32).
    page = orders_page(
        tile(
            DELIVERED_SHIPMENT,
            "Delivered November 9",
            None,
            placed="November 8, 2026",
        )
    )
    (parsed,) = parse_order_tiles(page, date(2026, 11, 10))
    assert parsed.title == "Example Widget, Blue"
    assert parsed.status_text == "Delivered November 9"
    assert parsed.placed_on == date(2026, 11, 8)
    assert parsed.delivered_on == date(2026, 11, 9)
    assert "gave no date we could read" not in caplog.text


def test_a_us_line_delivered_before_new_year_keeps_the_placed_year():
    page = orders_page(
        tile(
            DELIVERED_SHIPMENT, "Delivered January 2", None, placed="December 30, 2026"
        )
    )
    (parsed,) = parse_order_tiles(page, date(2027, 1, 5))
    assert parsed.delivered_on == date(2027, 1, 2)


def test_delivery_after_new_year_rolls_the_year_on():
    page = orders_page(
        tile(DELIVERED_SHIPMENT, "Delivered 2 January", placed="30 December 2026")
    )
    (parsed,) = parse_order_tiles(page, date(2027, 1, 5))
    assert parsed.delivered_on == date(2027, 1, 2)


def test_in_flight_tile_has_no_delivery_date():
    page = orders_page(tile(ACTIVE_SHIPMENT, "Arriving today", None))
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.status_text == "Arriving today"
    assert parsed.status_note is None
    assert parsed.delivered is False
    assert parsed.delivered_on is None


def test_label_without_a_placed_date_still_yields_its_status():
    label_less = (
        '<a class="item-card__link" '
        'href="/-/en/your-orders/pop?orderId=000-0000009-0000009&amp;shipmentId=S1" '
        'aria-label="Widget, Delivered 3 October"></a>'
    )
    (parsed,) = parse_order_tiles(label_less, TODAY)
    assert parsed.placed_on is None
    assert parsed.title == "Widget"
    assert parsed.status_text == "Delivered 3 October"
    assert parsed.delivered_on is not None


def test_unanchored_label_with_commas_in_the_title_finds_the_status():
    page = (
        '<a class="item-card__link" '
        'href="/-/en/your-orders/pop?orderId=000-0000009-0000009" '
        'aria-label="Cable, 1 m, 2 items, Delivered on 19 September, Left at door"></a>'
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.title == "Cable, 1 m, 2 items"
    assert parsed.status_text == "Delivered on 19 September"
    assert parsed.status_note == "Left at door"
    assert parsed.delivered_on is not None
    assert (parsed.delivered_on.month, parsed.delivered_on.day) == (9, 19)


def test_a_belgian_line_delivered_today_is_dated_today(caplog):
    page = orders_page(tile(DELIVERED_SHIPMENT, "Vandaag bezorgd", None))
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.delivered is True
    assert parsed.delivered_on == TODAY
    assert caplog.text == ""


def test_a_belgian_line_due_tomorrow_reads_as_in_transit(caplog):
    page = (
        '<a class="item-card__link" '
        'href="/-/nl/your-orders/pop?orderId=000-0000009-0000009&amp;shipmentId=S1" '
        'aria-label="Widget, Wordt morgen bezorgd"></a>'
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.title == "Widget"
    assert parsed.status_text == "Wordt morgen bezorgd"
    assert parsed.delivered is False
    assert "confirm it is right" not in caplog.text


def test_unanchored_label_without_a_known_status_keeps_the_whole_title():
    page = (
        '<a class="item-card__link" '
        'href="/-/en/your-orders/pop?orderId=000-0000009-0000009" '
        'aria-label="Widget, something new"></a>'
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.title == "Widget, something new"
    assert parsed.status_text == ""
    assert parsed.delivered_on is None


def test_tile_without_an_order_id_is_ignored():
    page = (
        '<a class="item-card__link" href="/-/en/your-orders/pop?x=1" '
        'aria-label="Widget"></a>'
    )
    assert parse_order_tiles(page, TODAY) == []


def test_title_with_commas_and_entities_survives():
    page = orders_page(
        tile(
            ACTIVE_SHIPMENT, "Arriving today", None, title="Cable, 1 m & plug, 2 items"
        )
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.title == "Cable, 1 m & plug, 2 items"
    assert parsed.status_text == "Arriving today"


def test_page_without_tiles_is_empty():
    assert parse_order_tiles("<html></html>", TODAY) == []


# ---------------------------------------------------------------------------
# day / month resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,reference,forward,expected",
    [
        ("3 October", TODAY, False, date(2026, 10, 3)),
        ("30 December", TODAY, False, date(2025, 12, 30)),  # would be the future
        ("2 January", date(2026, 12, 30), True, date(2027, 1, 2)),
        ("2 October 2020", TODAY, False, date(2020, 10, 2)),
        ("Saturday, 3 October", TODAY, False, date(2026, 10, 3)),
        ("31 February", TODAY, False, None),
        ("3 Oktobr", TODAY, False, None),
        # amazon.com's month-first shapes.
        ("October 3", TODAY, False, date(2026, 10, 3)),
        ("December 30", TODAY, False, date(2025, 12, 30)),  # would be the future
        ("January 2", date(2026, 12, 30), True, date(2027, 1, 2)),
        ("Oct 2, 2020", TODAY, False, date(2020, 10, 2)),
        ("Delivered Nov. 9", date(2026, 11, 10), False, date(2026, 11, 9)),
        ("February 31", TODAY, False, None),
        ("Delivered to letterbox", TODAY, False, None),
        ("Cable, 1 m, 2 items", TODAY, False, None),
        ("no date here", TODAY, False, None),
    ],
)
def test_day_month(text, reference, forward, expected):
    assert _day_month(text, reference, forward=forward) == expected


# ---------------------------------------------------------------------------
# order-line page
# ---------------------------------------------------------------------------


def test_track_link_is_found_and_unescaped():
    path = track_path(DELIVERED_SHIPMENT)
    assert parse_track_link(pop_page(path), DELIVERED_SHIPMENT) == path


def test_track_link_missing_is_none():
    assert parse_track_link(pop_page(None), DELIVERED_SHIPMENT) is None


MAP_CARD = (
    '<div class="map-attributes" data-name="JANE &amp; JOHN DOE"'
    ' data-line1="1 TEST ST" data-line2="APT 2"'
    ' data-city-state-zip="TESTVILLE, TX 75001-1234" data-country-code="US"'
    ' data-hide-address="false" data-map-type="StaticMap">'
)


def test_track_page_reads_the_ship_to_card():
    info = parse_track_page(track_page(map_card=MAP_CARD), TODAY)
    assert info.ship_to == {
        "name": "JANE & JOHN DOE",
        "line1": "1 TEST ST",
        "line2": "APT 2",
        "city_state_zip": "TESTVILLE, TX 75001-1234",
        "postal_code": "75001-1234",
    }


def test_ship_to_leaves_the_address_out_when_amazon_hides_it():
    hidden = MAP_CARD.replace('data-hide-address="false"', 'data-hide-address="true"')
    info = parse_track_page(track_page(map_card=hidden), TODAY)
    assert info.ship_to["name"] == "JANE & JOHN DOE"
    assert info.ship_to["line1"] is None
    assert info.ship_to["city_state_zip"] is None
    assert info.ship_to["postal_code"] is None


def test_ship_to_is_empty_without_a_map_card():
    assert parse_track_page(track_page(), TODAY).ship_to == {}


def test_ship_to_postal_code_is_read_for_us_zips_only():
    card = MAP_CARD.replace("TESTVILLE, TX 75001-1234", "LONDON SW1A 1AA")
    info = parse_track_page(track_page(map_card=card), TODAY)
    assert info.ship_to["city_state_zip"] == "LONDON SW1A 1AA"
    assert info.ship_to["postal_code"] is None


def test_record_carries_the_ship_to_and_the_receiver_follows():
    info = parse_track_page(track_page(map_card=MAP_CARD), TODAY)
    record = build_record(COUNTRY, _tiles(), track_path(ACTIVE_SHIPMENT), info)
    assert record["ship_to_line1"] == "1 TEST ST"
    assert record["ship_to_postal_code"] == "75001-1234"
    assert normalize_parcel(record)["receiver"] == "JANE & JOHN DOE"
    bare = build_record(COUNTRY, _tiles(), None, None)
    assert bare["ship_to_name"] is None
    assert normalize_parcel(bare)["receiver"] is None


MOBILE_MAP_CARD = (
    '<div data-oui-component="mapTrackingDeliveryDestination">'
    '<section class="od-map-address-info-card">'
    '<div class="od-map-shipping-address-title"> JANE &amp; JOHN DOE </div>'
    '<div class="od-map-shipping-address">'
    '<div class="od-map-delivery-destination">1 TEST ST<br>APT 2<br>'
    "TESTVILLE, TX 75001-1234</div></div></section></div>"
)
MOBILE_SHIP_TO = (
    '<div data-component="shippingAddressOUI">'
    '<div data-oui-component="shippingAddress" data-oui-variant="DEFAULT">'
    '<div class="a-section"><h4 class="a-size-medium">Ship to</h4>'
    "<div>JANE &amp; JOHN DOE</div><div>1 TEST ST<br>TESTVILLE, TX 75001</div>"
    "<div>United States</div></div></div></div>"
)


def test_ship_to_is_read_off_the_mobile_order_details_map_card():
    info = parse_track_page(MOBILE_MAP_CARD, TODAY)
    assert info.ship_to == {
        "name": "JANE & JOHN DOE",
        "line1": "1 TEST ST",
        "line2": "APT 2",
        "city_state_zip": "TESTVILLE, TX 75001-1234",
        "postal_code": "75001-1234",
    }


def test_ship_to_falls_back_to_the_mobile_ship_to_section():
    info = parse_track_page(MOBILE_SHIP_TO, TODAY)
    assert info.ship_to["name"] == "JANE & JOHN DOE"
    assert info.ship_to["line1"] == "1 TEST ST"
    assert info.ship_to["line2"] is None
    assert info.ship_to["postal_code"] == "75001"


DE_SHIPPING_ADDRESS = (
    '<div id="x1" class="a-row widgetContainer">'
    '<h1 class="a-spacing-small widgetHeader">Versandadresse</h1>'
    '<div class="a-row shippingAddress">'
    "<p>MAX &amp; ERIKA MUSTERMANN</p><p>TESTSTRASSE 1</p><p>BERLIN 10115</p>"
    '</div></div><div class="a-row lineDivider a-ws-row"></div>'
)


def test_ship_to_is_read_off_amazon_de_shipping_address():
    info = parse_track_page(track_page(map_card=DE_SHIPPING_ADDRESS), TODAY)
    assert info.ship_to == {
        "name": "MAX & ERIKA MUSTERMANN",
        "line1": "TESTSTRASSE 1",
        "line2": None,
        "city_state_zip": "BERLIN 10115",
        "postal_code": "10115",
    }


def test_amazon_de_shipping_address_with_only_a_name():
    page = '<div class="a-row shippingAddress"><p>MAX</p><p> </p></div>'
    assert parse_track_page(page, TODAY).ship_to == {
        "name": "MAX",
        "line1": None,
        "line2": None,
        "city_state_zip": None,
        "postal_code": None,
    }
    empty = '<div class="a-row shippingAddress"><p></p></div>'
    assert parse_track_page(empty, TODAY).ship_to == {}


def test_signed_out_page_is_recognised():
    assert looks_signed_out('<form><input type="password" name="password"></form>')
    assert not looks_signed_out(orders_page())


# ---------------------------------------------------------------------------
# ship-track page
# ---------------------------------------------------------------------------


def test_track_page_reads_state_carrier_and_timeline():
    info = parse_track_page(
        track_page(events=DELIVERED_EVENTS, tracking_id=ACTIVE_CODE), TODAY
    )
    assert info.tracking_id == ACTIVE_CODE
    assert info.carrier_code == "DRAGONFLY"
    assert info.timezone == "Europe/Amsterdam"
    assert info.state["progressTracker"] == {"lastReachedMilestone": "DELIVERED"}
    assert [e["message"] for e in info.events] == [
        "Delivered to customer",
        "Out for delivery",
        "Parcel arrived at a carrier facility",
        "Package left the courier facility",
    ]
    assert info.events[0]["timestamp"] == "2026-10-03T10:36:00+02:00"
    assert info.events[2]["location"] == "Testville, NL"
    assert info.events[0]["location"] is None
    # No time given: the day's midnight stands in.
    assert info.events[3]["timestamp"] == "2026-10-02T00:00:00+02:00"


def test_delivery_photo_is_read_from_the_lazy_data_src():
    info = parse_track_page(track_page(delivery_photo=FAKE_PHOTO_URL), TODAY)
    assert info.delivery_photo_url == FAKE_PHOTO_URL


def test_delivery_photo_is_none_without_the_card():
    assert parse_track_page(track_page(), TODAY).delivery_photo_url is None


def test_delivery_photo_falls_back_to_the_noscript_image():
    escaped = FAKE_PHOTO_URL.replace("&", "&amp;")
    page = (
        '<html><body><div class="a-popover-preload" '
        'id="a-popover-pt-delivery-card-pod-popup-content">'
        f'<noscript><img alt="" src="{escaped}"/></noscript></div></body></html>'
    )
    assert parse_delivery_photo(page) == FAKE_PHOTO_URL


def test_delivery_photo_is_read_from_amazon_com_s_order_details():
    assert parse_delivery_photo(order_details_page()) == FAKE_PHOTO_URL
    assert parse_delivery_photo(order_details_page(photo=None)) is None


def test_tracking_id_tolerates_the_dutch_label():
    page = track_page(state=False).replace("Tracking ID:", "Tracking-id:")
    assert parse_track_page(page, TODAY).tracking_id == ACTIVE_CODE


def test_embedded_state_drops_the_third_party_map_key():
    info = parse_track_page(track_page(), TODAY)
    assert "hereMapsApiKey" not in info.state
    assert FAKE_MAPS_KEY not in str(info.state)
    assert "customerId" in info.state


@pytest.mark.parametrize(
    ("callout", "stops"),
    [
        ("8 Stopps entfernt", 8),
        ("1 Stopp entfernt", 1),
        (" 12  Stopps entfernt ", 12),
        ("5 stops away", 5),
        ("1 stop away", 1),
        ("5 livraisons avant la vôtre.", 5),
        ("1 livraison avant la vôtre.", 1),
        ("Du bist der nächste Halt", 0),
        (" du bist der  nächste Halt. ", 0),
        ("Sie sind der nächste Halt", 0),
        ("You’re the next stop!", 0),
        ("You are the next stop", 0),
    ],
)
def test_stops_away_is_read_from_the_live_map(callout, stops):
    page = track_page(map_tracking={**FAKE_MAP_TRACKING, "calloutMessage": callout})
    info = parse_track_page(page, TODAY)
    record = build_record(COUNTRY, _tiles(), track_path(ACTIVE_SHIPMENT), info)
    assert record["stops_away"] == stops


@pytest.mark.parametrize("map_tracking", [None, {}, {"calloutMessage": ""}, "x"])
def test_stops_away_is_none_without_a_count(map_tracking, caplog):
    info = parse_track_page(track_page(map_tracking=map_tracking), TODAY)
    assert info.stops_away is None
    assert "stop count" not in caplog.text


def test_unread_stop_wording_warns_once_without_its_digits(caplog):
    page = track_page(map_tracking={"calloutMessage": "Sie sind in 3 Stopps dran"})
    assert parse_track_page(page, TODAY).stops_away is None
    assert parse_track_page(page, TODAY).stops_away is None
    assert caplog.text.count('stop count as "Sie sind in # Stopps dran"') == 1


def test_next_stop_wording_does_not_warn(caplog):
    page = track_page(map_tracking={"calloutMessage": "Du bist der nächste Halt"})
    assert parse_track_page(page, TODAY).stops_away == 0
    assert "stop count" not in caplog.text


def test_record_without_a_tracking_page_has_no_stop_count():
    assert build_record(COUNTRY, _tiles(), None, None)["stops_away"] is None


def test_record_keeps_its_order_line_ids_for_the_dispatch_rename():
    unshipped = parse_order_tiles(orders_page(tile("", "Not yet dispatched")), TODAY)
    record = build_record(COUNTRY, unshipped, None, None)
    assert record["shipment_id"] == f"{ORDER_ID}-lineitem0001"
    assert record["line_item_ids"] == ["lineitem0001"]


def test_embedded_state_drops_the_live_map_and_its_coordinates():
    info = parse_track_page(track_page(map_tracking=FAKE_MAP_TRACKING), TODAY)
    record = build_record(COUNTRY, _tiles(), track_path(DELIVERED_SHIPMENT), info)
    assert "mapTracking" not in info.state
    assert "52.0001" not in str(record)


def test_tracking_id_falls_back_to_the_visible_text():
    info = parse_track_page(track_page(state=False), TODAY)
    assert info.tracking_id == ACTIVE_CODE
    assert info.state == {}
    assert info.timezone is None


def test_page_without_any_tracking_id():
    info = parse_track_page(
        track_page(tracking_id=None, carrier=None, state=False), TODAY
    )
    assert info.tracking_id is None
    assert info.carrier_code is None


def test_carrier_header_is_kept_when_its_wording_is_not_read():
    info = parse_track_page(
        track_page(carrier_header="Bezorgd door Testcarrier"), TODAY
    )
    assert info.carrier_code is None
    assert info.carrier_header == "Bezorgd door Testcarrier"

    info = parse_track_page(track_page(carrier="DHL_CONNECT"), TODAY)
    assert info.carrier_code == "DHL_CONNECT"
    assert info.carrier_header == "Delivery By DHL_CONNECT"


def test_enviado_con_amazon_names_amazon_logistics():
    # #48: the amazon.es header for a parcel Amazon delivers itself.
    info = parse_track_page(track_page(carrier_header="Enviado con Amazon"), TODAY)
    assert info.carrier_code == "Amazon"


def test_entrega_de_amazon_names_amazon_logistics():
    # #119: the other amazon.es header for a parcel Amazon delivers itself.
    info = parse_track_page(track_page(carrier_header="Entrega de Amazon"), TODAY)
    assert info.carrier_code == "Amazon"


def test_expedie_avec_amazon_names_amazon_logistics():
    # #58: the amazon.fr header for a parcel Amazon delivers itself.
    info = parse_track_page(track_page(carrier_header="Expédié avec Amazon"), TODAY)
    assert info.carrier_code == "Amazon"


def test_expedie_avec_la_poste_names_la_poste_whole():
    # #74: a courier name of two words was cut to "La".
    info = parse_track_page(track_page(carrier_header="Expédié avec La Poste"), TODAY)
    assert info.carrier_code == "LA_POSTE"


def test_expedie_avec_colis_prive_names_colis_prive_whole():
    # amazon.fr writes it in capitals, unaccented; it was cut to "COLIS".
    info = parse_track_page(
        track_page(carrier_header="Expédié avec COLIS PRIVE"), TODAY
    )
    assert info.carrier_code == "COLIS_PRIVE_BELU"


def test_intelcom_is_aliased_to_dragonfly():
    info = parse_track_page(track_page(carrier="Intelcom"), TODAY)
    assert info.carrier_code == "DRAGONFLY"
    assert info.carrier_header == "Delivery By Intelcom"


@pytest.mark.parametrize(
    "header,code",
    [
        ("Bezorging door COLIS_PRIVE_BELU", "COLIS_PRIVE_BELU"),
        ("Levering door Amazon", "Amazon"),
        ("Versendet mit DHL", "DHL_CONNECT"),
        ("Versand durch Amazon", "Amazon"),
        # #41: amazon.de in English writes "by" in lower case.
        ("Delivery by Amazon", "Amazon"),
        ("Delivery by DPDDE", "DPDDE"),
        # #110: amazon.it.
        ("Consegna da Amazon", "Amazon"),
        ("Consegna con Amazon", "Amazon"),
        ("Consegna con Poste Italiane", "POSTE_ITALIANE"),
    ],
)
def test_dutch_carrier_headers_are_read(header, code):
    info = parse_track_page(track_page(carrier_header=header), TODAY)
    assert info.carrier_code == code


def test_unknown_timezone_leaves_timestamps_naive():
    info = parse_track_page(
        track_page(events=DELIVERED_EVENTS[:1], timezone="Nowhere/Land"), TODAY
    )
    assert info.timezone == "Nowhere/Land"
    assert info.events[0]["timestamp"] == "2026-10-03T10:36:00"


def test_broken_state_json_is_ignored():
    page = (
        '<script type="a-state" data-a-state="{&quot;key&quot;:&quot;page-state&quot;}">'
        "{not json}</script>"
    )
    assert parse_track_page(page, TODAY).state == {}


def test_minimal_state_objects_are_read():
    page = '<script type="a-state" data-a-state="page-state">{"a": 1}</script>'
    assert parse_track_page(page, TODAY).state == {"a": 1}
    page = '<script type="a-state" data-a-state="page-state">{}</script>'
    assert parse_track_page(page, TODAY).state == {}


def test_timezone_that_is_not_text_is_ignored():
    page = (
        '<script type="a-state" data-a-state="{&quot;key&quot;:&quot;page-state&quot;}">'
        '{"timezone": 5}</script>'
    )
    assert parse_track_page(page, TODAY).timezone is None


def test_events_without_a_date_or_message_are_dropped():
    page = (
        '<span class="tracking-event-time">1:00 pm</span>'
        '<span class="tracking-event-message">Orphan</span>'
        '<span class="tracking-event-location"></span>'
        '<span class="tracking-event-date">Friday, 2 October</span>'
        '<span class="tracking-event-time">garbled</span>'
        '<span class="tracking-event-message"></span>'
        '<span class="tracking-event-location"></span>'
        '<span class="tracking-event-time">2:00 pm</span>'
        '<span class="tracking-event-message">Out for delivery</span>'
        '<span class="tracking-event-location"></span>'
    )
    events = parse_track_page(page, TODAY).events
    assert [e["message"] for e in events] == ["Out for delivery"]


def test_stray_message_without_a_time_is_ignored():
    page = (
        '<span class="tracking-event-date">Friday, 2 October</span>'
        '<span class="tracking-event-message">No time span before me</span>'
        '<span class="tracking-event-location">Somewhere</span>'
    )
    assert parse_track_page(page, TODAY).events == []


# ---------------------------------------------------------------------------
# record assembly
# ---------------------------------------------------------------------------


def _tiles(status="Delivered 3 October"):
    return parse_order_tiles(orders_page(tile(DELIVERED_SHIPMENT, status)), TODAY)


def test_record_with_a_tracking_page():
    path = track_path(DELIVERED_SHIPMENT)
    info = parse_track_page(track_page(events=DELIVERED_EVENTS), TODAY)
    record = build_record(COUNTRY, _tiles(), path, info)
    assert record["barcode_source"] == "tracking_id"
    assert record["tracking_id"] == ACTIVE_CODE
    assert record["carrier_code"] == "DRAGONFLY"
    assert record["milestone"] == "DELIVERED"
    assert record["delivered_on"] == "2026-10-03"
    assert record["order_status"] == "Delivered 3 October"
    assert record["track_path"] == path
    assert record["items"] == ["Example Widget, Blue"]
    assert record["placed_on"] == "2026-10-02"
    assert len(record["events"]) == 4


def test_record_never_carries_the_delivery_photo_link():
    """The link opens without signing in, and raw reaches attributes and events."""
    info = parse_track_page(track_page(delivery_photo=FAKE_PHOTO_URL), TODAY)
    record = build_record(COUNTRY, _tiles(), track_path(DELIVERED_SHIPMENT), info)
    assert "s3.eu-west-1.amazonaws.com" not in str(record)


def test_record_without_a_tracking_page_is_flagged():
    record = build_record(COUNTRY, _tiles("Not Yet Dispatched"), None, None)
    assert record["barcode_source"] == "shipment_key"
    assert record["tracking_id"] is None
    assert record["milestone"] is None
    assert record["events"] == []
    assert record["delivered_on"] is None
    assert record["page_state"] == {}


def test_record_with_a_page_that_has_no_progress_tracker():
    info = parse_track_page(track_page(state=False), TODAY)
    record = build_record(COUNTRY, _tiles(), track_path(DELIVERED_SHIPMENT), info)
    assert record["milestone"] is None


def _bare_tile(href: str, label: str = "Widget, Order placed 2 October 2026") -> str:
    return f'<a class="item-card__link" href="{href}" aria-label="{label}"></a>'


def test_undispatched_line_without_a_shipment_is_keyed_on_its_line():
    page = orders_page(
        _bare_tile(
            "/-/en/your-orders/pop?orderId=000-0000002-0000002&lineItemId=lineitem0009"
        )
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.shipment_id == ""
    assert parsed.shipment_key == "000-0000002-0000002-lineitem0009"
    assert parsed.key == ("000-0000002-0000002", parsed.shipment_key, "1")


def test_undispatched_line_without_any_ids_is_keyed_on_its_title():
    page = orders_page(
        _bare_tile("/-/en/your-orders/pop?orderID=000-0000002-0000002"),
        _bare_tile("/-/en/your-orders/pop?orderID=000-0000002-0000002"),
    )
    first, second = parse_order_tiles(page, TODAY)
    assert first.shipment_key != second.shipment_key
    assert first.shipment_key.endswith("-0")
    assert second.shipment_key.endswith("-1")


def test_undispatched_line_key_does_not_follow_the_page_order():
    href = "/-/en/your-orders/pop?orderID=000-0000002-0000002"
    widget = _bare_tile(href, "Widget, Order placed 2 October 2026")
    gadget = _bare_tile(href, "Gadget, Order placed 2 October 2026")
    one = {
        t.title: t.shipment_key
        for t in parse_order_tiles(orders_page(widget, gadget), TODAY)
    }
    two = {
        t.title: t.shipment_key
        for t in parse_order_tiles(orders_page(gadget, widget), TODAY)
    }
    assert one == two


def test_order_id_is_found_in_the_path_when_not_in_the_query():
    page = orders_page(
        _bare_tile("/-/en/your-orders/order-details/000-0000003-0000003")
    )
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.order_id == "000-0000003-0000003"


def test_shipped_line_keeps_its_shipment_id_as_key():
    (parsed,) = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Arriving today", None)), TODAY
    )
    assert parsed.shipment_key == ACTIVE_SHIPMENT


@pytest.mark.parametrize(
    "text,expected",
    [
        # 2026-10-05 is a Monday.
        ("Delivered Saturday", date(2026, 10, 3)),
        ("Delivered Monday", date(2026, 9, 28)),
        ("Delivered yesterday", date(2026, 10, 4)),
        ("Delivered today", date(2026, 10, 5)),
    ],
)
def test_english_relative_delivery_days(text, expected):
    (parsed,) = parse_order_tiles(orders_page(tile(DELIVERED_SHIPMENT, text)), TODAY)
    assert parsed.delivered_on == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Zugestellt am 3. Oktober", date(2026, 10, 3)),
        ("Entregado el 3 de octubre", date(2026, 10, 3)),
        ("Livré le 3 oct.", date(2026, 10, 3)),
        ("Delivered 3 Oct. 2025", date(2025, 10, 3)),
        ("Bezorgd 3 oktober", date(2026, 10, 3)),
        ("Dostarczono 3 października", date(2026, 10, 3)),
        ("Zugestellt am 3. März", date(2026, 3, 3)),
    ],
)
def test_day_month_shapes_in_other_languages(text, expected):
    assert _day_month(text, TODAY) == expected


def test_cancelled_and_returned_lines_are_not_listed():
    page = orders_page(
        tile("SHIPcancel1", "Cancelled", None),
        tile("SHIPreturn1", "Return complete", None),
        tile("SHIPrefund1", "Refund for this return", None),
        tile(ACTIVE_SHIPMENT, "Arriving today", None),
    )
    assert [t.shipment_id for t in parse_order_tiles(page, TODAY)] == [ACTIVE_SHIPMENT]


def test_a_german_delivered_line_is_delivered_and_dated(caplog):
    page = orders_page(
        tile(
            DELIVERED_SHIPMENT,
            "Zugestellt am 3. Oktober",
            None,
            placed="2 Oktober 2026",
        )
    )
    # "Order placed" is English-only, so the segment is found by its wording.
    page = page.replace("Order placed 2 Oktober 2026", "Bestellt am 2. Oktober 2026")
    (parsed,) = parse_order_tiles(page, TODAY)
    assert parsed.delivered is True
    assert parsed.delivered_on == date(2026, 10, 3)
    assert "confirm it is right" not in caplog.text


@pytest.mark.parametrize(
    "prefix", ["Bestellung aufgegeben", "Bestellung aufgegeben am"]
)
def test_a_german_line_on_its_way_is_read_through_its_own_anchor(prefix, caplog):
    # amazon.de labels the line "<title>, Bestellung aufgegeben <D. Monat
    # YYYY>, Zustellung: <Wochentag>" (#27): without the German anchor the
    # status segment came out empty and the parcel was hidden altogether.
    page = orders_page(
        tile(
            ACTIVE_SHIPMENT,
            "Zustellung: Dienstag",
            None,
            placed="2. November 2026",
            placed_anchor=prefix,
        )
    )
    (parsed,) = parse_order_tiles(page, date(2026, 11, 3))
    assert parsed.title == "Example Widget, Blue"
    assert parsed.status_text == "Zustellung: Dienstag"
    assert parsed.placed_on == date(2026, 11, 2)
    assert parsed.delivered is False
    assert "confirm it is right" not in caplog.text


def test_a_german_delivered_line_keeps_its_date_through_the_anchor():
    page = orders_page(
        tile(
            DELIVERED_SHIPMENT,
            "Zugestellt: 2. November",
            None,
            placed="31. Oktober 2026",
            placed_anchor="Bestellung aufgegeben",
        )
    )
    (parsed,) = parse_order_tiles(page, date(2026, 11, 3))
    assert parsed.title == "Example Widget, Blue"
    assert parsed.delivered is True
    assert parsed.delivered_on == date(2026, 11, 2)


def test_dutch_timeline_with_24_hour_times_and_relative_days():
    info = parse_track_page(
        track_page(
            events=[
                ("Vandaag", "11:50", "Wordt vandaag bezorgd", "Antwerpen BE"),
                ("Gisteren", "06:34", "Pakket aangekomen", "Antwerpen BE"),
            ]
        ),
        TODAY,
    )
    assert [e["timestamp"] for e in info.events] == [
        "2026-10-05T11:50:00+02:00",
        "2026-10-04T06:34:00+02:00",
    ]


def test_an_unreadable_timeline_date_drops_its_events_and_warns_once(caplog):
    page = track_page(
        events=[
            ("Someday 12", "11:50", "Out for delivery", ""),
            ("Someday 12", "12:50", "Out for delivery", ""),
        ]
    )
    assert parse_track_page(page, TODAY).events == []
    parse_track_page(page, TODAY)
    assert caplog.text.count('date "Someday #"') == 1


# ---------------------------------------------------------------------------
# amazon.fr
# ---------------------------------------------------------------------------

FR_TODAY = date(2026, 10, 24)
FR_TITLE = "Example item, Blue, 2 pack, 30 cm, XL"


def _fr_tile(shipment: str, status: str, note: str | None = None, **kwargs) -> str:
    return tile(
        shipment,
        status,
        note,
        placed_anchor="Commande effectuée le",
        title=FR_TITLE,
        **kwargs,
    )


def test_french_in_flight_line_is_split_on_its_placed_date(caplog):
    page = orders_page(
        _fr_tile(
            ACTIVE_SHIPMENT,
            "Arrive aujourd'hui dans la tranche horaire suivante : 14:00 - 16:30",
            placed="21 octobre 2026",
            href=progress_tracker_path(ACTIVE_SHIPMENT),
        )
    )
    (parsed,) = parse_order_tiles(page, FR_TODAY)
    assert parsed.title == FR_TITLE
    assert parsed.placed_on == date(2026, 10, 21)
    assert parsed.status_text.startswith("Arrive aujourd'hui")
    assert parsed.shipment_id == ACTIVE_SHIPMENT
    assert parsed.delivered is False
    assert caplog.text == ""


def test_french_delivered_and_cancelled_lines(caplog):
    page = orders_page(
        _fr_tile(
            DELIVERED_SHIPMENT,
            "Livré : 30 septembre",
            "Votre colis a été déposé dans la boîte aux lettres.",
            placed="18 septembre 2026",
        ),
        _fr_tile(
            "SHIPcancel1",
            "Annulé(s)",
            "Votre commande a été annulée.",
            placed="18 septembre 2026",
        ),
        _fr_tile("SHIPtoday01", "Livré aujourd'hui", placed="21 octobre 2026"),
        _fr_tile("SHIPfeb0001", "Livré : 3 février", placed="1 février 2026"),
    )
    delivered, today, february = parse_order_tiles(page, FR_TODAY)
    assert delivered.delivered is True
    assert delivered.placed_on == date(2026, 9, 18)
    assert delivered.delivered_on == date(2026, 9, 30)
    assert (
        delivered.status_note == "Votre colis a été déposé dans la boîte aux lettres."
    )
    assert today.delivered is True
    assert today.delivered_on == FR_TODAY
    assert february.placed_on == date(2026, 2, 1)
    assert february.delivered_on == date(2026, 2, 3)
    assert caplog.text == ""


def test_spanish_line_is_split_on_its_placed_date(caplog):
    # #119: amazon.es writes "de" around the month and no "el" after the anchor.
    (parsed,) = parse_order_tiles(
        orders_page(
            tile(
                ACTIVE_SHIPMENT,
                "Llega mañana",
                None,
                placed_anchor="Pedido realizado",
                placed="18 de diciembre de 2026",
                title=FR_TITLE,
            )
        ),
        date(2026, 12, 24),
    )
    assert parsed.title == FR_TITLE
    assert parsed.placed_on == date(2026, 12, 18)
    assert parsed.status_text == "Llega mañana"
    assert caplog.text == ""


def test_dutch_rescheduled_line_is_split_on_its_placed_date(caplog):
    title = "Luchtfilter 3400 - HEPA | 12 maanden, 2-in-1 bevochtiger (FY3400/30)"
    (parsed,) = parse_order_tiles(
        orders_page(
            tile(
                ACTIVE_SHIPMENT,
                "Bezorging nu op maandag tussen 18h - 22h",
                "Levering verzet",
                placed_anchor="Bestelling geplaatst",
                placed="30 december 2026",
                title=title,
            )
        ),
        date(2026, 12, 31),
    )
    assert parsed.title == title
    assert parsed.placed_on == date(2026, 12, 30)
    assert parsed.status_text == "Bezorging nu op maandag tussen 18h - 22h"
    assert parsed.status_note == "Levering verzet"
    assert caplog.text == ""


def test_english_placed_anchor_still_splits_the_title():
    (parsed,) = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Arriving today", None, title=FR_TITLE)),
        TODAY,
    )
    assert parsed.title == FR_TITLE
    assert parsed.placed_on == date(2026, 10, 2)


@pytest.mark.parametrize(
    "path,expected",
    [
        (progress_tracker_path(ACTIVE_SHIPMENT), True),
        ("/progress-tracker/package/ref=ab_ppx_test?orderId=" + ORDER_ID, True),
        (track_path(ACTIVE_SHIPMENT), True),
        ("https://www.amazon.fr/progress-tracker/package?orderId=" + ORDER_ID, True),
        (FEEDBACK_PATH, False),
        ("/your-orders/pop?orderId=" + ORDER_ID, False),
        ("/your-orders/order-details?orderId=" + ORDER_ID, False),
    ],
)
def test_is_track_page_path(path, expected):
    assert is_track_page_path(path) is expected


def test_delivered_pop_page_picks_ship_track_over_the_feedback_survey():
    path = track_path(DELIVERED_SHIPMENT)
    page = (
        f'<html><body><a href="{FEEDBACK_PATH}">Comment s&#39;est passée la'
        f' livraison ?</a><a href="{path}">Suivre votre colis</a></body></html>'
    )
    assert parse_track_link(page, DELIVERED_SHIPMENT) == path


def test_order_details_link_a_delivered_shipment_in_the_progress_tracker_form():
    """amazon.nl's order details for a delivered line link no ship-track page."""
    path = progress_tracker_path(DELIVERED_SHIPMENT)
    page = (
        f'<html><body><a href="{FEEDBACK_PATH}">survey</a>'
        f'<a href="{path.replace("&", "&amp;")}">Track package</a></body></html>'
    )
    assert parse_track_link(page, DELIVERED_SHIPMENT) == path


def test_french_tracking_page_reads_carrier_tracking_id_and_timeline(caplog):
    page = track_page(
        tracking_id=ACTIVE_CODE,
        carrier_header="Livraison par Amazon",
        tracking_label="Numéro de suivi :",
        milestone="OUT_FOR_DELIVERY",
        short_status="OUT_FOR_DELIVERY",
        timezone="Europe/Paris",
        events=[
            ("samedi 24 octobre", "13:51", "En cours de livraison", "Ville, FR"),
            (
                "samedi 24 octobre",
                "6:03",
                "Le colis est arrivé à l'agence de livraison finale\n",
                "Ville, FR",
            ),
            (
                "vendredi 23 octobre",
                "",
                "Le colis a quitté les locaux de l'expéditeur",
                "",
            ),
        ],
    )
    info = parse_track_page(page, FR_TODAY)
    assert info.tracking_id == ACTIVE_CODE
    assert info.carrier_code == "Amazon"
    assert info.state["shortStatus"] == "OUT_FOR_DELIVERY"
    assert [(e["timestamp"], e["message"]) for e in info.events] == [
        ("2026-10-24T13:51:00+02:00", "En cours de livraison"),
        (
            "2026-10-24T06:03:00+02:00",
            "Le colis est arrivé à l'agence de livraison finale",
        ),
        ("2026-10-23T00:00:00+02:00", "Le colis a quitté les locaux de l'expéditeur"),
    ]
    assert caplog.text == ""


def test_french_tracking_id_label_is_the_fallback_to_the_state():
    page = track_page(
        tracking_id=ACTIVE_CODE, tracking_label="Numéro de suivi :", state=False
    )
    assert parse_track_page(page, FR_TODAY).tracking_id == ACTIVE_CODE


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Livré : hier", date(2026, 10, 23)),
        ("Livré aujourd'hui", date(2026, 10, 24)),
        # 2026-10-24 is a Saturday.
        ("Livré jeudi", date(2026, 10, 22)),
        ("Livré samedi", date(2026, 10, 17)),
        ("Livré le 14 Oct 2026", date(2026, 10, 14)),
        ("Livré", None),
        ("Livré aujourd’hui", date(2026, 10, 24)),
    ],
)
def test_french_relative_delivery_days(text, expected):
    (parsed,) = parse_order_tiles(
        orders_page(_fr_tile(DELIVERED_SHIPMENT, text, placed="10 octobre 2026")),
        FR_TODAY,
    )
    assert parsed.delivered_on == expected


def test_business_wording_is_confirmed(caplog):
    (parsed,) = parse_order_tiles(
        orders_page(
            _fr_tile(
                ACTIVE_SHIPMENT, "Livraison prévue lundi", placed="21 octobre 2026"
            )
        ),
        FR_TODAY,
    )
    assert parsed.status_text == "Livraison prévue lundi"
    assert caplog.text == ""


# ---------------------------------------------------------------------------
# delivery window
# ---------------------------------------------------------------------------

# 2026-10-24 11:30 UTC is 13:30 in Paris; the window ends at 16:30.
READ_AT = datetime(2026, 10, 24, 11, 30, tzinfo=timezone.utc)
FR_STATE = {
    "timezone": "Europe/Paris",
    "promise": {
        "promiseMessage": "Arrive aujourd'hui dans la tranche horaire suivante : 14:00 - 16:30"
    },
    "timeUntilPredictedDeliveryWindowEnd": 10_812_000,
}


def test_delivery_window_from_the_promise():
    assert delivery_window(FR_STATE, READ_AT) == (
        "2026-10-24T14:00:00+02:00",
        "2026-10-24T16:30:00+02:00",
    )


def test_a_window_naming_its_day_is_read_as_written():
    # #77: "today 13:15 - 17:15", whatever end the countdown predicts.
    state = {
        **FR_STATE,
        "promise": {"promiseMessage": "Arrive aujourd\u2019hui 13:15 - 17:15"},
        "timeUntilPredictedDeliveryWindowEnd": 5_500_624,
    }
    read_at = datetime(2026, 12, 1, 13, 35, 58, tzinfo=timezone.utc)
    assert delivery_window(state, read_at) == (
        "2026-12-01T13:15:00+01:00",
        "2026-12-01T17:15:00+01:00",
    )


@pytest.mark.parametrize(
    "message",
    [
        "Arriving today 2:00 PM - 4:30 PM",
        "Arriving today 2:00PM - 4:30PM",
        "Arriving today 2 pm - 4:30 pm",
        "Arriving today 2pm – 4:30pm",
    ],
)
def test_delivery_window_with_twelve_hour_times(message):
    state = {**FR_STATE, "promise": {"promiseMessage": message}}
    assert delivery_window(state, READ_AT) == (
        "2026-10-24T14:00:00+02:00",
        "2026-10-24T16:30:00+02:00",
    )


def test_delivery_window_written_in_hours():
    state = {**FR_STATE, "promise": {"promiseMessage": "Zustellung heute 14h - 16h30"}}
    assert delivery_window(state, READ_AT) == (
        "2026-10-24T14:00:00+02:00",
        "2026-10-24T16:30:00+02:00",
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # #37: amazon.de sends no countdown; the message names the day.
        (
            "Ankunft heute 7h – 13h",
            ("2026-10-24T07:00:00+02:00", "2026-10-24T13:00:00+02:00"),
        ),
        (
            "Zustellung heute 17h - 19h",
            ("2026-10-24T17:00:00+02:00", "2026-10-24T19:00:00+02:00"),
        ),
        (
            "Zustellung morgen 14h - 16h30",
            ("2026-10-25T14:00:00+01:00", "2026-10-25T16:30:00+01:00"),
        ),
        # A weekday: the next such day.
        (
            "Zustellung Freitag 17h - 19h",
            ("2026-10-30T17:00:00+01:00", "2026-10-30T19:00:00+01:00"),
        ),
        # Any language's weekday or "tomorrow" word, in any phrasing.
        (
            "Arrive demain 13:15 - 17:15",
            ("2026-10-25T13:15:00+01:00", "2026-10-25T17:15:00+01:00"),
        ),
        (
            "Arrive vendredi 13:15 - 17:15",
            ("2026-10-30T13:15:00+01:00", "2026-10-30T17:15:00+01:00"),
        ),
        (
            "Llega el lunes de 14:00 - 16:00",
            ("2026-10-26T14:00:00+01:00", "2026-10-26T16:00:00+01:00"),
        ),
        (
            "Consegna domani 9:00 - 13:00",
            ("2026-10-25T09:00:00+01:00", "2026-10-25T13:00:00+01:00"),
        ),
        # The first day word decides, wherever the others sit.
        (
            "Llega hoy por la mañana 9:00 - 13:00",
            ("2026-10-24T09:00:00+02:00", "2026-10-24T13:00:00+02:00"),
        ),
        (
            "Llega mañana por la mañana 9:00 - 13:00",
            ("2026-10-25T09:00:00+01:00", "2026-10-25T13:00:00+01:00"),
        ),
        (
            "Consegna oggi 9:00 - 13:00, non domani",
            ("2026-10-24T09:00:00+02:00", "2026-10-24T13:00:00+02:00"),
        ),
        (
            "Delivery today 9 am - 1 pm, Friday deliveries may vary",
            ("2026-10-24T09:00:00+02:00", "2026-10-24T13:00:00+02:00"),
        ),
        # No day word: today.
        (
            "Between 3 pm - 6 pm",
            ("2026-10-24T15:00:00+02:00", "2026-10-24T18:00:00+02:00"),
        ),
        # #39: amazon.de in English, bare hours.
        (
            "Now arriving today 3 pm - 6 pm",
            ("2026-10-24T15:00:00+02:00", "2026-10-24T18:00:00+02:00"),
        ),
        (
            "Arriving tomorrow 11:00 AM - 1:15 PM",
            ("2026-10-25T11:00:00+01:00", "2026-10-25T13:15:00+01:00"),
        ),
        # amazon.nl, a rescheduled delivery: the next such weekday.
        (
            "Bezorging nu op vrijdag tussen 17h - 19h",
            ("2026-10-30T17:00:00+01:00", "2026-10-30T19:00:00+01:00"),
        ),
        (
            "Bezorging op zaterdag tussen 8h - 12h",
            ("2026-10-24T08:00:00+02:00", "2026-10-24T12:00:00+02:00"),
        ),
        (
            "Bezorging op woensdag tussen 18h en 22h",
            ("2026-10-28T18:00:00+01:00", "2026-10-28T22:00:00+01:00"),
        ),
        (
            "Bezorging morgen tussen 17h - 19h",
            ("2026-10-25T17:00:00+01:00", "2026-10-25T19:00:00+01:00"),
        ),
        (
            "Bezorging vandaag tussen 8h - 12h",
            ("2026-10-24T08:00:00+02:00", "2026-10-24T12:00:00+02:00"),
        ),
    ],
)
def test_a_window_takes_the_day_it_names_else_today(message, expected):
    state = {
        "timezone": "Europe/Berlin",
        "promise": {"promiseMessage": message},
    }
    assert delivery_window(state, READ_AT) == expected


def test_a_reversed_window_naming_its_day_is_reported(caplog):
    state = {
        "timezone": "Europe/Berlin",
        "promise": {"promiseMessage": "Ankunft heute 13h - 7h"},
    }
    assert delivery_window(state, READ_AT) is None
    assert "in a shape we could not read" in caplog.text


@pytest.mark.parametrize(
    "state",
    [
        {
            "timezone": "Europe/Paris",
            "promise": {"promiseMessage": "Livraison prévue lundi"},
            "timeUntilPredictedDeliveryWindowEnd": None,
        },
        {**FR_STATE, "timezone": None},
        {
            "timezone": "Europe/Paris",
            "promise": {"promiseMessage": "Livraison prévue lundi"},
        },
    ],
)
def test_delivery_window_needs_times_and_a_zone(state, caplog):
    assert delivery_window(state, READ_AT) is None
    assert caplog.text == ""


def test_a_promise_without_times_has_no_window(caplog):
    state = {**FR_STATE, "promise": {"promiseMessage": "Arrive aujourd'hui"}}
    assert delivery_window(state, READ_AT) is None
    assert caplog.text == ""


@pytest.mark.parametrize(
    "message",
    [
        "Arrive aujourd'hui dans la tranche horaire suivante : 16:30 - 14:00",
    ],
)
def test_an_unreadable_window_is_left_out_and_reported_once(message, caplog):
    state = {**FR_STATE, "promise": {"promiseMessage": message}}
    assert delivery_window(state, READ_AT) is None
    assert delivery_window(state, READ_AT) is None
    assert caplog.text.count("delivery window") == 1


def test_a_time_range_in_an_unknown_shape_is_reported_once(caplog):
    for message in ("Entre 18h xx 22h", "Entre 17h xx 21h"):
        state = {"timezone": "Europe/Berlin", "promise": {"promiseMessage": message}}
        assert delivery_window(state, READ_AT) is None
    assert caplog.text.count("in a shape we could not read") == 1
    assert '"Entre 18h xx 22h"' in caplog.text


def test_an_unread_order_line_is_reported_without_its_title(caplog):
    (lead,) = parse_order_tiles(
        orders_page(
            tile(
                ACTIVE_SHIPMENT, "Nieznane 5", None, placed_anchor="Nowe", title="Lamp"
            )
        ),
        TODAY,
    )
    assert lead.status_text == ""
    assert build_record(COUNTRY, [lead], None, None)["order_status"] is None
    assert caplog.text == ""
    page = track_page(milestone="SHIPPED")
    info = parse_track_page(page, TODAY)
    build_record(COUNTRY, [lead], track_path(ACTIVE_SHIPMENT), info)
    build_record(COUNTRY, [lead], track_path(ACTIVE_SHIPMENT), info)
    assert caplog.text.count("gave no order date and no status") == 1
    assert "Lamp" not in caplog.text


def test_record_carries_the_window_when_read_with_a_time():
    page = track_page(state=True, timezone="Europe/Paris")
    track = parse_track_page(page, FR_TODAY)
    track.state.update(FR_STATE)
    tiles = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Arriving today", None)), TODAY
    )
    assert build_record(COUNTRY, tiles, None, track)["delivery_window"] is None
    assert build_record(COUNTRY, tiles, None, track, read_at=READ_AT)[
        "delivery_window"
    ] == [
        "2026-10-24T14:00:00+02:00",
        "2026-10-24T16:30:00+02:00",
    ]


# ---------------------------------------------------------------------------
# courier not named on the page
# ---------------------------------------------------------------------------

COLISSIMO_ID = "6A00000000001"


def _unnamed_courier(tracking_id: str | None = COLISSIMO_ID):
    return parse_track_page(
        track_page(
            tracking_id=tracking_id,
            carrier_header="Informations sur la livraison",
            tracking_label="Numéro de suivi :",
            milestone="SHIPPED",
            short_status="IN_TRANSIT",
            timezone="Europe/Paris",
        ),
        FR_TODAY,
    )


def _active_tiles():
    return parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Arriving today", None)), TODAY
    )


def test_an_unnamed_courier_with_a_colissimo_id_is_guessed_as_la_poste(caplog):
    track = _unnamed_courier()
    assert track.carrier_code is None
    record = build_record("amazon.fr", _active_tiles(), None, track)
    build_record("amazon.fr", _active_tiles(), None, track)
    assert record["carrier_code"] == "LA_POSTE"
    assert record["carrier_guessed"] is True
    assert caplog.text.count("La Poste (Colissimo) was guessed") == 1


@pytest.mark.parametrize(
    "domain,tracking_id",
    [
        ("amazon.com.be", COLISSIMO_ID),
        ("amazon.fr", "FR0000000001"),
        ("amazon.fr", None),
    ],
)
def test_no_guess_off_amazon_fr_or_for_another_id_shape(domain, tracking_id):
    record = build_record(domain, _active_tiles(), None, _unnamed_courier(tracking_id))
    assert record["carrier_code"] is None
    assert record["carrier_guessed"] is False


def test_an_unread_courier_header_is_never_guessed_over(caplog):
    track = parse_track_page(
        track_page(
            tracking_id=COLISSIMO_ID, carrier_header="Livré par Unknown Couriers"
        ),
        FR_TODAY,
    )
    record = build_record("amazon.fr", _active_tiles(), None, track)
    assert record["carrier_code"] is None
    assert record["carrier_guessed"] is False
    assert "guessed" not in caplog.text


def test_a_named_courier_is_never_guessed():
    track = parse_track_page(
        track_page(tracking_id=COLISSIMO_ID, carrier="DHL_CONNECT"), FR_TODAY
    )
    record = build_record("amazon.fr", _active_tiles(), None, track)
    assert record["carrier_code"] == "DHL_CONNECT"
    assert record["carrier_guessed"] is False


# ---------------------------------------------------------------------------
# Amazon Business
# ---------------------------------------------------------------------------


def test_business_shell_gives_the_list_call():
    request = parse_business_shell(business_shell())
    assert request is not None
    assert request.token == BUSINESS_TOKEN
    form = request.form(0)
    assert form["refMarker"] == "ab_ppx_yo_mob_pagination_0"
    body = json.loads(form["deliveryHistoryRequestString"])
    assert body["marketplaceId"] == "fakeMarketId"
    assert body["businessId"] == "fakeBizId0"
    assert body["sessionId"] == "fakeSessn"
    assert body["pageNumber"] == 0
    # An empty string here silently returns no order at all.
    assert body["searchKeyword"] is None
    assert '"searchKeyword": null' in form["deliveryHistoryRequestString"]
    assert body["isDefaultFilterSelected"] is False
    assert body["filters"]["time"]["id"] == "yoPast3months"
    # Every order of the account: any buyer, any payer, any organisation.
    assert body["filters"]["users"]["id"] == "yoOrderedByAll"
    assert body["filters"]["paymentType"]["id"] == "yoAllPayments"
    assert body["filters"]["legalEntities"]["id"] == "yoAllOrganizations"
    assert body["originalRequestId"] == "0FAKEREQUESTID000000"
    assert "legalEntities" not in body
    # The page itself sends no customer id.
    assert "customerId" not in body


def test_business_shell_without_the_optional_values():
    page = business_shell().replace(
        '<input type="hidden" name="originalRequestId" value="0FAKEREQUESTID000000" id="originalRequestId">',
        "",
    )
    body = json.loads(
        parse_business_shell(page).form(0)["deliveryHistoryRequestString"]
    )
    assert "originalRequestId" not in body


def test_each_business_page_has_its_own_number_and_marker():
    form = parse_business_shell(business_shell()).form(3)
    assert json.loads(form["deliveryHistoryRequestString"])["pageNumber"] == 3
    assert form["refMarker"] == "ab_ppx_yo_mob_pagination_3"


def test_the_business_counters_are_read_whatever_their_case():
    # Amazon sends them camelCase; a browser's DOM shows them lower-cased.
    for fragment in (
        business_history(count=23, exception=True),
        business_history(count=23, exception=True).lower(),
    ):
        assert business_card_count(fragment) == 23
        assert business_history_failed(fragment)


@pytest.mark.parametrize(
    "page",
    [
        orders_page(tile(ACTIVE_SHIPMENT, "Arriving today", None)),
        business_shell().replace('"sessionId":"fakeSessn"', '"sessionId":""'),
        business_shell().replace('"sessionId":"fakeSessn"}', '"sessionId":}'),
        business_shell().replace('id="ab-your-orders-anticsrf-token"', ""),
    ],
)
def test_not_a_usable_business_shell(page):
    assert parse_business_shell(page) is None


def test_business_cards_in_every_state(caplog):
    fragment = business_history(
        business_card(business_tracker_path("SHIPab00001"), "Livraison prévue lundi"),
        business_card(
            business_order_path("000-0000006-0000004"),
            "Remboursé",
            title="Example item 4",
            note="Votre retour est en transit. Votre remboursement a été émis.",
        ),
        business_card(
            business_order_path("000-0000006-0000005"),
            "Livré&nbsp;: hier",
            title="Example item 5",
        ),
        business_card(
            business_order_path("000-0000006-0000006"),
            "Livré jeudi",
            title="Example item 6",
        ),
        business_card(
            business_order_path("000-0000006-0000007"),
            "Livré le 14 Oct 2026",
            title="Example item 7",
        ),
        business_card(
            "/dp/B000TEST00/ref=ab_test",
            "Annulée",
            title="Example item 8",
            cancelled=True,
        ),
    )
    transit, yesterday, thursday, dated = parse_business_cards(fragment, FR_TODAY)

    assert transit.order_id == ORDER_ID
    assert transit.shipment_id == "SHIPab00001"
    assert transit.line_item_id == "item0001"
    assert transit.title == "Example item 1"
    assert transit.status_text == "Livraison prévue lundi"
    assert transit.placed_on is None
    assert transit.follow is True
    assert transit.delivered is False

    assert yesterday.status_text == "Livré : hier"
    assert yesterday.delivered_on == date(2026, 10, 23)
    assert yesterday.follow is False
    assert thursday.delivered_on == date(2026, 10, 22)
    assert dated.delivered_on == date(2026, 10, 14)
    assert caplog.text == ""


def test_a_delivered_business_card_keeps_its_key_whatever_its_place():
    card = business_card(business_order_path(), "Livré jeudi", title="Example item 6")
    other = business_card(business_order_path(), "Livré jeudi", title="Example item 9")
    (alone,) = parse_business_cards(business_history(card), FR_TODAY)
    _, moved = parse_business_cards(business_history(other, card), FR_TODAY)
    assert alone.key == moved.key
    assert alone.key != parse_business_cards(business_history(other), FR_TODAY)[0].key


def test_business_card_with_unconfirmed_wording_asks_once(caplog):
    fragment = business_history(
        business_card(business_tracker_path("SHIPab00009"), "Expédié aujourd'hui")
    )
    (parsed,) = parse_business_cards(fragment, FR_TODAY)
    assert parsed.status_text == "Expédié aujourd'hui"
    assert caplog.text.count("confirm it is right") == 1


def test_business_card_without_an_order_is_left_out_with_a_warning(caplog):
    card = business_card(business_order_path(""), "Livré jeudi", title="No order id")
    assert parse_business_cards(business_history(card, card), FR_TODAY) == []
    assert caplog.text.count("named no order") == 1


def test_a_delivered_line_without_a_readable_date_warns_once(caplog):
    page = orders_page(
        tile(DELIVERED_SHIPMENT, "Delivered to letterbox", None),
        tile("SHIPbare0001", "Delivered", None),
    )
    letterbox, bare = parse_order_tiles(page, TODAY)
    parse_order_tiles(page, TODAY)
    assert letterbox.delivered_on is None
    assert bare.delivered_on is None
    assert (
        caplog.text.count('"Delivered to letterbox" says the parcel was delivered') == 1
    )
    assert '"Delivered" says' not in caplog.text


def test_an_undated_delivered_business_card_warns(caplog):
    fragment = business_history(
        business_card(business_order_path(), "Livré la semaine dernière"),
        business_card(business_order_path(), "Livré", title="Example item 2"),
    )
    later, bare = parse_business_cards(fragment, FR_TODAY)
    assert later.delivered_on is None
    assert bare.delivered_on is None
    assert caplog.text.count("says the parcel was delivered") == 1


def test_business_list_count_and_error_flag():
    assert business_card_count(business_history()) == 0
    assert business_card_count(business_history(count=23)) == 23
    assert business_card_count("<div></div>") is None
    card = business_card(business_order_path(), "Livré")
    assert business_cards_found(business_history(card, card, count=3)) == 2
    assert business_history_failed(business_history(exception=True))
    assert not business_history_failed(business_history())


# ---------------------------------------------------------------------------
# whole-day window from an "Arriving ..." order line
# ---------------------------------------------------------------------------

ARRIVAL_TODAY = date(2026, 10, 25)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Arriving tomorrow", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Arriving today", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("Arriving Oct 27", (date(2026, 10, 27), date(2026, 10, 27))),
        ("Arriving Oct 27-29", (date(2026, 10, 27), date(2026, 10, 29))),
        ("Arriving Oct 30-Nov 2", (date(2026, 10, 30), date(2026, 11, 2))),
        ("Arriving Oct 27–29", (date(2026, 10, 27), date(2026, 10, 29))),
        # #40: day first, as amazon.de writes in English.
        ("Arriving 20 November", (date(2026, 11, 20), date(2026, 11, 20))),
        ("Arriving 3-5 November", (date(2026, 11, 3), date(2026, 11, 5))),
        ("Arriving 3 – 5 November", (date(2026, 11, 3), date(2026, 11, 5))),
        (
            "Arriving 20 November - 18 December",
            (date(2026, 11, 20), date(2026, 12, 18)),
        ),
        # #40: a weekday, the next such day; 2026-10-25 is a Sunday.
        ("Arriving Wednesday", (date(2026, 10, 28), date(2026, 10, 28))),
        ("Arriving Sunday", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("Arriving soon", None),
        ("Arriving Jan 3", (date(2027, 1, 3), date(2027, 1, 3))),
        ("Arriving today 11:00 AM - 1:15 PM", None),
        ("Arriving Foo 3", None),
        ("Arriving Feb 31", None),
        ("Morgen", None),
        ("Zustellung: Freitag", (date(2026, 10, 30), date(2026, 10, 30))),
        ("Zustellung: Sonntag", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("zustellung montag", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Ankunft Freitag", (date(2026, 10, 30), date(2026, 10, 30))),
        ("Ankunft: Montag", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Ankunft Freitag 17h - 19h", None),
        ("Zustellung: Freitag 17h - 19h", None),
        ("Zustellung: Foo", None),
        ("Ankunft heute", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("Ankunft morgen", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Zustellung heute", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("Zustellung morgen", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Zustellung heute 17h - 19h", None),
        ("Zustellung: 27. Oktober", (date(2026, 10, 27), date(2026, 10, 27))),
        (
            "Zustellung: 30. Oktober - 2. November",
            (date(2026, 10, 30), date(2026, 11, 2)),
        ),
        ("Zustellung: 3. Januar", (date(2027, 1, 3), date(2027, 1, 3))),
        # #96: amazon.de, no colon, an en dash without spaces.
        (
            "Erwartet 10. Dezember–11. Dezember",
            (date(2026, 12, 10), date(2026, 12, 11)),
        ),
        ("Erwartet 27. Oktober", (date(2026, 10, 27), date(2026, 10, 27))),
        ("Erwartet bis Mittwoch", None),
        ("Zustellung: 31. Februar", None),
        ("Zustellung: 3. Foo", None),
        # #48: amazon.es.
        ("Llega hoy", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("llega  HOY", (ARRIVAL_TODAY, ARRIVAL_TODAY)),
        ("Llega hoy 14:00 - 18:00", None),
        ("Llega mañana", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Llega MAÑANA", (date(2026, 10, 26), date(2026, 10, 26))),
        ("Llegará el 27 de noviembre", (date(2026, 11, 27), date(2026, 11, 27))),
        (
            "Llegará el jueves, 27 de noviembre",
            (date(2026, 11, 27), date(2026, 11, 27)),
        ),
        ("Llegará el 3 de enero", (date(2027, 1, 3), date(2027, 1, 3))),
        ("Llegará el 31 de febrero", None),
        ("Llegará el 3 de foo", None),
        # #72: amazon.nl.
        (
            "Wordt bezorgd tussen 3 december en 5 december",
            (date(2026, 12, 3), date(2026, 12, 5)),
        ),
        (
            "Wordt bezorgd tussen 30 december en 2 januari",
            (date(2026, 12, 30), date(2027, 1, 2)),
        ),
        ("Wordt bezorgd tussen 3 foo en 5 december", None),
        (None, None),
    ],
)
def test_arrival_days(text, expected):
    assert arrival_days(text, ARRIVAL_TODAY) == expected


def test_an_arriving_line_gives_a_whole_day_window():
    zone = ZoneInfo("Europe/Amsterdam")
    read_at = datetime(2026, 10, 25, 19, 0, tzinfo=zone)
    tiles = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Arriving tomorrow", None)), TODAY
    )
    record = build_record("amazon.nl", tiles, None, None, read_at=read_at)
    assert record["delivery_window"] == [
        "2026-10-26T00:00:00+01:00",
        "2026-10-26T23:59:59+01:00",
    ]
    parcel = normalize_parcel(record)
    assert parcel["planned_from"] == "2026-10-26T00:00:00+01:00"
    assert parcel["planned_to"] == "2026-10-26T23:59:59+01:00"


def _arrival_record(text, track=None):
    zone = ZoneInfo("Europe/Berlin")
    read_at = datetime(2026, 11, 19, 9, 0, tzinfo=zone)
    tiles = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, text, None)), read_at.date()
    )
    return normalize_parcel(
        build_record("amazon.de", tiles, None, track, read_at=read_at)
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # #40: the order line is the only source without a tracking page.
        (
            "Arriving today 6 pm – 10 pm",
            ("2026-11-19T18:00:00+01:00", "2026-11-19T22:00:00+01:00"),
        ),
        (
            "Arriving tomorrow 11:00 AM - 1:15 PM",
            ("2026-11-20T11:00:00+01:00", "2026-11-20T13:15:00+01:00"),
        ),
        # Times that cannot be read still give the day.
        (
            "Arriving today 10 pm - 6 pm",
            ("2026-11-19T00:00:00+01:00", "2026-11-19T23:59:59+01:00"),
        ),
    ],
)
def test_a_timed_arriving_line_gives_its_window(text, expected, caplog):
    parcel = _arrival_record(text)
    assert (parcel["planned_from"], parcel["planned_to"]) == expected
    assert caplog.text == ""


def test_a_timed_arriving_line_takes_its_times_from_the_tracking_page_promise():
    track = parse_track_page(
        track_page(milestone="SHIPPED", timezone="Europe/Berlin"), TODAY
    )
    # No day word in the promise: today.
    track.state["promise"] = {"promiseMessage": "Between 6 pm – 10 pm"}
    track.state["timeUntilPredictedDeliveryWindowEnd"] = 1_000
    parcel = _arrival_record("Arriving today 6 pm – 10 pm", track)
    assert parcel["planned_from"] == "2026-11-19T18:00:00+01:00"
    assert parcel["planned_to"] == "2026-11-19T22:00:00+01:00"


def test_an_unread_arriving_line_warns_once(caplog):
    for _ in range(2):
        parcel = _arrival_record("Arriving soon")
        assert parcel["planned_from"] is None
    assert caplog.text.count('"Arriving soon", in wording we cannot read') == 1


def test_a_spanish_llega_hoy_line_keeps_its_window_after_a_tracking_event(caplog):
    # #48: the status comes from the timeline once the courier scans the
    # parcel; the order line still names the day.
    zone = ZoneInfo("Europe/Madrid")
    read_at = datetime(2026, 11, 19, 6, 0, tzinfo=zone)
    tiles = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Llega hoy", None)), read_at.date()
    )
    track = parse_track_page(
        track_page(milestone="SHIPPED", timezone="Europe/Madrid"), read_at.date()
    )
    parcel = normalize_parcel(
        build_record("amazon.es", tiles, None, track, read_at=read_at)
    )
    assert parcel["status"] == ParcelStatus.IN_TRANSIT
    assert parcel["planned_from"] == "2026-11-19T00:00:00+01:00"
    assert parcel["planned_to"] == "2026-11-19T23:59:59+01:00"
    assert "cannot read" not in caplog.text


def test_an_unread_spanish_llega_line_warns_once(caplog):
    for _ in range(2):
        parcel = _arrival_record("Llega pronto")
        assert parcel["planned_from"] is None
    assert caplog.text.count('"Llega pronto", in wording we cannot read') == 1


def test_a_spanish_llega_manana_line_gives_tomorrow_as_a_whole_day(caplog):
    # #48: amazon.es, the day before delivery.
    parcel = _arrival_record("Llega mañana")
    assert parcel["planned_from"] == "2026-11-20T00:00:00+01:00"
    assert parcel["planned_to"] == "2026-11-20T23:59:59+01:00"
    assert "cannot read" not in caplog.text


@pytest.mark.parametrize(
    "text,day",
    [("In arrivo oggi", "2026-11-19"), ("In arrivo domani", "2026-11-20")],
)
def test_an_italian_in_arrivo_line_gives_a_whole_day(text, day):
    parcel = _arrival_record(text)
    assert parcel["planned_from"] == f"{day}T00:00:00+01:00"
    assert parcel["planned_to"] == f"{day}T23:59:59+01:00"


def test_an_italian_collected_line_gives_its_day():
    tiles = parse_order_tiles(
        orders_page(tile(ACTIVE_SHIPMENT, "Ritirato 25 ottobre", None)),
        date(2026, 11, 19),
    )
    assert tiles[0].delivered_on == date(2026, 10, 25)


def test_an_italian_order_date_stays_out_of_the_title():
    # amazon.it: "<title>, Ordine effettuato il: <day> <month> <year>, <status>".
    [line] = parse_order_tiles(
        orders_page(
            tile(
                ACTIVE_SHIPMENT,
                "In arrivo domani",
                None,
                placed="2 ottobre 2026",
                placed_anchor="Ordine effettuato il:",
            )
        ),
        TODAY,
    )
    assert line.title == "Example Widget, Blue"
    assert line.placed_on == date(2026, 10, 2)
    assert line.status_text == "In arrivo domani"


def test_a_german_zustellung_weekday_line_gives_a_whole_day_window():
    # amazon.de, a Saturday: "Zustellung: Freitag" is the coming Friday.
    zone = ZoneInfo("Europe/Berlin")
    read_at = datetime(2026, 11, 14, 19, 0, tzinfo=zone)
    tiles = parse_order_tiles(
        orders_page(
            tile(
                ACTIVE_SHIPMENT,
                "Zustellung: Freitag",
                None,
                placed="2. November 2026",
                placed_anchor="Bestellung aufgegeben",
            )
        ),
        read_at.date(),
    )
    record = build_record("amazon.de", tiles, None, None, read_at=read_at)
    parcel = normalize_parcel(record)
    assert parcel["planned_from"] == "2026-11-20T00:00:00+01:00"
    assert parcel["planned_to"] == "2026-11-20T23:59:59+01:00"


def _untrackable(
    promise: str,
    exception: str = "UNTRACKABLE_STILL_EXPECTED_DELIVERED",
    short_status: str = "IN_TRANSIT",
) -> object:
    info = parse_track_page(
        track_page(
            tracking_id=None, carrier=None, milestone=None, short_status=short_status
        ),
        TODAY,
    )
    info.state["exceptionStateIdentifier"] = exception
    info.state["promise"] = {"promiseMessage": promise}
    return info


def test_untrackable_shipment_keeps_its_promised_day():
    info = _untrackable("Wahrscheinlich 14. Oktober zugestellt")
    record = build_record(COUNTRY, _tiles("Unterwegs"), None, info)
    assert record["promised_on"] == "2026-10-14"


def test_untrackable_shipment_past_its_promise_keeps_its_promised_day():
    # #108: amazon.fr, a parcel that was never scanned.
    info = _untrackable(
        "Était prévu le 8 octobre",
        "UNTRACKABLE_POST_PROMISED_DELIVERY_DATE",
        "UNTRACKABLE",
    )
    record = build_record(COUNTRY, _tiles("Était prévu le 8 octobre"), None, info)
    assert record["promised_on"] == "2026-10-08"


def test_promised_day_is_read_only_for_an_untrackable_shipment():
    info = parse_track_page(track_page(), TODAY)
    info.state["promise"] = {"promiseMessage": "Wahrscheinlich 14. Oktober zugestellt"}
    assert build_record(COUNTRY, _tiles(), None, info)["promised_on"] is None


def test_untrackable_promise_without_a_day_warns_once(caplog):
    info = _untrackable("Wahrscheinlich bald zugestellt")
    assert build_record(COUNTRY, _tiles("Unterwegs"), None, info)["promised_on"] is None
    build_record(COUNTRY, _tiles("Unterwegs"), None, info)
    assert caplog.text.count("Wahrscheinlich bald zugestellt") == 1


def test_amazon_com_drops_the_map_key_in_its_own_casing():
    # #32: amazon.com writes "hereMapsAPIKey".
    page = track_page().replace("hereMapsApiKey", "hereMapsAPIKey")
    info = parse_track_page(page, TODAY)
    assert FAKE_MAPS_KEY not in str(info.state)
    assert "customerId" in info.state


@pytest.mark.parametrize(
    "header", ["Delivery facilitated by Amazon", "Shipped with Amazon"]
)
def test_amazon_com_headers_name_amazon_logistics(header, caplog):
    # #62: amazon.com's headers for a parcel Amazon delivers itself.
    info = parse_track_page(track_page(carrier_header=header), TODAY)
    assert info.carrier_code == "Amazon"


@pytest.mark.parametrize(
    ("text", "status", "expected"),
    [
        # #62: amazon.com's revised estimate once the van has left.
        (
            "Now arriving today 2:15 PM - 4:15 PM",
            ParcelStatus.IN_TRANSIT,
            ("2026-11-19T14:15:00+01:00", "2026-11-19T16:15:00+01:00"),
        ),
        (
            "Now arriving today 2 PM - 4 PM",
            ParcelStatus.IN_TRANSIT,
            ("2026-11-19T14:00:00+01:00", "2026-11-19T16:00:00+01:00"),
        ),
        (
            "Now arriving tomorrow",
            ParcelStatus.IN_TRANSIT,
            ("2026-11-20T00:00:00+01:00", "2026-11-20T23:59:59+01:00"),
        ),
        (
            "Arriving now",
            ParcelStatus.OUT_FOR_DELIVERY,
            ("2026-11-19T00:00:00+01:00", "2026-11-19T23:59:59+01:00"),
        ),
        # Read at 09:00: this night's window has passed, so it is the next.
        (
            "Arriving overnight 1 AM – 6 AM",
            ParcelStatus.IN_TRANSIT,
            ("2026-11-20T01:00:00+01:00", "2026-11-20T06:00:00+01:00"),
        ),
        (
            "Arriving overnight 11 PM – 6 AM",
            ParcelStatus.IN_TRANSIT,
            ("2026-11-19T23:00:00+01:00", "2026-11-20T06:00:00+01:00"),
        ),
        (
            "Arriving overnight 1 AM – 11 AM",
            ParcelStatus.IN_TRANSIT,
            ("2026-11-19T01:00:00+01:00", "2026-11-19T11:00:00+01:00"),
        ),
    ],
)
def test_amazon_com_arrival_wording(text, status, expected, caplog):
    parcel = _arrival_record(text)
    assert parcel["status"] == status
    assert (parcel["planned_from"], parcel["planned_to"]) == expected
    assert caplog.text == ""


def test_an_unreadable_overnight_line_warns_once(caplog):
    for _ in range(2):
        assert _arrival_record("Arriving overnight soon")["planned_from"] is None
    assert caplog.text.count('"Arriving overnight soon", in wording') == 1


def test_an_overnight_line_takes_its_window_from_the_tracking_page_promise():
    track = parse_track_page(
        track_page(milestone="SHIPPED", timezone="Europe/Berlin"), TODAY
    )
    track.state["promise"] = {"promiseMessage": "Arriving overnight 1 AM – 6 AM"}
    track.state["timeUntilPredictedDeliveryWindowEnd"] = 1_000
    parcel = _arrival_record("Arriving overnight 1 AM – 6 AM", track)
    assert parcel["planned_from"] == "2026-11-20T01:00:00+01:00"
    assert parcel["planned_to"] == "2026-11-20T06:00:00+01:00"


def test_an_overnight_promise_needs_no_countdown(caplog):
    # #62: amazon.com sends none.
    state = {
        "timezone": "America/Chicago",
        "promise": {"promiseMessage": "Arriving overnight 1 AM – 6 AM"},
    }
    read_at = datetime(2026, 11, 24, 16, 17, tzinfo=ZoneInfo("America/Chicago"))
    assert delivery_window(state, read_at) == (
        "2026-11-25T01:00:00-06:00",
        "2026-11-25T06:00:00-06:00",
    )
    assert caplog.text == ""


@pytest.mark.parametrize(
    "text",
    [
        # #62: Amazon Now.
        "Delivered in 12 mins",
        # #104: a same-day order.
        "Delivered in 2 hrs 26 mins",
        "Delivered in 1 hr",
    ],
)
def test_a_delivery_duration_line_is_delivered_without_a_warning(text, caplog):
    # The line names no day; the day it is seen stands in.
    (parsed,) = parse_order_tiles(
        orders_page(tile(DELIVERED_SHIPMENT, text, None)), TODAY
    )
    assert parsed.delivered
    assert "gave no date we could read" not in caplog.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # #62: amazon.com.
        ("Delivered on November 25 at 9:02 PM", "21:02"),
        ("Delivered November 25", None),
    ],
)
def test_a_delivered_line_keeps_its_time(text, expected, caplog):
    (parsed,) = parse_order_tiles(
        orders_page(tile(DELIVERED_SHIPMENT, text, None, placed="November 20, 2026")),
        date(2026, 11, 27),
    )
    assert parsed.delivered_on == date(2026, 11, 25)
    record = build_record("amazon.com", [parsed], None, None)
    assert record["delivered_time"] == expected
    assert "gave no date we could read" not in caplog.text


def _multi_shipment_pop(*paths):
    links = "".join(f'<a href="{p}">Track package</a>' for p in paths)
    return f"<html><body>{links}</body></html>"


def test_an_order_with_several_shipments_links_each_its_own_page():
    # #61: amazon.com; the first link used to go to every line of the order.
    first, second = track_path("SHIPfirst01"), track_path("SHIPsecond1")
    page = _multi_shipment_pop(first, second)
    assert parse_track_link(page, "SHIPsecond1") == second
    assert parse_track_link(page, "SHIPfirst01") == first
    assert parse_track_link(page, "SHIPother01") is None


def test_a_line_not_yet_dispatched_never_takes_a_shipped_line_s_page():
    page = _multi_shipment_pop(track_path("SHIPfirst01"))
    assert parse_track_link(page, "") is None


def test_a_link_naming_no_shipment_is_taken_only_without_a_match():
    bare = "/-/en/gp/your-account/ship-track?itemId=item0001&orderId=" + ORDER_ID
    own = track_path("SHIPfirst01")
    assert parse_track_link(_multi_shipment_pop(bare, own), "SHIPfirst01") == own
    assert parse_track_link(_multi_shipment_pop(bare), "SHIPfirst01") == bare
    assert parse_track_link(_multi_shipment_pop(bare), "") == bare


def test_an_item_link_is_not_an_unshipped_line_s_once_its_order_shipped():
    # #65: amazon.com; the item's page shows the shipped package instead.
    bare = "/-/en/gp/your-account/ship-track?itemId=item0002&orderId=" + ORDER_ID
    assert parse_track_link(_multi_shipment_pop(bare), "", order_shipped=True) is None
    assert parse_track_link(_multi_shipment_pop(bare), "SHIPfirst01", True) == bare


# ---------------------------------------------------------------------------
# live map
# ---------------------------------------------------------------------------


def test_the_live_map_token_is_read_from_the_tracking_page():
    assert parse_track_page(track_page(live_token=LIVE_TOKEN), TODAY).live_token == (
        LIVE_TOKEN
    )
    assert parse_track_page(track_page(), TODAY).live_token is None


def test_the_live_map_gives_the_driver_s_position_and_stops():
    reading = parse_live_location(live_answer())

    assert reading.state == "PICKED_UP"
    assert reading.stops_remaining == 5
    assert reading.position.latitude == DRIVER_LAT
    assert reading.position.longitude == DRIVER_LON
    assert reading.position.accuracy == 4.7
    assert reading.position.located_at == datetime(
        2026, 9, 21, 14, 13, 20, tzinfo=timezone.utc
    )
    # The delivery address sits in the same answer and is never read.
    assert str(HOME_LAT) not in str(reading)


def test_the_driver_at_the_door_has_no_stop_count():
    reading = parse_live_location(live_answer(state="YOU_ARE_NEXT", stops=None))
    assert reading.state == "YOU_ARE_NEXT"
    assert reading.stops_remaining is None


def test_a_delivered_parcel_has_no_driver_position():
    reading = parse_live_location(
        live_answer(state="DELIVERED", stops=None, position=False)
    )
    assert reading.state == "DELIVERED"
    assert reading.position is None


def test_a_position_without_a_timestamp_is_still_a_position():
    reading = parse_live_location(live_answer(located_at=None))
    assert reading.position.located_at is None


def test_a_timestamp_in_milliseconds_reads_the_same():
    reading = parse_live_location(live_answer(located_at=1_790_000_000_000))
    assert reading.position.located_at == datetime(
        2026, 9, 21, 14, 13, 20, tzinfo=timezone.utc
    )


def test_an_impossible_timestamp_keeps_the_position():
    reading = parse_live_location(live_answer(located_at=10**30))
    assert reading.position.located_at is None
    assert reading.position.latitude == DRIVER_LAT


@pytest.mark.parametrize("stops", ["", "a few", True])
def test_an_unreadable_stop_count_is_left_out(stops):
    assert parse_live_location(live_answer(stops=stops)).stops_remaining is None


def test_a_coordinate_that_is_not_a_number_drops_the_position():
    answer = live_answer()
    geo = answer["packageLocationDetails"]["transporterDetails"]["geoLocation"]
    geo["latitude"] = True
    assert parse_live_location(answer).position is None


@pytest.mark.parametrize(
    "payload",
    [
        LIVE_TOKEN_REFUSED,
        None,
        [],
        {"success": True},
        {"success": True, "packageLocationDetails": {"stopsRemaining": "2"}},
    ],
)
def test_a_failed_or_odd_answer_gives_no_reading(payload):
    reading = parse_live_location(payload)
    assert reading is None or reading.position is None


def test_a_refused_token_is_told_apart():
    assert live_token_rejected(LIVE_TOKEN_REFUSED)
    assert not live_token_rejected(live_answer())
    assert not live_token_rejected("INVALID_TOKEN")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (
            '{"nextStartIndex":10,"timeFilter":"months-3"}',
            "/your-orders/orders?startIndex=10",
        ),
        ('{"nextStartIndex":0}', None),
        ('{"nextStartIndex":"10"}', None),
        ('{"timeFilter":"months-3"}', None),
        ("not json", None),
    ],
)
def test_the_next_chunk_of_an_orders_list_comes_from_its_chunk_state(state, expected):
    page = (
        '<script type="a-state" data-a-state="{&quot;key&quot;:&quot;chunkState&quot;}">'
        + state
        + "</script>"
    )
    assert orders_chunk_link(page) == expected


def test_a_page_without_a_chunk_state_has_no_next_chunk():
    other = '<script type="a-state" data-a-state="{&quot;key&quot;:&quot;other&quot;}">{"nextStartIndex":10}</script>'
    assert orders_chunk_link(other) is None


def _merchant(name_html: str, shipment: str | None) -> str:
    import base64

    grouping = ""
    if shipment:
        payload = f'{{_v:1,o:"000-0000001-0000001",p:1,s:"{shipment}"}}'.encode()
        encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        grouping = f' data-oui-grouping-id="amzn1.rexfed.grouping.{encoded}"'
    return (
        f'<div data-oui-component="orderedMerchant" data-oui-variant="MOBILE"{grouping}>'
        f'<span class="a-size-small">{name_html}</span></div>'
    )


def test_the_seller_of_this_shipment_is_read_in_any_language():
    page = _merchant(
        'Verkocht door : <a class="a-link-normal" href="/gp/aag/main?seller=X">'
        "EXAMPLE EU</a>",
        "Tfirst0001",
    ) + _merchant("Sold by: Other Shop", "Tsecond001")
    assert parse_seller(page, "Tfirst0001") == "EXAMPLE EU"
    assert parse_seller(page, "Tsecond001") == "Other Shop"


def test_without_a_grouping_only_a_single_seller_is_taken():
    assert parse_seller(_merchant("Verkauft von: Amazon.de", None), "T1") == (
        "Amazon.de"
    )
    two = _merchant("Vendu par : A", None) + _merchant("Vendu par : B", None)
    assert parse_seller(two, "T1") is None
    assert parse_seller("<html></html>", "T1") is None

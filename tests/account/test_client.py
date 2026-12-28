"""Tests for the Amazon page client: auth, fan-out caps and failure mapping."""

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.amazon_orders.account import client as client_module
from custom_components.amazon_orders.account.client import AmazonClient
from custom_components.amazon_orders.account.errors import (
    AmazonApiError,
    AmazonAuthError,
    AmazonLiveRefusedError,
)
from custom_components.amazon_orders.account.pages import business_cards_found
from custom_components.amazon_orders.account.parcels import (
    normalize_parcel,
    resolve_status,
)
from custom_components.amazon_orders.const import MAX_ORDER_PAGES, ParcelStatus

from ..fakes import FakeResponse, FakeSession
from ..payloads import (
    ACTIVE_CODE,
    BUSINESS_TOKEN,
    COUNTRY,
    DELIVERED_CODE,
    DELIVERED_EVENTS,
    DRIVER_LAT,
    FAKE_PHOTO_URL,
    FEEDBACK_PATH,
    LIVE_TOKEN,
    LIVE_TOKEN_REFUSED,
    ORDER_DETAILS_URL,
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

COOKIES = {
    "response": {
        "tokens": {
            "cookies": {
                f".{COUNTRY}": [
                    {
                        "Name": "session-id",
                        "Value": '"abc"',
                        "Path": "/",
                        "Secure": True,
                    },
                    {"Name": "at-main", "Value": "def", "Secure": False},
                ]
            }
        }
    }
}


def _day(offset_days: int) -> str:
    moment = date.today() - timedelta(days=offset_days)
    return f"{moment.day} {moment:%B}"


def _placed(offset_days: int) -> str:
    moment = date.today() - timedelta(days=offset_days)
    return f"{moment.day} {moment:%B %Y}"


def _delivered_tile(shipment: str, days_ago: int = 1, **kwargs) -> str:
    return tile(
        shipment,
        f"Delivered {_day(days_ago)}",
        placed=_placed(days_ago + 2),
        **kwargs,
    )


def _active_tile(shipment: str, **kwargs) -> str:
    return tile(shipment, "Arriving today", None, placed=_placed(1), **kwargs)


def _session(*tiles: str, orders_status: int = 200) -> FakeSession:
    session = FakeSession()
    session.add("POST", "/ap/exchangetoken/cookies", FakeResponse(200, COOKIES))
    session.add("GET", "/gp/css/order-history", FakeResponse(200, orders_page()))
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(orders_status, orders_page(*tiles)),
    )
    return session


MOBILE_SHIP_TO = (
    '<div data-component="shippingAddressOUI">'
    '<div data-oui-component="shippingAddress" data-oui-variant="DEFAULT">'
    '<div class="a-section"><h4 class="a-size-medium">Ship to</h4>'
    "<div>JANE DOE</div><div>1 TEST ST<br>TESTVILLE, TX 75001</div>"
    "<div>United States</div></div></div></div>"
)


def _shipment(session: FakeSession, shipment: str, *, tracked: bool = True, **page):
    """Script the pop page (and track page) for one shipment."""
    path = track_path(shipment)
    session.add(
        "GET",
        f"pop?ref=ppx_test&orderId=000-0000001-0000001&lineItemId=lineitem0001&shipmentId={shipment}",
        FakeResponse(200, pop_page(path if tracked else None)),
    )
    if tracked:
        session.add(
            "GET",
            f"orderId=000-0000001-0000001&shipmentId={shipment}",
            FakeResponse(200, track_page(**page)),
        )


def _client(session: FakeSession) -> AmazonClient:
    return AmazonClient(COUNTRY, "refresh", session)


def _gets(session: FakeSession) -> list[str]:
    return [url for method, url, _ in session.calls if method == "GET"]


# ---------------------------------------------------------------------------
# a normal poll
# ---------------------------------------------------------------------------


LIVE = "/progress-tracker/package/actions/map-tracking-deans-proxy"


async def _live_client(*answers) -> tuple[AmazonClient, FakeSession]:
    """A client whose last poll read an out-for-delivery parcel's live token."""
    session = _session(_active_tile("SHIPactive1"))
    _shipment(
        session,
        "SHIPactive1",
        milestone="OUT_FOR_DELIVERY",
        tracking_id=ACTIVE_CODE,
        live_token=LIVE_TOKEN,
    )
    client = _client(session)
    await client.async_get_parcels()
    if answers:
        session.add("POST", LIVE, *answers)
    return client, session


def _live_posts(session: FakeSession) -> list[dict]:
    return [kw["data"] for method, url, kw in session.calls if LIVE in url]


async def test_the_live_map_is_asked_with_the_token_of_the_last_poll():
    client, session = await _live_client(FakeResponse(200, live_answer()))

    reading = await client.async_live_location(ACTIVE_CODE)

    assert reading.position.latitude == DRIVER_LAT
    assert _live_posts(session) == [
        {"trackingId": ACTIVE_CODE, "csrfToken": LIVE_TOKEN}
    ]


async def test_the_live_token_stays_with_the_client_not_the_record():
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", tracking_id=ACTIVE_CODE, live_token=LIVE_TOKEN)

    [record] = await _client(session).async_get_parcels()

    assert LIVE_TOKEN not in json.dumps(record, default=str)


async def test_a_parcel_without_a_live_token_is_not_asked_for():
    client, session = await _live_client()

    assert await client.async_live_location("SOMEOTHERCODE") is None
    assert _live_posts(session) == []


async def test_a_refused_live_token_is_renewed_from_the_tracking_page():
    client, session = await _live_client(
        FakeResponse(200, LIVE_TOKEN_REFUSED), FakeResponse(200, live_answer())
    )
    fresh = "FRESHLIVETOKEN" + "1" * 46
    session.add(
        "GET",
        "shipmentId=SHIPactive1",
        FakeResponse(200, track_page(tracking_id=ACTIVE_CODE, live_token=fresh)),
    )

    reading = await client.async_live_location(ACTIVE_CODE)

    assert reading is not None
    assert [post["csrfToken"] for post in _live_posts(session)] == [LIVE_TOKEN, fresh]


async def test_a_tracking_page_without_a_new_token_ends_the_attempt():
    client, session = await _live_client(FakeResponse(200, LIVE_TOKEN_REFUSED))
    session.add(
        "GET", "shipmentId=SHIPactive1", FakeResponse(200, track_page(tracking_id=None))
    )

    with pytest.raises(AmazonLiveRefusedError):
        await client.async_live_location(ACTIVE_CODE)
    assert len(_live_posts(session)) == 1


async def test_a_fresh_token_refused_again_warns_once_and_raises(caplog):
    client, session = await _live_client(
        FakeResponse(200, LIVE_TOKEN_REFUSED), FakeResponse(200, LIVE_TOKEN_REFUSED)
    )
    fresh = "FRESHLIVETOKEN" + "1" * 46
    session.add(
        "GET",
        "shipmentId=SHIPactive1",
        FakeResponse(200, track_page(tracking_id=ACTIVE_CODE, live_token=fresh)),
    )

    with pytest.raises(AmazonLiveRefusedError):
        await client.async_live_location(ACTIVE_CODE)

    assert len(_live_posts(session)) == 2
    assert "refused a token fresh from the tracking page" in caplog.text


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_live_session_raises_without_a_reauth(status):
    client, _ = await _live_client(FakeResponse(status, ""))

    with pytest.raises(AmazonLiveRefusedError) as err:
        await client.async_live_location(ACTIVE_CODE)

    assert err.value.status_code == status
    # Never a reauth: the account's own poll decides that.
    assert not isinstance(err.value, AmazonAuthError)


@pytest.mark.parametrize("status", [429, 500])
async def test_a_refused_live_request_raises_with_its_status(status):
    client, _ = await _live_client(FakeResponse(status, ""))

    with pytest.raises(AmazonApiError) as err:
        await client.async_live_location(ACTIVE_CODE)

    assert err.value.status_code == status
    # Never a reauth: the account's own poll decides that.
    assert not isinstance(err.value, AmazonAuthError)


async def test_a_live_answer_that_is_not_json_raises():
    client, _ = await _live_client(FakeResponse(200, ValueError("html")))

    with pytest.raises(AmazonLiveRefusedError):
        await client.async_live_location(ACTIVE_CODE)


async def test_the_live_token_is_forgotten_with_its_shipment():
    client, session = await _live_client()
    session.add(
        "GET",
        "your-orders/orders",
        FakeResponse(body=orders_page(_delivered_tile("D1"))),
    )
    _shipment(session, "D1", tracking_id=DELIVERED_CODE)
    await client.async_get_parcels()

    assert await client.async_live_location(ACTIVE_CODE) is None


async def test_poll_authenticates_then_reads_orders_pop_and_track():
    session = _session(_active_tile("SHIPactive1"))
    _shipment(
        session,
        "SHIPactive1",
        events=DELIVERED_EVENTS[1:],
        milestone="IN_PROGRESS",
        tracking_id=ACTIVE_CODE,
    )

    records = await _client(session).async_get_parcels()

    assert [r["tracking_id"] for r in records] == [ACTIVE_CODE]
    assert records[0]["carrier_code"] == "DRAGONFLY"
    assert records[0]["milestone"] == "IN_PROGRESS"
    posts = [url for method, url, _ in session.calls if method == "POST"]
    # Only the cookie exchange: the access token is never needed.
    assert len(posts) == 1
    assert posts[0].endswith("/ap/exchangetoken/cookies")
    gets = _gets(session)
    assert gets[0].endswith("/your-orders/orders")
    assert "your-orders/pop" in gets[1]
    assert "ship-track" in gets[2]
    # Page loads identify as a mobile browser.
    assert "iPhone" in session.calls[2][2]["headers"]["User-Agent"]


async def test_the_photo_link_stays_with_the_client_not_the_record():
    session = _session(_delivered_tile("D1"))
    _shipment(session, "D1", delivery_photo=FAKE_PHOTO_URL)
    client = _client(session)

    [record] = await client.async_get_parcels()

    assert "amazonaws" not in str(record)
    assert record["delivery_photo_entity_id"] is None
    shipment = (record["order_id"], record["shipment_id"], record["package_id"])
    assert client.delivery_photo_url(shipment) == FAKE_PHOTO_URL
    assert client.delivery_photo_url(("other", "x", "1")) is None


async def test_the_photo_link_is_forgotten_with_its_shipment():
    session = _session(_delivered_tile("D1"))
    _shipment(session, "D1", delivery_photo=FAKE_PHOTO_URL)
    client = _client(session)
    [record] = await client.async_get_parcels()
    shipment = (record["order_id"], record["shipment_id"], record["package_id"])

    session.add("GET", "your-orders/orders", FakeResponse(body=orders_page()))
    session.add("GET", "order-history", FakeResponse(body=orders_page()))
    assert await client.async_get_parcels() == []

    assert client.delivery_photo_url(shipment) is None


async def test_fetching_a_photo_returns_its_bytes_and_type():
    session = FakeSession()
    session.add(
        "GET", "amazonaws", FakeResponse(body=b"jpeg", content_type="image/jpeg")
    )
    assert await _client(session).async_fetch_photo(FAKE_PHOTO_URL) == (
        b"jpeg",
        "image/jpeg",
    )


async def test_fetching_a_dead_photo_link_raises():
    session = FakeSession()
    session.add("GET", "amazonaws", FakeResponse(status=403))
    with pytest.raises(AmazonApiError):
        await _client(session).async_fetch_photo(FAKE_PHOTO_URL)


@pytest.mark.parametrize("zone", [None, "Nowhere/Land", "../etc/passwd", "x" * 5000])
async def test_an_unusable_page_zone_dates_the_timeline_in_ha_zone(zone):
    session = _session(_delivered_tile("D1"))
    _shipment(session, "D1", events=DELIVERED_EVENTS[:1], timezone=zone)
    original = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("America/New_York"))
    try:
        [record] = await _client(session).async_get_parcels()
    finally:
        dt_util.set_default_time_zone(original)

    assert record["events"][0]["timestamp"].endswith("-04:00")


async def test_a_page_zone_dates_the_timeline():
    session = _session(_delivered_tile("D1"))
    _shipment(session, "D1", events=DELIVERED_EVENTS[:1], timezone="Europe/Amsterdam")

    [record] = await _client(session).async_get_parcels()

    assert record["events"][0]["timestamp"].endswith("+02:00")


async def test_exchanged_cookies_land_in_the_session_jar():
    session = _session()
    await _client(session).async_get_parcels()

    stored = [call.args for call in session.cookie_jar.update_cookies.call_args_list]
    assert len(stored) == 2
    cookie, url = stored[0]
    assert cookie["session-id"].value == "abc"
    assert cookie["session-id"]["domain"] == f".{COUNTRY}"
    assert cookie["session-id"]["path"] == "/"
    assert str(url) == f"https://www.{COUNTRY}/"
    assert not stored[1][0]["at-main"]["secure"]


async def test_a_delivered_shipment_is_read_once_and_then_cached():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    client = _client(session)

    first = await client.async_get_parcels()
    reads_after_first = len(_gets(session))
    second = await client.async_get_parcels()

    assert second == first
    assert first[0]["milestone"] == "DELIVERED"
    # Only the orders page was loaded again.
    assert len(_gets(session)) == reads_after_first + 1


async def test_a_delivered_milestone_without_a_date_is_read_again_the_next_day():
    session = _session(_active_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=[], milestone="DELIVERED")
    client = _client(session)

    await client.async_get_parcels()
    await client.async_get_parcels()
    assert sum("ship-track" in url for url in _gets(session)) == 2

    (key,) = client._undated
    client._undated[key] = client_module.dt_util.now().date() - timedelta(days=1)
    await client.async_get_parcels()
    await client.async_get_parcels()
    assert sum("ship-track" in url for url in _gets(session)) == 3
    assert client._undated == {}


async def test_a_parcel_collected_from_a_locker_is_cached_too():
    session = _session(_active_tile("SHIPlocker1"))
    _shipment(
        session,
        "SHIPlocker1",
        milestone=None,
        short_status="PICKED_UP",
        events=DELIVERED_EVENTS,
    )
    client = _client(session)

    await client.async_get_parcels()
    await client.async_get_parcels()
    assert sum("ship-track" in url for url in _gets(session)) == 1


async def test_a_parcel_waiting_at_a_pickup_point_is_read_until_collected():
    # #81: its order line already reads delivered, and keeps doing so for days.
    session = _session(_delivered_tile("SHIPpickup1", days_ago=2))
    _shipment(
        session,
        "SHIPpickup1",
        milestone=None,
        short_status="AVAILABLE_FOR_PICKUP",
        events=DELIVERED_EVENTS,
    )
    client = _client(session)

    [first] = await client.async_get_parcels()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, orders_page(_delivered_tile("SHIPpickup1", days_ago=9))),
    )
    [second] = await client.async_get_parcels()

    assert resolve_status(first) is ParcelStatus.AT_PICKUP_POINT
    assert resolve_status(second) is ParcelStatus.AT_PICKUP_POINT
    assert sum("ship-track" in url for url in _gets(session)) == 2
    assert client._final == {}


async def test_in_flight_shipment_is_re_read_every_poll():
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")
    client = _client(session)

    await client.async_get_parcels()
    await client.async_get_parcels()

    assert sum("ship-track" in url for url in _gets(session)) == 2


def _redirected(session: FakeSession, shipment: str, *responses: FakeResponse):
    """Script an in-flight shipment whose tracking page answers ``responses``."""
    _shipment(session, shipment, milestone="IN_PROGRESS")
    session.add("GET", f"orderId=000-0000001-0000001&shipmentId={shipment}", *responses)


def _track_agents(session: FakeSession) -> list[str]:
    return [
        "iPhone" if "iPhone" in kwargs["headers"]["User-Agent"] else "desktop"
        for method, url, kwargs in session.calls
        if method == "GET" and "ship-track" in url
    ]


def _shipment_of(record: dict) -> tuple:
    return (record["order_id"], record["shipment_id"], record["package_id"])


MOBILE_DETAILS = FakeResponse(200, order_details_page(), url=ORDER_DETAILS_URL)


async def test_a_tracking_page_sent_to_order_details_is_read_as_a_desktop():
    session = _session(_active_tile("SHIPactive1"))
    _redirected(
        session,
        "SHIPactive1",
        MOBILE_DETAILS,
        FakeResponse(
            200, track_page(milestone="IN_PROGRESS", events=DELIVERED_EVENTS[1:])
        ),
    )
    client = _client(session)

    records = await client.async_get_parcels()
    await client.async_get_parcels()

    assert records[0]["milestone"] == "IN_PROGRESS"
    assert records[0]["events"]
    # The next poll asks as a desktop straight away.
    assert _track_agents(session) == ["iPhone", "desktop", "desktop"]


async def test_order_details_for_a_desktop_too_reads_the_photo_from_it(caplog):
    session = _session(_active_tile("SHIPactive1"))
    _redirected(session, "SHIPactive1", MOBILE_DETAILS)
    client = _client(session)

    records = await client.async_get_parcels()
    await client.async_get_parcels()

    assert client.delivery_photo_url(_shipment_of(records[0])) == FAKE_PHOTO_URL
    assert _track_agents(session) == ["iPhone", "desktop", "iPhone"]
    assert caplog.text.count("for a desktop browser too") == 1


async def test_a_desktop_refused_keeps_the_sign_in_and_the_mobile_page():
    session = _session(_active_tile("SHIPactive1"))
    _redirected(session, "SHIPactive1", MOBILE_DETAILS, FakeResponse(403, "refused"))
    client = _client(session)

    records = await client.async_get_parcels()

    assert client.delivery_photo_url(_shipment_of(records[0])) == FAKE_PHOTO_URL
    assert _track_agents(session) == ["iPhone", "desktop"]


async def test_a_desktop_refused_later_falls_back_to_the_mobile_page():
    session = _session(_active_tile("SHIPactive1"))
    _redirected(
        session,
        "SHIPactive1",
        MOBILE_DETAILS,
        FakeResponse(200, track_page(milestone="IN_PROGRESS")),
        FakeResponse(403, "refused"),
        MOBILE_DETAILS,
    )
    client = _client(session)

    await client.async_get_parcels()
    records = await client.async_get_parcels()

    assert client.delivery_photo_url(_shipment_of(records[0])) == FAKE_PHOTO_URL
    assert _track_agents(session) == ["iPhone", "desktop", "desktop", "iPhone"]


async def test_delivered_long_ago_is_not_followed():
    session = _session(_delivered_tile("SHIPold0001", days_ago=30))
    assert await _client(session).async_get_parcels() == []
    assert len(_gets(session)) == 1  # the orders page only


async def test_untracked_shipment_stays_order_level():
    session = _session(_active_tile("SHIPnotrack1"))
    _shipment(session, "SHIPnotrack1", tracked=False)

    (record,) = await _client(session).async_get_parcels()

    assert record["barcode_source"] == "shipment_key"
    assert record["tracking_id"] is None
    assert not any("ship-track" in url for url in _gets(session))


async def test_a_shipped_line_without_a_tracking_link_warns_once(caplog):
    session = _session(_active_tile("SHIPnotrack1"), _delivered_tile("SHIPnotrack2"))
    _shipment(session, "SHIPnotrack1", tracked=False)
    _shipment(session, "SHIPnotrack2", tracked=False)
    client = _client(session)

    await client.async_get_parcels()
    await client.async_get_parcels()

    assert caplog.text.count("linked to no tracking page") == 1


async def test_delivered_shipment_without_a_tracking_page_is_final_too():
    session = _session(_delivered_tile("SHIPnotrack1"))
    _shipment(session, "SHIPnotrack1", tracked=False)
    client = _client(session)

    await client.async_get_parcels()
    await client.async_get_parcels()

    assert sum("pop?" in url for url in _gets(session)) == 1


async def test_a_line_linking_straight_to_its_tracking_page_costs_one_read():
    path = progress_tracker_path("SHIPfr00001")
    session = _session(
        tile(
            "SHIPfr00001",
            "Arrive aujourd'hui dans la tranche horaire suivante : 14:00 - 16:30",
            None,
            placed_anchor="Commande effectuée le",
            placed=_placed(1),
            href=path,
        )
    )
    session.add(
        "GET",
        "progress-tracker/package?",
        FakeResponse(
            200,
            track_page(
                tracking_id=ACTIVE_CODE,
                carrier_header="Livraison par Amazon",
                tracking_label="Numéro de suivi :",
                milestone="OUT_FOR_DELIVERY",
                short_status="OUT_FOR_DELIVERY",
                timezone="Europe/Paris",
                events=[
                    (
                        "samedi 24 octobre",
                        "13:51",
                        "En cours de livraison",
                        "Ville, FR",
                    ),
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
            ),
        ),
    )

    (record,) = await _client(session).async_get_parcels()

    assert _gets(session)[1:] == [f"https://www.{COUNTRY}{path}"]
    assert record["track_path"] == path
    parcel = normalize_parcel(record, include_history=True)
    assert parcel["barcode"] == ACTIVE_CODE
    assert parcel["carrier"] == "Amazon"
    assert parcel["status"] == "out_for_delivery"
    assert [entry["status"] for entry in parcel["history"]] == [
        "in_transit",
        "in_transit",
        "out_for_delivery",
    ]


async def test_a_delivered_line_skips_the_feedback_survey_for_ship_track():
    path = track_path("SHIPfr00002")
    session = _session(
        tile(
            "SHIPfr00002",
            f"Livré : {_day(1)}",
            None,
            placed_anchor="Commande effectuée le",
            placed=_placed(3),
        )
    )
    session.add(
        "GET",
        "pop?",
        FakeResponse(
            200,
            f'<html><body><a href="{FEEDBACK_PATH}">Avis</a>'
            f'<a href="{path}">Suivre</a></body></html>',
        ),
    )
    session.add(
        "GET",
        "ship-track?",
        FakeResponse(
            200,
            track_page(
                tracking_id=DELIVERED_CODE,
                carrier_header="Livraison par Amazon",
                short_status="DELIVERED",
                events=[("samedi 24 octobre", "15:40", "Livré", "Ville, FR")],
            ),
        ),
    )

    (record,) = await _client(session).async_get_parcels()

    gets = _gets(session)
    assert len(gets) == 3
    assert "ship-track" in gets[2]
    assert not any("delivery-feedback" in url for url in gets)
    assert normalize_parcel(record)["status"] == "delivered"


async def test_a_not_yet_dispatched_tracking_page_is_not_reported_empty(caplog):
    path = progress_tracker_path("SHIPfr00007")
    session = _session(
        tile(
            "SHIPfr00007",
            "Livraison prévue mardi",
            None,
            placed_anchor="Commande effectuée le",
            placed=_placed(1),
            href=path,
        )
    )
    session.add(
        "GET",
        "progress-tracker/package?",
        FakeResponse(
            200,
            track_page(
                tracking_id=None,
                carrier=None,
                milestone="ORDERED",
                short_status="ORDER_PLACED",
                timezone="Europe/Paris",
            ),
        ),
    )

    (record,) = await _client(session).async_get_parcels()

    assert normalize_parcel(record)["status"] == "registered"
    assert "held no tracking id" not in caplog.text


async def test_order_lines_of_one_shipment_cost_one_read():
    session = _session(
        _active_tile("SHIPactive1", line_item="lineitem0001"),
        _active_tile("SHIPactive1", line_item="lineitem0002", title="Second item"),
    )
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")

    (record,) = await _client(session).async_get_parcels()

    assert record["items"] == ["Example Widget, Blue", "Second item"]
    assert sum("pop?" in url for url in _gets(session)) == 1


async def test_shipments_sharing_one_tracking_id_are_one_parcel():
    session = _session(
        _active_tile("SHIPactive1", line_item="lineitem0001"),
        _active_tile("SHIPactive2", line_item="lineitem0002", title="Second item"),
    )
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")
    _shipment(session, "SHIPactive2", milestone="IN_PROGRESS")
    session.add(
        "GET",
        "lineItemId=lineitem0002&shipmentId=SHIPactive2",
        FakeResponse(200, pop_page(track_path("SHIPactive2"))),
    )
    client = _client(session)

    (record,) = await client.async_get_parcels()
    (again,) = await client.async_get_parcels()

    assert record["tracking_id"] == ACTIVE_CODE
    assert again["items"] == ["Example Widget, Blue", "Second item"]
    assert again["line_item_ids"] == ["lineitem0001", "lineitem0002"]


async def test_today_is_home_assistant_s_day_not_the_os_s(monkeypatch):
    # 23:30 UTC is already the next day in Amsterdam.
    monkeypatch.setattr(
        client_module.dt_util,
        "now",
        lambda: datetime(2026, 10, 5, 23, 30, tzinfo=timezone.utc).astimezone(
            ZoneInfo("Europe/Amsterdam")
        ),
    )
    seen: list[date] = []

    async def fetch_tiles(today):
        seen.append(today)
        return []

    client = AmazonClient("amazon.nl", "refresh", _session())
    monkeypatch.setattr(client, "_fetch_tiles", fetch_tiles)
    assert await client.async_get_parcels() == []
    assert seen == [date(2026, 10, 6)]


async def test_pause_between_page_loads(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(client_module, "REQUEST_PAUSE_SECONDS", 1.5)
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")

    client = _client(session)
    await client.async_get_parcels()
    assert sleeps == [1.5, 1.5]  # before pop and before track, not before orders

    # The next poll starts without a pause again, and goes straight to the
    # remembered tracking page.
    sleeps.clear()
    await client.async_get_parcels()
    assert sleeps == [1.5]


# ---------------------------------------------------------------------------
# the fan-out cap
# ---------------------------------------------------------------------------


async def test_a_poll_follows_at_most_the_capped_number_of_shipments(monkeypatch):
    monkeypatch.setattr(client_module, "MAX_TRACK_LOADS", 2)
    shipments = [f"SHIP{n:07d}" for n in range(5)]
    session = _session(*(_active_tile(s) for s in shipments))
    for shipment in shipments:
        _shipment(
            session, shipment, milestone="IN_PROGRESS", tracking_id=f"TBA{shipment}"
        )
    client = _client(session)

    first = await client.async_get_parcels()
    assert sum("ship-track" in url for url in _gets(session)) == 2
    assert [r["shipment_id"] for r in first] == shipments[:2]

    # The next cycles rotate to the shipments that have not been read yet,
    # then back to the stalest one; nothing is read twice in a row.
    assert client.listing_complete is False
    second = await client.async_get_parcels()
    assert client.listing_complete is False
    third = await client.async_get_parcels()
    assert client.listing_complete is True
    assert [r["shipment_id"] for r in second] == shipments[:4]
    assert [r["shipment_id"] for r in third] == shipments


def _turning_delivered(shipment: str) -> FakeSession:
    """An in-flight line linking its tracking page, then delivered without one."""
    path = progress_tracker_path(shipment)
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, orders_page(_active_tile(shipment, href=path))),
        FakeResponse(200, orders_page(_delivered_tile(shipment, days_ago=0))),
    )
    _shipment(session, shipment, tracked=False)
    session.add(
        "GET",
        "progress-tracker/package?",
        FakeResponse(
            200,
            track_page(milestone="OUT_FOR_DELIVERY", short_status="OUT_FOR_DELIVERY"),
        ),
        FakeResponse(200, track_page(events=DELIVERED_EVENTS)),
    )
    return session


async def test_a_delivered_line_without_a_tracking_link_keeps_its_tracking_id():
    session = _turning_delivered("SHIPde00001")
    client = _client(session)

    (first,) = await client.async_get_parcels()
    (second,) = await client.async_get_parcels()

    assert normalize_parcel(first)["barcode"] == ACTIVE_CODE
    assert normalize_parcel(second)["barcode"] == ACTIVE_CODE
    assert normalize_parcel(second)["status"] == "delivered"
    assert second["barcode_source"] == "tracking_id"
    assert second["track_path"] == progress_tracker_path("SHIPde00001")


async def test_remembered_tracking_pages_survive_a_restart_and_a_silent_empty_list():
    session = _turning_delivered("SHIPde00001")
    before = _client(session)
    await before.async_get_parcels()
    stored = before.track_paths
    assert stored == [
        [ORDER_ID, "SHIPde00001", "1", progress_tracker_path("SHIPde00001")]
    ]

    after = _client(session)
    after.restore_track_paths([*stored, ["not", "a", "path"], [1, 2, 3, 4], "junk"])
    assert after.track_paths == stored
    session.add("GET", "/your-orders/orders", FakeResponse(200, orders_page()))
    session.add("GET", "/gp/css/order-history", FakeResponse(200, orders_page()))
    assert await after.async_get_parcels() == []
    assert after.track_paths == stored

    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, orders_page(_delivered_tile("SHIPde00001", days_ago=0))),
    )
    (record,) = await after.async_get_parcels()
    assert normalize_parcel(record)["barcode"] == ACTIVE_CODE


async def test_a_remembered_tracking_page_is_forgotten_with_its_shipment():
    session = _turning_delivered("SHIPde00001")
    client = _client(session)
    await client.async_get_parcels()

    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, orders_page(_delivered_tile("SHIPdone001"))),
    )
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    await client.async_get_parcels()

    assert [path[1] for path in client.track_paths] == ["SHIPdone001"]


async def test_finished_shipments_survive_a_restart_without_a_reread():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    before = _client(session)
    [first] = await before.async_get_parcels()
    stored = before.final_shipments
    assert [item[:3] for item in stored] == [[ORDER_ID, "SHIPdone001", "1"]]
    assert stored[0][4] is False

    after = _client(session)
    after.restore_final_shipments([*stored, ["junk"], [1, 2, 3, {}, True], "x"])
    assert after.final_shipments == stored
    session.calls.clear()

    assert await after.async_get_parcels() == [first]
    assert not any("SHIPdone001" in url for _, url, _ in session.calls)


async def test_a_restored_shipment_gets_the_courier_from_its_stored_header():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    before = _client(session)
    await before.async_get_parcels()
    [stored] = before.final_shipments
    # As stored by a version that could not read this header yet (#110).
    stored[3] = {
        **stored[3],
        "carrier_code": None,
        "carrier_header": "Consegna con Poste Italiane",
    }

    after = _client(session)
    after.restore_final_shipments([stored])

    assert after.final_shipments[0][3]["carrier_code"] == "POSTE_ITALIANE"


async def test_shipments_on_their_way_wait_for_the_catch_up_after_a_restart():
    session = _session(_active_tile("SHIPactive1"), _active_tile("SHIPnew0001"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS", tracking_id="TBA1")
    _shipment(session, "SHIPnew0001", milestone="IN_PROGRESS", tracking_id="TBA2")
    before = _client(session)
    await before.async_get_parcels()
    stored = [item for item in before.moving_shipments if item[1] == "SHIPactive1"]
    assert [item[:3] for item in stored] == [[ORDER_ID, "SHIPactive1", "1"]]

    after = _client(session)
    after.restore_moving_shipments(
        [*stored, ["junk"], [1, 2, 3, {}, "x"], [*stored[0][:4], "not a time"], "x"]
    )
    session.calls.clear()
    first = await after.async_get_parcels(starting=True)

    # Restored: shown as read before; new: read now, so its barcode holds.
    assert sorted(r["tracking_id"] for r in first) == ["TBA1", "TBA2"]
    assert not any("SHIPactive1" in url for _, url, _ in session.calls)
    assert after.catch_up_pending is True

    session.calls.clear()
    await after.async_get_parcels()
    assert any("SHIPactive1" in url for _, url, _ in session.calls)
    assert after.catch_up_pending is False


async def test_a_delivered_shipment_is_not_stored_as_on_its_way():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    client = _client(session)
    await client.async_get_parcels()

    assert client.moving_shipments == []


async def test_a_restored_shipment_without_a_tracking_page_is_not_read_again():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", tracked=False)
    before = _client(session)
    await before.async_get_parcels()
    stored = before.final_shipments
    assert stored and stored[0][3]["track_path"] is None

    after = _client(session)
    after.restore_final_shipments(stored)
    session.calls.clear()
    await after.async_get_parcels()

    assert not any("SHIPdone001" in url for _, url, _ in session.calls)


async def test_a_restored_shipment_read_before_the_seller_is_read_once_more():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    before = _client(session)
    await before.async_get_parcels()
    stored = before.final_shipments
    del stored[0][3]["seller"]

    after = _client(session)
    after.restore_final_shipments(stored)
    session.calls.clear()
    await after.async_get_parcels()

    assert any("SHIPdone001" in url for _, url, _ in session.calls)


async def test_the_order_page_names_the_receiver_without_a_tracking_page():
    session = _session(_delivered_tile("SHIPdone001"))
    session.add(
        "GET",
        "shipmentId=SHIPdone001",
        FakeResponse(200, pop_page(None) + MOBILE_SHIP_TO),
    )

    [record] = await _client(session).async_get_parcels()

    assert record["ship_to_name"] == "JANE DOE"
    assert record["ship_to_line1"] == "1 TEST ST"


async def test_a_restored_shipment_with_a_photo_is_read_once_more_for_a_fresh_link():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(
        session, "SHIPdone001", events=DELIVERED_EVENTS, delivery_photo=FAKE_PHOTO_URL
    )
    before = _client(session)
    await before.async_get_parcels()
    stored = before.final_shipments
    assert stored[0][4] is True

    after = _client(session)
    after.restore_final_shipments(stored)
    session.calls.clear()
    await after.async_get_parcels(starting=True)
    assert not any("SHIPdone001" in url for _, url, _ in session.calls)
    assert after.catch_up_pending is True

    [record] = await after.async_get_parcels()
    assert after.delivery_photo_url(_shipment_of(record)) == FAKE_PHOTO_URL

    session.calls.clear()
    await after.async_get_parcels()
    assert not any("SHIPdone001" in url for _, url, _ in session.calls)


async def test_a_restored_photo_the_delivered_list_hides_is_not_read_again():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(
        session, "SHIPdone001", events=DELIVERED_EVENTS, delivery_photo=FAKE_PHOTO_URL
    )
    before = _client(session)
    await before.async_get_parcels()

    after = _client(session)
    after.restore_final_shipments(before.final_shipments)
    after.limit_photo_rereads(set())
    session.calls.clear()
    [record] = await after.async_get_parcels()

    assert not any("SHIPdone001" in url for _, url, _ in session.calls)
    assert after.delivery_photo_url(_shipment_of(record)) is None
    # Still remembered, so a wider delivered list reads it after a restart.
    assert after.final_shipments[0][4] is True


async def test_shipments_that_left_the_orders_page_are_forgotten():
    session = _session(_delivered_tile("SHIPdone001"))
    _shipment(session, "SHIPdone001", events=DELIVERED_EVENTS)
    client = _client(session)
    await client.async_get_parcels()
    assert client._final and client._last

    session.add("GET", "/your-orders/orders", FakeResponse(200, orders_page()))
    session.add("GET", "/gp/css/order-history", FakeResponse(200, orders_page()))

    assert await client.async_get_parcels() == []
    assert not client._last
    # An empty list may be a bad page, and finished shipments are stored.
    assert client._final

    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, orders_page(_delivered_tile("SHIPdone002"))),
    )
    _shipment(session, "SHIPdone002", events=DELIVERED_EVENTS)
    await client.async_get_parcels()
    assert [key[1] for key in client._final] == ["SHIPdone002"]


# ---------------------------------------------------------------------------
# the orders page and its fallback
# ---------------------------------------------------------------------------


def _pagination(last: int, current: int) -> str:
    links = "".join(
        f'<li><a href="/your-orders/orders?timeFilter=year-2026&amp;page={n}&amp;ref_=x">{n + 1}</a></li>'
        for n in range(last + 1)
        if n != current
    )
    return f'<ul class="a-pagination">{links}</ul>'


def _paged_session(*pages: list[str]) -> FakeSession:
    session = _session()
    for number, tiles in enumerate(pages):
        fragment = f"page={number}&" if number else "/your-orders/orders"
        body = orders_page(*tiles) + _pagination(len(pages) - 1, number)
        session.add("GET", fragment, FakeResponse(200, body))
    return session


def _order(n: int, **kwargs) -> str:
    return _active_tile(f"SHIP{n:07d}", order_id=f"000-{n:07d}-0000001", **kwargs)


async def test_older_orders_are_read_from_the_next_orders_page():
    session = _paged_session([_order(1), _order(2)], [_order(3)])
    tiles = await _client(session)._fetch_tiles(date.today())

    assert [t.shipment_id for t in tiles] == [
        "SHIP0000001",
        "SHIP0000002",
        "SHIP0000003",
    ]
    assert any("page=1" in url for url in _gets(session))


async def test_the_walk_stops_at_a_page_of_old_deliveries():
    old = _delivered_tile("SHIPold0001", days_ago=30, order_id="000-0000001-0000001")
    session = _paged_session([old], [_order(2)])
    tiles = await _client(session)._fetch_tiles(date.today())

    assert [t.shipment_id for t in tiles] == ["SHIPold0001"]
    assert not any("page=1" in url for url in _gets(session))


def _old(n: int, days_ago: int | None = None) -> str:
    return _delivered_tile(
        f"SHIPold{n:04d}",
        days_ago=20 + n if days_ago is None else days_ago,
        order_id=f"000-{n:07d}-0000009",
    )


def _old_pages(session: FakeSession, count: int) -> None:
    for n in range(count):
        order, shipment = f"000-{n:07d}-0000009", f"SHIPold{n:04d}"
        session.add(
            "GET",
            f"pop?ref=ppx_test&orderId={order}&lineItemId=lineitem0001"
            f"&shipmentId={shipment}",
            FakeResponse(200, pop_page(track_path(shipment, order))),
        )
        session.add(
            "GET",
            f"orderId={order}&shipmentId={shipment}",
            FakeResponse(200, track_page(tracking_id=f"TBA{n}")),
        )


async def test_old_deliveries_are_not_read_by_default():
    session = _session(_old(0))
    _old_pages(session, 1)

    assert await _client(session).async_get_parcels() == []


async def test_the_delivered_list_reaches_back_as_many_parcels_as_it_shows():
    session = _session(_old(0), _old(1), _old(2))
    _old_pages(session, 3)
    client = _client(session)
    client.set_delivered_reach("parcels", 2)

    records = await client.async_get_parcels()

    assert sorted(r["tracking_id"] for r in records) == ["TBA0", "TBA1"]


async def test_a_days_retention_reaches_back_that_many_days():
    session = _session(_old(0, days_ago=20), _old(1, days_ago=40))
    _old_pages(session, 2)
    client = _client(session)
    client.set_delivered_reach("days", 30)

    records = await client.async_get_parcels()

    assert [r["tracking_id"] for r in records] == ["TBA0"]


async def test_a_read_delivery_stays_once_its_page_is_no_longer_walked():
    session = _paged_session([_old(0), _old(1)], [_old(2)])
    _old_pages(session, 3)
    client = _client(session)
    client.set_delivered_reach("parcels", 3)

    first = await client.async_get_parcels()
    second = await client.async_get_parcels()

    assert len(first) == len(second) == 3
    # The second poll had nothing left to read on the first page.
    assert sum("page=1" in url for url in _gets(session)) == 1


async def test_reaching_back_waits_behind_the_parcels_on_their_way(monkeypatch):
    monkeypatch.setattr(client_module, "MAX_TRACK_LOADS", 1)
    session = _session(_old(0), _active_tile("SHIPactive1"))
    _old_pages(session, 1)
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS", tracking_id="TBA9")
    client = _client(session)
    client.set_delivered_reach("parcels", 5)

    records = await client.async_get_parcels()

    assert [r["tracking_id"] for r in records] == ["TBA9"]


async def test_a_poll_without_backfill_leaves_old_deliveries_for_later():
    session = _session(_old(0), _active_tile("SHIPactive1"))
    _old_pages(session, 1)
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS", tracking_id="TBA9")
    client = _client(session)
    client.set_delivered_reach("parcels", 5)

    first = await client.async_get_parcels(starting=True)
    assert [r["tracking_id"] for r in first] == ["TBA9"]
    assert client.catch_up_pending is True

    second = await client.async_get_parcels()
    assert sorted(r["tracking_id"] for r in second) == ["TBA0", "TBA9"]
    assert client.catch_up_pending is False


async def test_a_page_without_a_pagination_bar_is_the_only_page():
    session = _session(_order(1))
    tiles = await _client(session)._fetch_tiles(date.today())

    assert len(tiles) == 1
    assert not any("page=1" in url for url in _gets(session))


async def test_orders_past_the_first_page_stay_listed():
    session = _paged_session([_order(1)], [_order(2)])
    session.add("GET", "pop?", FakeResponse(200, pop_page(None)))
    records = await _client(session).async_get_parcels()

    assert len(records) == 2


async def test_legacy_history_page_is_the_fallback_for_a_missing_orders_page():
    session = _session(orders_status=404)
    session.add(
        "GET",
        "/gp/css/order-history",
        FakeResponse(200, orders_page(_active_tile("SHIPactive1"))),
    )
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")

    records = await _client(session).async_get_parcels()

    assert len(records) == 1


async def test_legacy_history_page_is_tried_when_the_orders_page_has_no_lines():
    session = _session()
    session.add(
        "GET",
        "/gp/css/order-history",
        FakeResponse(200, orders_page(_active_tile("SHIPactive1"))),
    )
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")

    assert len(await _client(session).async_get_parcels()) == 1


async def test_an_account_without_orders_gives_no_records():
    session = _session()
    session.add("GET", "/gp/css/order-history", FakeResponse(200, orders_page()))
    assert await _client(session).async_get_parcels() == []


async def test_both_order_pages_failing_raises_the_failure():
    session = _session(orders_status=500)
    session.add("GET", "/gp/css/order-history", FakeResponse(500, ""))
    with pytest.raises(AmazonApiError) as excinfo:
        await _client(session).async_get_parcels()
    assert excinfo.value.status_code == 500


async def test_rate_limiting_on_the_orders_page_does_not_fall_back():
    session = _session(orders_status=429)
    with pytest.raises(AmazonApiError) as excinfo:
        await _client(session).async_get_parcels()
    assert excinfo.value.status_code == 429
    assert not any("order-history" in url for url in _gets(session))


# ---------------------------------------------------------------------------
# failure mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_pages_are_an_auth_error(status):
    session = _session(orders_status=status)
    with pytest.raises(AmazonAuthError):
        await _client(session).async_get_parcels()


async def test_a_redirect_to_the_sign_in_page_is_an_auth_error():
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, "<html></html>", url="https://www.amazon.nl/ap/signin?x=1"),
    )
    with pytest.raises(AmazonAuthError):
        await _client(session).async_get_parcels()


async def test_a_password_form_is_an_auth_error():
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, '<input type="password" name="password">'),
    )
    with pytest.raises(AmazonAuthError):
        await _client(session).async_get_parcels()


async def test_a_rejected_refresh_token_is_an_auth_error():
    session = FakeSession()
    session.add("POST", "/ap/exchangetoken/cookies", FakeResponse(400, {}))
    with pytest.raises(AmazonAuthError):
        await _client(session).async_get_parcels()


@pytest.mark.parametrize(
    "headers,expected",
    [({"Retry-After": "90"}, 90.0), ({"Retry-After": "Wed, 1 Jan"}, None), ({}, None)],
)
async def test_rate_limited_page_reports_retry_after(headers, expected):
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(429, "", headers=headers))
    with pytest.raises(AmazonApiError) as excinfo:
        await _client(session).async_get_parcels()
    assert excinfo.value.status_code == 429
    assert excinfo.value.retry_after == expected


async def test_service_unavailable_is_reported_like_rate_limiting():
    session = _session(orders_status=503)
    with pytest.raises(AmazonApiError) as excinfo:
        await _client(session).async_get_parcels()
    assert excinfo.value.status_code == 503


async def test_a_failing_pop_page_keeps_the_poll():
    session = _session(_active_tile("SHIPactive1"))
    session.add("GET", "shipmentId=SHIPactive1", FakeResponse(500, ""))
    client = _client(session)

    assert await client.async_get_parcels() == []
    assert client.listing_complete is True


async def test_a_remembered_tracking_page_of_this_shipment_skips_the_order_line():
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")
    client = _client(session)
    await client.async_get_parcels()
    session.calls.clear()

    await client.async_get_parcels()

    gets = _gets(session)
    assert not any("your-orders/pop" in url for url in gets)
    assert any("ship-track" in url for url in gets)


async def test_the_seller_stays_when_the_order_page_is_skipped():
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")
    session.add(
        "GET",
        "pop?ref=ppx_test&orderId=000-0000001-0000001&lineItemId=lineitem0001"
        "&shipmentId=SHIPactive1",
        FakeResponse(
            200,
            pop_page(track_path("SHIPactive1"))
            + '<div data-oui-component="orderedMerchant"><span>Sold by: Shop</span>'
            "</div>",
        ),
    )
    client = _client(session)

    [first] = await client.async_get_parcels()
    [second] = await client.async_get_parcels()

    assert first["seller"] == second["seller"] == "Shop"


def _audible_pop(session) -> None:
    session.add(
        "GET",
        "pop?ref=ppx_test&orderId=000-0000001-0000001&lineItemId=lineitem0001"
        "&shipmentId=SHIPactive1",
        FakeResponse(
            200,
            pop_page(None)
            + '<div data-oui-component="orderedMerchant"><span>Verkauft von:'
            " Audible</span></div>",
        ),
    )


async def test_an_audible_order_is_never_a_parcel_and_never_read_again():
    """An Audible pre-order has a seller but nothing is ever shipped (#120)."""
    session = _session(_active_tile("SHIPactive1"))
    _audible_pop(session)
    client = _client(session)

    assert await client.async_get_parcels() == []
    session.calls.clear()
    assert await client.async_get_parcels() == []
    assert not any("SHIPactive1" in url for url in _gets(session))


async def test_a_restored_audible_record_is_left_out():
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS")
    before = _client(session)
    await before.async_get_parcels()
    stored = before.moving_shipments
    stored[0][3]["seller"] = "Audible"

    after = _client(session)
    after.restore_moving_shipments(stored)
    session.calls.clear()

    assert await after.async_get_parcels(starting=True) == []
    assert not any("SHIPactive1" in url for url in _gets(session))


async def test_a_page_amazon_no_longer_serves_never_fails_the_poll():
    """An archived order answering 404 must not stop every later poll."""
    session = _session(
        _active_tile("SHIPactive1"),
        _active_tile("SHIPactive2"),
        _active_tile("SHIPactive3"),
    )
    _shipment(session, "SHIPactive3", milestone="IN_PROGRESS", tracking_id="TBA3")
    session.add("GET", "shipmentId=SHIPactive1", FakeResponse(404, ""))
    session.add("GET", "shipmentId=SHIPactive2", FakeResponse(404, ""))
    client = _client(session)

    # Both pages fail for the first time in a row: that looks like an outage.
    with pytest.raises(AmazonApiError):
        await client.async_get_parcels()
    # From then on they are known to fail and wait behind the rest.
    for _ in range(2):
        records = await client.async_get_parcels()
        assert [r["tracking_id"] for r in records] == ["TBA3"]


async def test_a_timed_out_shipment_page_keeps_the_poll():
    session = _session(_active_tile("SHIPactive1"), _active_tile("SHIPactive2"))
    _shipment(session, "SHIPactive2", milestone="IN_PROGRESS", tracking_id="TBA2")
    session.add("GET", "shipmentId=SHIPactive1", TimeoutError())
    client = _client(session)

    records = await client.async_get_parcels()

    assert [r["tracking_id"] for r in records] == ["TBA2"]


async def test_one_refused_shipment_page_keeps_the_rest_of_the_poll(caplog):
    session = _session(_active_tile("SHIPactive1"), _active_tile("SHIPactive2"))
    _shipment(session, "SHIPactive1", milestone="IN_PROGRESS", tracking_id="TBA1")
    _shipment(session, "SHIPactive2", milestone="IN_PROGRESS", tracking_id="TBA2")
    client = _client(session)
    first = await client.async_get_parcels()
    assert [r["tracking_id"] for r in first] == ["TBA1", "TBA2"]

    session.add("GET", "shipmentId=SHIPactive1", FakeResponse(503, ""))
    caplog.set_level("DEBUG", logger=client_module.__name__)
    second = await client.async_get_parcels()

    # The refused shipment keeps its last record; the other one is read again.
    assert [r["tracking_id"] for r in second] == ["TBA1", "TBA2"]
    assert client.listing_complete is True
    assert "HTTP 503 for /-/en/gp/your-account/ship-track" in caplog.text
    assert "shipmentId" not in caplog.text


async def test_a_refused_shipment_waits_behind_the_others(monkeypatch):
    monkeypatch.setattr(client_module, "MAX_TRACK_LOADS", 1)
    session = _session(_active_tile("SHIPactive1"), _active_tile("SHIPactive2"))
    session.add("GET", "shipmentId=SHIPactive1", FakeResponse(503, ""))
    _shipment(session, "SHIPactive2", milestone="IN_PROGRESS", tracking_id="TBA2")
    client = _client(session)

    assert await client.async_get_parcels() == []
    assert client.listing_complete is False
    second = await client.async_get_parcels()

    assert [r["tracking_id"] for r in second] == ["TBA2"]
    assert client.listing_complete is True


async def test_two_refused_shipment_pages_in_a_row_fail_the_poll():
    session = _session(_active_tile("SHIPactive1"), _active_tile("SHIPactive2"))
    session.add("GET", "shipmentId=SHIPactive1", FakeResponse(503, ""))
    session.add("GET", "shipmentId=SHIPactive2", FakeResponse(429, ""))
    with pytest.raises(AmazonApiError) as excinfo:
        await _client(session).async_get_parcels()
    assert excinfo.value.status_code == 429


async def test_a_tracking_page_with_nothing_on_it_warns_once(caplog):
    session = _session(_active_tile("SHIPactive1"))
    _shipment(session, "SHIPactive1", tracking_id=None, carrier=None, state=False)
    client = _client(session)

    await client.async_get_parcels()
    await client.async_get_parcels()

    assert caplog.text.count("held no tracking id") == 1
    assert "issues/new" in caplog.text


async def test_undispatched_order_without_a_shipment_becomes_a_registered_parcel():
    from custom_components.amazon_orders.account.parcels import normalize_parcel

    undispatched = (
        '<a class="item-card__link" '
        'href="/-/en/your-orders/pop?orderId=000-0000002-0000002&amp;lineItemId=lineitem0009" '
        'aria-label="Widget, Order placed 2 October 2026, Not Yet Dispatched"></a>'
    )
    session = _session(undispatched)
    session.add("GET", "lineItemId=lineitem0009", FakeResponse(200, pop_page(None)))

    (record,) = await _client(session).async_get_parcels()
    parcel = normalize_parcel(record)

    assert parcel["status"].value == "registered"
    assert parcel["barcode"] == "000-0000002-0000002-lineitem0009"
    assert record["barcode_source"] == "shipment_key"


async def test_no_recognised_order_lines_warns_once(caplog):
    session = _session()
    client = _client(session)

    assert await client.async_get_parcels() == []
    assert await client.async_get_parcels() == []

    assert caplog.text.count("No order lines were recognised") == 1


async def test_the_warning_says_what_kind_of_page_came_back(caplog):
    """A bot check also has no order lines, and looks nothing like an orders page."""
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(
            200,
            "<html><title> Bot &amp; check 123 </title>"
            '<form action="/errors/validateCaptcha"></form></html>',
            url="https://www.amazon.fr/errors/validateCaptcha",
        ),
    )

    await _client(session).async_get_parcels()

    assert '/errors/validateCaptcha: title "Bot & check #"' in caplog.text
    assert "captcha yes, Business no, encrypted no" in caplog.text
    assert "tracking links 0, order ids 0, yohtmlc 0, scripts 0" in caplog.text
    # The fallback path is reported too.
    assert 'title ""' in caplog.text


async def test_an_encrypted_orders_page_is_read_again_without_its_script():
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, '<div class="csd-encrypted-sensitive">x</div>'),
    )
    session.add(
        "GET",
        "/your-orders/orders?disableCsd=no-js",
        FakeResponse(200, orders_page(_active_tile("SHIP0001"))),
    )
    _shipment(session, "SHIP0001")

    parcels = await _client(session).async_get_parcels()

    assert len(parcels) == 1
    assert any("disableCsd=no-js" in url for url in _gets(session))


async def test_the_warning_says_an_orders_page_stayed_encrypted(caplog):
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, '<div class="csd-encrypted-sensitive">x</div>'),
    )

    await _client(session).async_get_parcels()

    assert "encrypted yes" in caplog.text


async def test_the_warning_counts_cards_without_reading_them(caplog):
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(
            200,
            '<a href="/x" class="item-card__link other" aria-label="Secret Widget">'
            '</a><div class="order-card"></div>',
        ),
    )

    await _client(session).async_get_parcels()

    assert "item-card 1, order-card 1" in caplog.text
    assert "Secret Widget" not in caplog.text


async def test_a_failing_orders_page_does_not_claim_the_layout_changed(caplog):
    session = _session(orders_status=500)
    session.add("GET", "/gp/css/order-history", FakeResponse(500, ""))
    with pytest.raises(AmazonApiError):
        await _client(session).async_get_parcels()
    assert "No order lines" not in caplog.text


# ---------------------------------------------------------------------------
# Amazon Business
# ---------------------------------------------------------------------------


def _business_session(*fragments) -> FakeSession:
    """Script the Business list; a page with cards is followed by the empty one that ends it."""
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(200, business_shell()))
    pages = []
    for response in fragments:
        pages.append(response)
        if response.status == 200 and business_cards_found(response._body):
            pages.append(FakeResponse(200, business_history()))
    session.add("POST", "/ab/your-orders/deliveryHistory", *pages)
    return session


def _business_track(session: FakeSession, shipment: str, **page) -> None:
    session.add(
        "GET",
        f"shipmentId={shipment}&vt=YOUR_ORDERS",
        FakeResponse(200, track_page(**page)),
    )


def _posts(session: FakeSession) -> list[tuple[str, dict]]:
    return [
        (url, kwargs)
        for method, url, kwargs in session.calls
        if method == "POST" and "deliveryHistory" in url
    ]


async def test_a_business_account_reads_its_order_list_then_the_tracking_page():
    session = _business_session(
        FakeResponse(
            200,
            business_history(
                business_card(
                    business_tracker_path("SHIPab00001"), "Livraison prévue lundi"
                ),
                business_card("/dp/B000TEST00/ref=x", "Annulée", cancelled=True),
            ),
        )
    )
    _business_track(
        session,
        "SHIPab00001",
        tracking_id="6A00000000001",
        carrier_header="Informations sur la livraison",
        milestone="SHIPPED",
        short_status="IN_TRANSIT",
    )

    (record,) = await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()

    (url, kwargs), (_, end) = _posts(session)
    # The list ends on the first page with no card.
    assert json.loads(end["data"]["deliveryHistoryRequestString"])["pageNumber"] == 1
    assert url == "https://www.amazon.fr/ab/your-orders/deliveryHistory"
    assert kwargs["headers"]["anti-csrftoken-a2z"] == BUSINESS_TOKEN
    assert kwargs["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert "iPhone" in kwargs["headers"]["User-Agent"]
    assert '"searchKeyword": null' in kwargs["data"]["deliveryHistoryRequestString"]
    # The orders page is not read a second time through the legacy path.
    assert not any("order-history" in url for url in _gets(session))
    parcel = normalize_parcel(record)
    assert parcel["status"] == "in_transit"
    assert parcel["barcode"] == "6A00000000001"
    assert parcel["carrier"] == "La Poste"


async def test_a_delivered_business_card_stays_the_same_parcel():
    session = _business_session(
        FakeResponse(
            200,
            business_history(
                business_card(
                    business_tracker_path("SHIPab00001"), "Livraison prévue lundi"
                )
            ),
        ),
        FakeResponse(
            200,
            business_history(business_card(business_order_path(), "Livré&nbsp;: hier")),
        ),
    )
    _business_track(
        session, "SHIPab00001", milestone="SHIPPED", short_status="IN_TRANSIT"
    )
    client = AmazonClient("amazon.fr", "refresh", session)

    (first,) = await client.async_get_parcels()
    _business_track(
        session, "SHIPab00001", milestone="DELIVERED", short_status="DELIVERED"
    )
    (second,) = await client.async_get_parcels()

    assert normalize_parcel(second)["barcode"] == normalize_parcel(first)["barcode"]
    assert normalize_parcel(second)["status"] == "delivered"
    assert second["track_path"] == business_tracker_path("SHIPab00001")


async def test_a_business_card_already_delivered_costs_no_extra_read():
    session = _business_session(
        FakeResponse(
            200, business_history(business_card(business_order_path(), "Livré jeudi"))
        )
    )

    (record,) = await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()

    assert not any("/gp/aw/ya" in url for url in _gets(session))
    assert normalize_parcel(record)["status"] == "delivered"
    assert record["delivered_on"] is not None


async def test_a_stale_business_token_is_renewed_once():
    session = _business_session(
        FakeResponse(403),
        FakeResponse(
            200,
            business_history(business_card(business_order_path(), "Livré jeudi")),
        ),
    )

    records = await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()

    assert len(records) == 1
    # Refused, renewed, then the page and the empty one after it.
    assert len(_posts(session)) == 3
    assert sum(url.endswith("/your-orders/orders") for url in _gets(session)) == 2


async def test_a_business_token_refused_twice_is_an_auth_error():
    session = _business_session(FakeResponse(403))
    with pytest.raises(AmazonAuthError):
        await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()
    assert len(_posts(session)) == 2


async def test_an_other_business_auth_failure_is_not_retried():
    session = _business_session(FakeResponse(401))
    with pytest.raises(AmazonAuthError):
        await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()
    assert len(_posts(session)) == 1


async def test_a_business_list_error_fails_the_poll():
    session = _business_session(FakeResponse(200, business_history(exception=True)))
    with pytest.raises(AmazonApiError):
        await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()


async def test_a_renewed_shell_that_is_no_longer_business_fails_the_poll():
    session = _business_session(FakeResponse(403))
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, business_shell()),
        FakeResponse(200, orders_page()),
    )
    with pytest.raises(AmazonApiError):
        await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()


async def test_an_empty_business_list_warns_once(caplog):
    session = _business_session(FakeResponse(200, business_history()))
    client = AmazonClient("amazon.fr", "refresh", session)
    assert await client.async_get_parcels() == []
    assert await client.async_get_parcels() == []
    assert caplog.text.count("Amazon Business order list came back empty") == 1


async def test_business_cards_the_list_could_not_read_warn_once(caplog):
    fragment = business_history(
        business_card(business_order_path(), "Livré&nbsp;: hier"), count=2
    )
    session = _business_session(
        FakeResponse(200, fragment), FakeResponse(200, fragment)
    )
    client = AmazonClient("amazon.fr", "refresh", session)
    assert len(await client.async_get_parcels()) == 1
    assert caplog.text.count("more Business order cards than could be read") == 1
    assert "came back empty" not in caplog.text


async def test_a_business_list_of_only_cancelled_cards_does_not_warn(caplog):
    session = _business_session(
        FakeResponse(
            200,
            business_history(
                business_card("/dp/B000TEST00/ref=x", "Annulée", cancelled=True)
            ),
        )
    )
    assert await AmazonClient("amazon.fr", "refresh", session).async_get_parcels() == []
    assert "came back empty" not in caplog.text


async def test_business_lines_survive_a_restart_and_a_silent_empty_list():
    session = _business_session(
        FakeResponse(200, business_history()),
        FakeResponse(
            200,
            business_history(business_card(business_order_path(), "Livré&nbsp;: hier")),
        ),
    )
    _business_track(
        session, "SHIPab00001", milestone="DELIVERED", short_status="DELIVERED"
    )
    before = AmazonClient("amazon.fr", "refresh", session)
    before.restore_business_lines(
        [
            [
                ORDER_ID,
                "Example item 1",
                "SHIPab00001",
                business_tracker_path("SHIPab00001"),
            ]
        ]
    )
    stored = before.business_lines
    after = AmazonClient("amazon.fr", "refresh", session)
    after.restore_business_lines([*stored, ["not", "a", "line"], "junk"])

    assert await after.async_get_parcels() == []
    assert after.business_lines == stored
    (record,) = await after.async_get_parcels()

    assert record["shipment_id"] == "SHIPab00001"
    assert record["tracking_id"] == ACTIVE_CODE


def _page_numbers(session: FakeSession) -> list[int]:
    return [
        json.loads(kwargs["data"]["deliveryHistoryRequestString"])["pageNumber"]
        for _, kwargs in _posts(session)
    ]


async def test_a_long_business_list_is_read_page_by_page():
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(200, business_shell()))
    session.add(
        "POST",
        "/ab/your-orders/deliveryHistory",
        FakeResponse(
            200,
            business_history(
                business_card(
                    business_order_path("000-0000006-0000001"), "Livré jeudi"
                ),
                count=1,
            ),
        ),
        # An older order still on its way, on the second page.
        FakeResponse(
            200,
            business_history(
                business_card(
                    business_tracker_path("SHIPab00002"), "Livraison prévue lundi"
                ),
                count=1,
            ),
        ),
        FakeResponse(200, business_history()),
    )
    _business_track(
        session, "SHIPab00002", milestone="SHIPPED", short_status="IN_TRANSIT"
    )

    records = await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()

    assert _page_numbers(session) == [0, 1, 2]
    assert sorted(normalize_parcel(r)["status"] for r in records) == [
        "delivered",
        "in_transit",
    ]


async def test_the_business_list_stops_at_the_page_cap(monkeypatch, caplog):
    monkeypatch.setattr(client_module, "MAX_BUSINESS_PAGES", 2)
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(200, business_shell()))
    session.add(
        "POST",
        "/ab/your-orders/deliveryHistory",
        FakeResponse(
            200, business_history(business_card(business_order_path(), "Livré jeudi"))
        ),
    )
    client = AmazonClient("amazon.fr", "refresh", session)

    await client.async_get_parcels()
    await client.async_get_parcels()

    assert _page_numbers(session) == [0, 1, 0, 1]
    assert caplog.text.count("longer than 2 pages") == 1


async def test_a_business_page_without_a_counter_ends_on_no_card():
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(200, business_shell()))
    without_counter = business_history(
        business_card(business_order_path(), "Livré jeudi")
    ).replace('data-noOfDeliveryCardsRendered="1"', "")
    session.add(
        "POST",
        "/ab/your-orders/deliveryHistory",
        FakeResponse(200, without_counter),
        FakeResponse(
            200, business_history().replace('data-noOfDeliveryCardsRendered="0"', "")
        ),
    )

    records = await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()

    assert len(records) == 1
    assert _page_numbers(session) == [0, 1]


async def test_an_empty_page_after_the_first_does_not_warn(caplog):
    session = _business_session(
        FakeResponse(
            200, business_history(business_card(business_order_path(), "Livré jeudi"))
        )
    )
    await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()
    assert "came back empty" not in caplog.text


async def test_delivered_business_cards_do_not_use_up_the_page_loads():
    delivered = [
        business_card(
            business_order_path(f"000-0000006-00000{n:02d}"),
            "Livré jeudi",
            title=f"Delivered item {n}",
        )
        for n in range(11)
    ]
    session = _business_session(
        FakeResponse(
            200,
            business_history(
                business_card(
                    business_tracker_path("SHIPab00001"), "Livraison prévue lundi"
                ),
                business_card(
                    business_tracker_path("SHIPab00002"),
                    "Livraison prévue mardi",
                    title="Example item 2",
                ),
                *delivered,
            ),
        )
    )
    _business_track(
        session,
        "SHIPab00001",
        milestone="SHIPPED",
        short_status="IN_TRANSIT",
        tracking_id="TBA000000001",
    )
    _business_track(
        session,
        "SHIPab00002",
        milestone="SHIPPED",
        short_status="IN_TRANSIT",
        tracking_id="TBA000000002",
    )

    records = await AmazonClient("amazon.fr", "refresh", session).async_get_parcels()

    statuses = sorted(normalize_parcel(record)["status"] for record in records)
    assert statuses == ["delivered"] * 11 + ["in_transit"] * 2
    page_loads = [url for url in _gets(session) if "progress-tracker" in url]
    assert len(page_loads) == 2 <= client_module.MAX_TRACK_LOADS


async def test_a_remembered_tracking_page_of_another_shipment_is_not_used():
    # #61: a path stored before the fix may be the order's first shipment's.
    session = _session(_delivered_tile("SHIPsecond1", days_ago=0))
    _shipment(session, "SHIPsecond1", tracked=False)
    client = _client(session)
    client.restore_track_paths(
        [[ORDER_ID, "SHIPsecond1", "1", track_path("SHIPfirst01")]]
    )
    (record,) = await client.async_get_parcels()
    assert record["track_path"] is None
    assert record["barcode_source"] == "shipment_key"
    assert not any("SHIPfirst01" in url for url in _gets(session))


def _unshipped_with_item_link(session: FakeSession) -> str:
    """Script an undispatched line whose link names only the item (#65)."""
    bare = (
        "/-/en/gp/your-account/ship-track?itemId=item0002&ref=ppx_test&orderId="
        + ORDER_ID
    )
    session.add(
        "GET", "lineItemId=lineitem0002&shipmentId=&", FakeResponse(200, pop_page(bare))
    )
    session.add(
        "GET",
        "itemId=item0002",
        FakeResponse(200, track_page(milestone="SHIPPED", tracking_id=ACTIVE_CODE)),
    )
    return bare


async def test_an_unshipped_line_never_takes_a_shipped_sibling_s_item_page():
    # #65: amazon.com; the item's page shows the shipped package's tracking id.
    session = _session(
        _delivered_tile("SHIPfirst01", days_ago=0),
        tile(
            "",
            "Arriving December 2 - December 4",
            None,
            placed=_placed(2),
            line_item="lineitem0002",
            title="Second item",
        ),
    )
    _shipment(session, "SHIPfirst01", tracked=False)
    _unshipped_with_item_link(session)
    records = await _client(session).async_get_parcels()
    unshipped = next(r for r in records if r["shipment_id"].endswith("lineitem0002"))
    assert unshipped["track_path"] is None
    assert unshipped["tracking_id"] is None
    assert not any("itemId=item0002" in url for url in _gets(session))


async def test_an_unshipped_order_still_follows_its_item_page():
    session = _session(
        tile(
            "",
            "Arriving December 2 - December 4",
            None,
            placed=_placed(2),
            line_item="lineitem0002",
            title="Second item",
        ),
    )
    bare = _unshipped_with_item_link(session)
    (record,) = await _client(session).async_get_parcels()
    assert record["track_path"] == bare


async def test_a_remembered_item_page_is_dropped_once_a_sibling_ships():
    session = _session(
        _delivered_tile("SHIPfirst01", days_ago=0),
        tile(
            "",
            "Arriving December 2 - December 4",
            None,
            placed=_placed(2),
            line_item="lineitem0002",
            title="Second item",
        ),
    )
    _shipment(session, "SHIPfirst01", tracked=False)
    session.add(
        "GET", "lineItemId=lineitem0002&shipmentId=&", FakeResponse(200, pop_page())
    )
    client = _client(session)
    bare = "/-/en/gp/your-account/ship-track?itemId=item0002&orderId=" + ORDER_ID
    client.restore_track_paths([[ORDER_ID, f"{ORDER_ID}-lineitem0002", "1", bare]])
    records = await client.async_get_parcels()
    unshipped = next(r for r in records if r["shipment_id"].endswith("lineitem0002"))
    assert unshipped["track_path"] is None


async def test_a_page_without_order_lines_counts_its_structure_not_its_ids(caplog):
    page = (
        "<html><title>Orders</title><script></script>"
        '<a href="/progress-tracker/package?orderId=111-2222222-3333333">x</a>'
        '<div class="yohtmlc-order-id">111-2222222-3333333</div></html>'
    )
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(200, page))

    await _client(session).async_get_parcels()

    assert "tracking links 1, order ids 1, yohtmlc 1, scripts 1" in caplog.text
    assert "111-2222222-3333333" not in caplog.text


def _many_pages(count: int) -> FakeSession:
    return _paged_session(*([_order(n)] for n in range(1, count + 1)))


async def test_a_later_page_refused_for_rate_limiting_fails_the_poll():
    session = _paged_session([_order(1)], [_order(2)])
    session.add("GET", "page=1&", FakeResponse(429, ""))
    with pytest.raises(AmazonApiError) as excinfo:
        await _client(session)._fetch_tiles(date.today())
    assert excinfo.value.status_code == 429


async def test_a_later_page_asking_for_sign_in_raises_reauth():
    session = _paged_session([_order(1)], [_order(2)])
    session.add(
        "GET",
        "page=1&",
        FakeResponse(200, "<html></html>", url="https://www.amazon.nl/ap/signin"),
    )
    with pytest.raises(AmazonAuthError):
        await _client(session)._fetch_tiles(date.today())


async def test_a_later_page_that_fails_keeps_what_was_read():
    session = _paged_session([_order(1)], [_order(2)])
    session.add("GET", "page=1&", FakeResponse(500, ""))
    tiles = await _client(session)._fetch_tiles(date.today())
    assert [t.shipment_id for t in tiles] == ["SHIP0000001"]


async def test_a_page_repeating_the_first_adds_nothing():
    first = [_order(1)]
    session = _paged_session(first, first)
    tiles = await _client(session)._fetch_tiles(date.today())
    assert [t.shipment_id for t in tiles] == ["SHIP0000001"]
    assert len([u for u in _gets(session) if "page=1&" in u]) == 1


async def test_the_walk_is_capped_and_says_so(caplog):
    session = _many_pages(MAX_ORDER_PAGES + 2)
    tiles = await _client(session)._fetch_tiles(date.today())
    assert len(tiles) == MAX_ORDER_PAGES
    assert not any(f"page={MAX_ORDER_PAGES}&" in url for url in _gets(session))
    assert f"longer than {MAX_ORDER_PAGES} pages" in caplog.text


async def test_a_list_of_exactly_the_cap_does_not_warn(caplog):
    tiles = await _client(_many_pages(MAX_ORDER_PAGES))._fetch_tiles(date.today())
    assert len(tiles) == MAX_ORDER_PAGES
    assert "pages;" not in caplog.text


async def test_the_next_pages_of_an_encrypted_list_are_read_without_the_script():
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, '<div class="csd-encrypted-sensitive">x</div>'),
    )
    session.add(
        "GET",
        "disableCsd=no-js",
        FakeResponse(200, orders_page(_order(1)) + _pagination(1, 0)),
    )
    session.add(
        "GET",
        "page=1&",
        FakeResponse(200, orders_page(_order(2)) + _pagination(1, 1)),
    )
    tiles = await _client(session)._fetch_tiles(date.today())
    assert len(tiles) == 2
    assert any("page=1&" in u and "disableCsd=no-js" in u for u in _gets(session))


async def test_only_the_pagination_bar_and_the_orders_list_are_followed():
    page = (
        orders_page(_order(1))
        + '<a href="/your-orders/orders?page=1&amp;ref_=x">menu</a>'
        + '<ul class="a-pagination"><li><a href="/other?page=1">2</a></li></ul>'
    )
    session = _session()
    session.add("GET", "/your-orders/orders", FakeResponse(200, page))
    tiles = await _client(session)._fetch_tiles(date.today())
    assert len(tiles) == 1
    assert not any("page=1" in url for url in _gets(session))


def _chunk(next_start: int | None) -> str:
    state = {"nextContinuationToken": "1", "timeFilter": "months-3"}
    if next_start is not None:
        state["nextStartIndex"] = next_start
    return (
        '<script type="a-state" data-a-state="{&quot;key&quot;:&quot;chunkState&quot;}">'
        + json.dumps(state)
        + "</script>"
    )


async def test_a_list_that_loads_in_chunks_is_read_chunk_by_chunk():
    # #79, amazon.de: no pagination bar, a chunkState script names the next index.
    session = _session()
    session.add(
        "GET",
        "/your-orders/orders",
        FakeResponse(200, orders_page(_order(1)) + _chunk(10)),
    )
    session.add(
        "GET", "startIndex=10", FakeResponse(200, orders_page(_order(2)) + _chunk(20))
    )
    session.add(
        "GET", "startIndex=20", FakeResponse(200, orders_page(_order(3)) + _chunk(None))
    )

    tiles = await _client(session)._fetch_tiles(date.today())

    assert [t.shipment_id for t in tiles] == [
        "SHIP0000001",
        "SHIP0000002",
        "SHIP0000003",
    ]
    assert not any("startIndex=30" in url for url in _gets(session))

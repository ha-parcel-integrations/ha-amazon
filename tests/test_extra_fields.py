"""Tests for the published and withheld fields of ``extra``."""

import copy
import re
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from custom_components.amazon_orders.account import extra_fields
from custom_components.amazon_orders.account.pages import (
    OrderTile,
    build_record,
    parse_track_page,
)
from custom_components.amazon_orders.account.parcels import normalize_parcel
from custom_components.amazon_orders.diagnostics import _redact_parcels
from custom_components.amazon_orders.sensor import AmazonParcelSensor

from .payloads import (
    DELIVERED_CODE,
    ORDER_ID,
    active_record,
    delivered_record,
    in_transit_record,
    untracked_record,
)

_DOC = Path(__file__).parent.parent / "docs" / "api-fields.md"

# Published before a real response showed a value for them.
_TYPE_STILL_OPEN: set[str] = set()

_PHOTO_ENTITY = f"image.amazon_orders_delivery_photo_{DELIVERED_CODE}"

_SAMPLES = (
    active_record,
    in_transit_record,
    delivered_record,
    untracked_record,
)


def _tile(note: str | None = None) -> OrderTile:
    return OrderTile(
        order_id=ORDER_ID,
        line_item_id="LINE1",
        shipment_id="SHIPactive1",
        package_id="1",
        pop_path="/pop",
        title="Example Widget",
        status_text="Arriving today",
        status_note=note,
        placed_on=date(2026, 10, 1),
        delivered_on=None,
    )


def _built(page: str) -> dict:
    track = parse_track_page(page, date(2026, 10, 3), ZoneInfo("Europe/Amsterdam"))
    return build_record("amazon.nl", [_tile()], "/track", track)


def test_an_active_parcel():
    record = {**active_record(), "stops_away": 4, "placed_on": "2026-10-01"}

    assert normalize_parcel(record)["extra"] == {
        "domain": "amazon.nl",
        "order_number": ORDER_ID,
        "barcode_source": "tracking_id",
        "carrier_code": "DRAGONFLY",
        "placed_on": "2026-10-01",
        "stops_away": 5,
    }


def test_a_delivered_parcel():
    assert normalize_parcel(delivered_record())["extra"] == {
        "domain": "amazon.nl",
        "order_number": ORDER_ID,
        "barcode_source": "tracking_id",
        "carrier_code": "DRAGONFLY",
        "delivery_note": "Parcel was left in letterbox",
        "delivery_photo_entity_id": _PHOTO_ENTITY,
    }


def test_what_the_tracking_page_adds():
    record = {
        **active_record(),
        "carrier_guessed": False,
        "page_state": {
            "isMfn": False,
            "promise": {"promiseMessage": "Arriving today 14:00 - 16:30"},
        },
    }

    extra = normalize_parcel(record)["extra"]

    assert extra["promise_message"] == "Arriving today 14:00 - 16:30"
    assert extra["is_mfn"] is False
    assert extra["carrier_guessed"] is False


def test_an_empty_record_has_an_empty_extra():
    assert normalize_parcel({})["extra"] == {}


def test_the_next_stop_is_one_and_raw_keeps_zero():
    parcel = normalize_parcel({**active_record(), "stops_away": 0})

    assert parcel["extra"]["stops_away"] == 1
    assert parcel["raw"]["stops_away"] == 0


@pytest.mark.parametrize("record", [in_transit_record, delivered_record])
def test_stops_away_only_while_out_for_delivery(record):
    parcel = normalize_parcel({**record(), "stops_away": 3})

    assert "stops_away" not in parcel["extra"]


def test_no_stop_count_no_stops_away():
    assert "stops_away" not in normalize_parcel(active_record())["extra"]


def test_an_empty_text_is_left_out():
    record = {**delivered_record(), "order_status_note": ""}

    assert "delivery_note" not in normalize_parcel(record)["extra"]


@pytest.mark.parametrize("sample", _SAMPLES)
def test_raw_is_the_record_unchanged(sample):
    record = sample()
    before = copy.deepcopy(record)

    assert normalize_parcel(record)["raw"] == before


@pytest.mark.parametrize("value", [{"name": "x"}, ["x"]])
def test_extra_leaves_out_anything_but_a_single_value(value):
    record = {
        **dict.fromkeys(extra_fields.EXTRA_FIELDS, value),
        "page_state": {"isMfn": value, "promise": {"promiseMessage": value}},
    }

    assert extra_fields.build_extra(record) == {}


def test_every_field_of_the_record_has_a_place():
    placed = extra_fields.EXTRA_FIELDS.keys() | extra_fields.WITHHELD_FIELDS

    record = build_record("amazon.nl", [_tile()], None, None)

    assert record.keys() == {path.partition(".")[0] for path in placed}


def test_extra_is_kept_out_of_the_recorder():
    assert "extra" in AmazonParcelSensor._unrecorded_attributes


def test_diagnostics_redacts_inside_extra():
    [parcel] = _redact_parcels([normalize_parcel(delivered_record())])

    for name in ("order_number", "delivery_note", "delivery_photo_entity_id"):
        assert parcel["extra"][name] == "**REDACTED**"
    assert parcel["extra"]["carrier_code"] == "DRAGONFLY"


def _rows(text: str) -> list[tuple[str, dict[str, str]]]:
    """Return ``(object name or "", row)`` for every field row of the document."""
    rows = []
    name = ""
    head: list[str] = []
    for line in text.splitlines():
        if line.startswith("#"):
            found = re.fullmatch(r"#+ `([^`]+)`", line)
            name = found.group(1) if found else ""
        elif line.startswith("| Field |"):
            head = [cell.strip() for cell in line.strip("|").split("|")]
        elif line.startswith("| `"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            rows.append((name, dict(zip(head, cells, strict=True))))
    return rows


def test_the_document_matches_the_module():
    rows = _rows(_DOC.read_text("utf-8"))
    paths = [row["Field"].strip("`") for _, row in rows]
    published = {
        row["Field"].strip("`"): row["In `extra` as"].strip("`")
        for _, row in rows
        if row["In `extra` as"] != "no"
    }

    assert len(paths) == len(set(paths))
    assert published == extra_fields.EXTRA_FIELDS
    assert set(paths) == set(extra_fields.EXTRA_FIELDS) | extra_fields.WITHHELD_FIELDS
    assert {
        row["Field"].strip("`")
        for _, row in rows
        if row["In `extra` as"] != "no" and row["Type"] == "not confirmed"
    } == _TYPE_STILL_OPEN
    for name, row in rows:
        assert row["Field"].strip("`").rpartition(".")[0] == name

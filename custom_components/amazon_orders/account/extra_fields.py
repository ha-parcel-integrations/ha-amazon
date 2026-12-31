"""Which fields of the shipment record are published under ``extra``, and which are not.

``extra`` holds what the parcel contract has no field for. It ends up in sensor
attributes and in events, which Home Assistant stores, so a field only reaches
it from ``EXTRA_FIELDS``. Every other field is in ``WITHHELD_FIELDS``. The
integration builds the record itself, so nothing arrives unasked and there is no
warning about unknown fields; a test catches a field without a place.
``docs/api-fields.md`` explains the choice per field.

A path is dotted and looks through lists: ``events.timestamp``
is ``timestamp`` on every entry. Listing an object itself covers everything in it.
"""

from __future__ import annotations

from typing import Any

# Path in the record -> name in ``extra``. A field other carriers have too gets the
# name they share; one only this carrier has keeps its own, in snake_case.
EXTRA_FIELDS = {
    "domain": "domain",
    "order_id": "order_number",
    "barcode_source": "barcode_source",
    "carrier_code": "carrier_code",
    "carrier_guessed": "carrier_guessed",
    "delivery_photo_entity_id": "delivery_photo_entity_id",
    "order_status_note": "delivery_note",
    "placed_on": "placed_on",
    "stops_away": "stops_away",
    "page_state.isMfn": "is_mfn",
    "page_state.promise.promiseMessage": "promise_message",
}

WITHHELD_FIELDS = frozenset(
    {
        "carrier_header",
        "delivered_on",
        "delivered_time",
        "delivery_window",
        "items",
        "line_item_ids",
        "milestone",
        "order_status",
        "package_id",
        "pop_path",
        "promised_on",
        "seller",
        "ship_to_city_state_zip",
        "ship_to_line1",
        "ship_to_line2",
        "ship_to_name",
        "ship_to_postal_code",
        "shipment_id",
        "track_path",
        "tracking_id",
        "events.location",
        "events.message",
        "events.timestamp",
        "page_state.bfcmCheer",
        "page_state.cpsData",
        "page_state.customerId",
        "page_state.deviceType",
        "page_state.distanceFromDeliveryCutoffTime",
        "page_state.exceptionStateIdentifier",
        "page_state.healthyStateIdentifier",
        "page_state.holidayCheer",
        "page_state.isApp",
        "page_state.isLexicalExceptionMessagePresent",
        "page_state.itemId",
        "page_state.itemIds",
        "page_state.keepSecondaryUntouched",
        "page_state.locale",
        "page_state.marketplaceId",
        "page_state.orderId",
        "page_state.packageIndex",
        "page_state.primeDayCheer",
        "page_state.progressTracker.lastReachedMilestone",
        "page_state.progressTracker.lastTransitionPercentComplete",
        "page_state.progressTracker.numberOfReachedMilestones",
        "page_state.promise.pdwHelpIconMessage",
        "page_state.promise.secondaryPromiseIdentifier",
        "page_state.realm",
        "page_state.shipmentId",
        "page_state.shortStatus",
        "page_state.signInRedirectUrl",
        "page_state.themeParameters",
        "page_state.timeUntilPredictedDeliveryWindowEnd",
        "page_state.timezone",
        "page_state.trackingId",
        "page_state.visitTrigger",
    }
)


def build_extra(raw: dict) -> dict[str, Any]:
    """Return the published fields of a record, flat, without the empty ones.

    Anything but a single value is left out.
    """
    extra: dict[str, Any] = {}
    for path, name in EXTRA_FIELDS.items():
        value: Any = raw
        for key in path.split("."):
            value = value.get(key) if isinstance(value, dict) else None
        if isinstance(value, str | int | float):
            extra[name] = value
    return extra

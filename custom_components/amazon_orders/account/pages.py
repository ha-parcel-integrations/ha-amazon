"""Parse the signed-in Amazon order, order-line and shipment-tracking pages.

Pure functions over HTML text. Wherever the page embeds JSON state that is
preferred over the visible text; the visible text is only read for what the
state does not carry (the order line's status, the event timeline).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Final
from urllib.parse import parse_qs, urlparse

from ..const import ORDERS_PATHS, ParcelStatus
from .locales import (
    ARRIVAL_LEADS,
    ARRIVAL_PATTERNS,
    DELIVERED_TIME_PATTERNS,
    DELIVERY_BY,
    MONTHS,
    NEXT_STOP,
    ORDER_PLACED,
    OVERNIGHT_PATTERNS,
    PAST_WEEKDAYS,
    SKIP,
    STATUS_PREFIXES,
    STOPS_AWAY,
    TIME_RANGE,
    TODAY_WORDS,
    TOMORROW_WORDS,
    TRACKING_ID_LABEL,
    UNDATED_DELIVERED_PATTERNS,
    UNNAMED_CARRIER_HEADERS,
    UPCOMING_WEEKDAYS,
    WINDOW_DAY_PATTERNS,
    YESTERDAY_WORDS,
    classify_order_text,
)
from .parcels import UNTRACKABLE_STATES, warn_once

_TILE_RE = re.compile(
    r'<a class="item-card__link" href="([^"]*)" aria-label="([^"]*)"', re.S
)
_PLACED_ANCHOR = ORDER_PLACED
# "2 October 2026", "2. November 2026", "18 de diciembre de 2026", and the
# month-first shape amazon.com writes, "November 8, 2026".
_PLACED_DATE = r"\d{1,2}\.? (?:de )?[^\W\d_]+ (?:de )?\d{4}|[^\W\d_]+\.? \d{1,2}, \d{4}"
_PLACED_RE = re.compile(
    _PLACED_ANCHOR + r" (" + _PLACED_DATE + r")(?:, (?P<tail>.*))?$", re.S
)
_TITLE_END_RE = re.compile(", " + _PLACED_ANCHOR)
_ORDER_ID_RE = re.compile(r"\d{3}-\d{7}-\d{7}")
# "3 October", "3. Oktober", "3 de octubre", "3 Oct. 2026".
_DAY_MONTH_RE = re.compile(
    r"(?P<day>\d{1,2})\.?\s+(?:de\s+)?(?P<month>[^\W\d_]+)\.?"
    r"(?:\s+(?:de\s+)?(?P<year>\d{4}))?"
)
# The month-first shape amazon.com writes: "November 9", "Nov 9, 2026".
_MONTH_DAY_RE = re.compile(
    r"(?P<month>[^\W\d_]+)\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?"
)
# amazon.nl's order details link a delivered shipment's tracking page in the
# progress-tracker form; a sub-path (the delivery survey) never matches.
_TRACK_LINK_RE = re.compile(
    r'href="([^"]*/(?:ship-track|progress-tracker/package)\?[^"]*)"'
)
# A sub-path such as the delivery-feedback survey is not a tracking page.
_TRACK_PAGE_PATH_RE = re.compile(
    r"/(?:progress-tracker/package|gp/your-account/ship-track)(?:/ref=[^/]*)?/?$"
)
_CARRIER_RE = re.compile(DELIVERY_BY + r" ([A-Za-z0-9_]+)")
# The header alone is matched in any case: amazon.de in English writes
# "Delivery by Amazon" (#41). The whole page is not, so loose text such as
# "delivery by Friday" never reads as a carrier.
LA_POSTE = "LA_POSTE"
# amazon.de names the courier plainly instead of by its internal code; so does
# amazon.ca for its Intelcom brand, which the suite already tracks as DRAGONFLY,
# and amazon.fr for La Poste (#74) and Colis Privé, which it writes unaccented.
_CARRIER_ALIASES = {
    "DHL": "DHL_CONNECT",
    "Intelcom": "DRAGONFLY",
    "La Poste": LA_POSTE,
    "Poste Italiane": "POSTE_ITALIANE",
    "Colis Prive": "COLIS_PRIVE_BELU",
}
# A plain name of more than one word would otherwise be cut at its first word.
_HEADER_CARRIER_RE = re.compile(
    DELIVERY_BY
    + r" ("
    + "".join(re.escape(name) + "|" for name in _CARRIER_ALIASES if " " in name)
    + r"[A-Za-z0-9_]+)",
    re.IGNORECASE,
)
_ALIASES_FOLDED = {name.lower(): code for name, code in _CARRIER_ALIASES.items()}
_CARRIER_HEADER_RE = re.compile(
    r'(?:pt-delivery-card-wrapper"><div><h3|tracking-event-carrier-header">\s*<h2)'
    r"[^>]*>\s*([^<]*?)\s*</h[23]>"
)
_TRACKING_ID_RE = re.compile(TRACKING_ID_LABEL + r"\s*:\s*([A-Za-z0-9-]+)", re.I)
_STATE_RE = re.compile(r"<script[^>]*page-state[^>]*>\s*(\{.*?\})\s*</script>", re.S)
_EVENT_PART_RE = re.compile(
    r'<span class="tracking-event-(date|time|message|location)">([^<]*)</span>'
)
_PASSWORD_FIELD_RE = re.compile(r'<input[^>]+type="password"', re.I)
_PAGE_TITLE_RE = re.compile(r"<title[^>]*>([^<]*)</title>", re.I)
# Proof-of-delivery photo on the delivery card. The visible images are
# lazy-loaded, so their real URL is in ``data-src`` and ``src`` only holds a
# placeholder; the ``<noscript>`` twin inside the same popup carries the URL in
# a plain ``src`` and survives a class rename, so it is tried as well.
_POD_REGION_RE = re.compile(
    r"(?:pt-delivery-card-pod-popup|a-popover-pt-delivery-card-pod-popup-content"
    # amazon.com's order details, where the tracking page redirects (#63).
    r'|data-oui-component="photoOnDelivery")'
    r".*?(?:</div>|</span>)",
    re.S,
)
_POD_IMG_RE = re.compile(r"<img\b[^>]*>", re.S)
# The desktop tracking page's map card names the recipient and the address.
_MAP_CARD_RE = re.compile(r'<div[^>]*class="map-attributes"[^>]*>', re.S)
_MAP_ATTR_RE = re.compile(r'\b(data-[\w-]+)="([^"]*)"')
_US_ZIP_RE = re.compile(r"\b(\d{5}(?:-\d{4})?)\s*$")
# The order details page the mobile tracking page leads to (#63) names the
# recipient and address in a map card and again in its "Ship to" section.
_MOBILE_NAME_RE = re.compile(
    r'class="od-map-shipping-address-title"[^>]*>(.*?)</div>', re.S
)
_MOBILE_ADDRESS_RE = re.compile(
    r'class="od-map-delivery-destination"[^>]*>(.*?)</div>', re.S
)
_SHIP_TO_BLOCK_RE = re.compile(
    r'data-oui-component="shippingAddress"[^>]*>\s*<div[^>]*>\s*<h4[^>]*>[^<]*</h4>'
    r"\s*<div[^>]*>(.*?)</div>\s*<div[^>]*>(.*?)</div>",
    re.S,
)
# amazon.de's tracking page (desktop and mobile) has neither map card: one
# paragraph per line, the name first and the town with its postcode last.
_SHIPPING_ADDRESS_RE = re.compile(
    r'<div[^>]*class="[^"]*\bshippingAddress\b[^"]*"[^>]*>(.*?)</div>', re.S
)
# The seller of each item on the order page, whatever the language: the
# label comes before the colon, the seller after it.
_MERCHANT_RE = re.compile(
    r'<div[^>]*data-oui-component="orderedMerchant"([^>]*)>(.*?)</div>', re.S
)
_GROUPING_RE = re.compile(r'data-oui-grouping-id="(?:[\w.]*\.)?([A-Za-z0-9_=-]+)"')
_GROUPING_SHIPMENT_RE = re.compile(r'\bs:"([^"]+)"')
_PARAGRAPH_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S)
_BREAK_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_POD_SRC_RE = re.compile(r'\b(data-src|src)="([^"]+)"')

# "14:00 - 16:30" in the promise message.
# "14:00 - 16:30", "2:00 PM - 4:30 PM", and amazon.de's "17h - 19h".
_WINDOW_TIME = (
    r"\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?|\d{1,2}\s*[AaPp][Mm]|\d{1,2}h(?:\d{2})?"
)
_DAY_WORD_RE = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")
_WINDOW_RE = re.compile(
    rf"({_WINDOW_TIME})(?:\s*[-–]\s*|\s+{TIME_RANGE}\s+)({_WINDOW_TIME})"
)
# Anything that looks like a time of day, broader than what a window is read
# from, so a range in an unknown shape can be reported.
_ANY_TIME_RE = re.compile(
    r"\b\d{1,2}(?:[:.h]\d{2}\b|\s*(?:h|uhr|am|pm)\b)", re.IGNORECASE
)
# A courier the page does not name: the Colissimo id shape, amazon.fr only.
_LA_POSTE_ID_RE = re.compile(r"\d[A-Z]\d{11}")
_LA_POSTE_STOREFRONTS = {"amazon.fr"}
LA_POSTE_GUESS = LA_POSTE

# Amazon Business: the orders page is an empty shell and the list comes from a
# separate call, whose parameters the shell carries.
_BUSINESS_TOKEN_RE = re.compile(
    r'<meta name="anti-csrftoken-a2z" content="([^"]+)"[^>]*id="ab-your-orders-anticsrf-token"'
)
_BUSINESS_STATE_RE = re.compile(
    r"<script[^>]*yourOrdersStateData[^>]*>\s*(\{.*?\})\s*</script>", re.S
)
_BUSINESS_REQUEST_ID_RE = re.compile(
    r'<input[^>]*name="originalRequestId" value="([^"]*)"'
)
_BUSINESS_CARD_RE = re.compile(
    r'<a href="([^"]*)" class="[^"]*\b(nonCancelledDeliveryCard|cancelledDeliveryCard)\b[^"]*">(.*?)</a>',
    re.S,
)
_BUSINESS_STATUS_RE = re.compile(
    r'<p class="primaryMessage">\s*<span[^>]*>([^<]*)</span>'
)
_BUSINESS_NOTE_RE = re.compile(
    r'<p class="secondaryMessage">\s*<span[^>]*>([^<]*)</span>'
)
_BUSINESS_TITLE_RE = re.compile(r'<span class="a-truncate-full">([^<]*)</span>')
# Sent camelCase; a browser's DOM shows them lower-cased.
_BUSINESS_COUNT_RE = re.compile(r'data-noofdeliverycardsrendered="(\d+)"', re.I)
_BUSINESS_EXCEPTION_RE = re.compile(r'data-isexception="true"', re.I)
BUSINESS_HISTORY_PATH = "/ab/your-orders/deliveryHistory"
# Every order of the account from the last three months, newest first: any
# buyer, any payer, any organisation. The page's own fallback is the narrowest
# option (yours, paid by you). Only the ids are read. Never pair "ordered by
# all" with "paid by you": that silently returns nothing.
_BUSINESS_FILTERS = {
    "orderCondition": {"displayText": "Orders", "id": "yoOrdersTabination"},
    "time": {"displayText": "past 3 months", "id": "yoPast3months"},
    "sortBy": {"displayText": "Order Date", "id": "yoOrderDate"},
    "users": {"displayText": "Ordered by all", "id": "yoOrderedByAll"},
    "paymentType": {"displayText": "All payments", "id": "yoAllPayments"},
    "legalEntities": {"displayText": "All organizations", "id": "yoAllOrganizations"},
}

# A third-party map key, and the live map of a parcel on its way, which holds
# the delivery address's coordinates: attributes and events would publish them.
# Compared in lower case: amazon.com writes "hereMapsAPIKey" (#32).
_STATE_DROP = {"heremapsapikey", "maptracking"}
# The live map's callout, seen on amazon.de (German, English) and amazon.fr.
# amazon.fr ends its callout with a full stop.
_STOPS_RE = re.compile(r"(\d+)\s" + STOPS_AWAY + r"[.!]?", re.IGNORECASE)
# "You're the next stop": no stops left before this parcel.
_NEXT_STOP_RE = re.compile(NEXT_STOP + r"[.!]?", re.IGNORECASE)
# The live map asks for the driver's position with this token, which every
# load of the tracking page renews.
_LIVE_TOKEN_RE = re.compile(r"window\.csrfToken\s*=\s*['\"]([^'\"]+)['\"]")
LIVE_LOCATION_PATH = "/progress-tracker/package/actions/map-tracking-deans-proxy"
_LIVE_TOKEN_REJECTED = "INVALID_TOKEN"


@dataclass(frozen=True)
class OrderTile:
    """One order line on the orders page."""

    order_id: str
    line_item_id: str
    shipment_id: str
    package_id: str
    pop_path: str
    title: str
    status_text: str
    status_note: str | None
    placed_on: date | None
    delivered_on: date | None
    # Which of an order's identically titled lines this is.
    position: int = 0
    delivered_time: time | None = None
    # False for a line whose link leads to no tracking (a Business order page).
    follow: bool = True

    @property
    def shipment_key(self) -> str:
        """The shipment id, or a stable stand-in for a line not yet shipped.

        An order that has not been dispatched has no shipment id; its line id
        (else its place on the page) keeps it distinct, and the key is
        replaced by the real shipment id once one exists. The page's order of
        cards is not stable between reads, so a line with no id is told apart
        by its title.
        """
        if self.shipment_id:
            return self.shipment_id
        if self.line_item_id:
            return f"{self.order_id}-{self.line_item_id}"
        digest = hashlib.sha1(self.title.encode()).hexdigest()[:10]
        return f"{self.order_id}-t{digest}-{self.position}"

    @property
    def key(self) -> tuple[str, str, str]:
        """Identity of the shipment this line belongs to."""
        return (self.order_id, self.shipment_key, self.package_id)

    @property
    def delivered(self) -> bool:
        """Whether the line already reads as delivered."""
        return classify_order_text(self.status_text)[0] is ParcelStatus.DELIVERED


@dataclass
class TrackInfo:
    """What a ship-track page carries."""

    tracking_id: str | None
    carrier_code: str | None
    timezone: str | None
    carrier_header: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    delivery_photo_url: str | None = None
    zone: tzinfo | None = None
    stops_away: int | None = None
    live_token: str | None = None
    ship_to: dict[str, str | None] = field(default_factory=dict)


@dataclass(frozen=True)
class DriverPosition:
    """Where Amazon's driver was, as the live map shows it."""

    latitude: float
    longitude: float
    accuracy: float | None
    located_at: datetime | None


@dataclass(frozen=True)
class LiveReading:
    """One answer of the live map: the stop's state and the driver's position."""

    state: str | None
    stops_remaining: int | None
    position: DriverPosition | None


def _drop_private(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k.lower() not in _STATE_DROP}


def looks_signed_out(page: str) -> bool:
    """Whether the page is a sign-in form instead of the requested content."""
    return bool(_PASSWORD_FIELD_RE.search(page))


# Amazon sometimes serves the order cards encrypted, to be decrypted by the
# page's own script; the same URL with this parameter renders them readable.
CSD_ENCRYPTED_MARKER = "csd-encrypted-sensitive"
DISABLE_CSD_QUERY = "disableCsd=no-js"


def is_csd_encrypted(page: str) -> bool:
    """Whether the page's order cards were served encrypted."""
    return CSD_ENCRYPTED_MARKER in page


def describe_page(path: str, page: str) -> str:
    """Say what kind of page came back, for a warning a user pastes in public.

    Only the page's structure: an order's title or status is never in it, and
    digits are hidden in the two texts that could carry an id.
    """
    title = _PAGE_TITLE_RE.search(page)
    title_text = " ".join(html.unescape(title.group(1)).split()) if title else ""
    return (
        f'{_mask(path)}: title "{_mask(title_text)[:60]}", {len(page)} characters,'
        f" item-card {page.count('item-card')}, order-card {page.count('order-card')},"
        f" captcha {'yes' if 'captcha' in page.lower() else 'no'},"
        f" Business {'yes' if 'yourOrdersStateData' in page else 'no'},"
        f" encrypted {'yes' if is_csd_encrypted(page) else 'no'},"
        f" tracking links {page.count('/progress-tracker/package')},"
        f" order ids {len(set(_ORDER_ID_RE.findall(page)))},"
        f" yohtmlc {page.count('yohtmlc')}, scripts {page.lower().count('<script')}"
    )


def _day_month(text: str, reference: date, *, forward: bool = False) -> date | None:
    """Resolve "3 October" (year optional) against a reference date.

    By default the date is taken to be in the past (the year is rolled back if
    it would land in the future); with ``forward`` it is taken to fall on or
    after the reference (the year is rolled on if it would land before it).
    """
    # Day-first wins: a text that reads both ways is far likelier to be the
    # European shape, and only the storefronts that write month-first fall
    # through to the second pattern.
    for pattern in (_DAY_MONTH_RE, _MONTH_DAY_RE):
        for match in pattern.finditer(text):
            found = _resolve_day_month(match, reference, forward=forward)
            if found is not None:
                return found
    return None


def _resolve_day_month(
    match: re.Match[str], reference: date, *, forward: bool
) -> date | None:
    """Turn one day/month match into a date, inferring the year when absent."""
    month = MONTHS.get(match["month"].lower())
    if month is None:
        return None
    year = int(match["year"]) if match["year"] else reference.year
    try:
        found = date(year, month, int(match["day"]))
    except ValueError:
        return None
    if match["year"]:
        return found
    if forward and found < reference:
        return found.replace(year=found.year + 1)
    if not forward and found > reference + timedelta(days=2):
        return found.replace(year=found.year - 1)
    return found


_PAGINATION_RE = re.compile(r"<ul[^>]*\ba-pagination\b[^>]*>(.*?)</ul>", re.S)
_HREF_RE = re.compile(r'href="([^"]+)"')


def orders_page_link(page: str, number: int) -> str | None:
    """Return the pagination bar's own link to page ``number`` of the orders list."""
    bar = _PAGINATION_RE.search(page)
    if bar is None:
        return None
    for raw in _HREF_RE.findall(bar.group(1)):
        link = urlparse(html.unescape(raw))
        if link.path == ORDERS_PATHS[0] and parse_qs(link.query).get("page") == [
            str(number)
        ]:
            return f"{link.path}?{link.query}"
    return None


_CHUNK_STATE_RE = re.compile(
    r'<script[^>]*data-a-state="[^"]*chunkState[^"]*"[^>]*>(.*?)</script>', re.S
)


def orders_chunk_link(page: str) -> str | None:
    """Return the link to the next chunk of a list that loads as it is scrolled.

    amazon.de ends the orders page with a ``chunkState`` script naming the
    index the next ten orders start at (#79); the last chunk names none.
    """
    state = _CHUNK_STATE_RE.search(page)
    if state is None:
        return None
    try:
        start = json.loads(state.group(1)).get("nextStartIndex")
    except (ValueError, AttributeError):
        return None
    if isinstance(start, bool) or not isinstance(start, int) or start <= 0:
        return None
    return f"{ORDERS_PATHS[0]}?startIndex={start}"


def parse_order_tiles(page: str, today: date) -> list[OrderTile]:
    """Return every order line found on an orders page, in page order."""
    matches = list(_TILE_RE.finditer(page))
    tiles: list[OrderTile] = []
    for match in matches:
        href = html.unescape(match.group(1))
        label = html.unescape(match.group(2))
        query = {k.lower(): v for k, v in parse_qs(urlparse(href).query).items()}
        order_id = (query.get("orderid") or [""])[0]
        if not order_id:
            found = _ORDER_ID_RE.search(href)
            order_id = found.group(0) if found else ""
        if not order_id:
            continue
        # The aria-label is the one place every tile layout agrees on:
        # "<title>, Order placed <date>, <status>[, <note>]".
        placed = _PLACED_RE.search(label)
        placed_on = _day_month(placed.group(1), today) if placed else None
        title = _TITLE_END_RE.split(label, maxsplit=1)[0]
        if placed:
            status_text, _, note = (placed.group("tail") or "").partition(", ")
        else:
            title, status_text, note = _split_unanchored_label(label)
        kind, confirmed = classify_order_text(status_text)
        if kind is not None and not confirmed:
            warn_once(
                f"plausible-line={_mask(status_text)}",
                f'The Amazon order-line text "{_mask(status_text)}" was read as'
                f" {kind} from wording we have not seen confirmed yet; please"
                " confirm it is right.",
            )
        if kind == SKIP:
            continue
        delivered_on = None
        if kind is ParcelStatus.DELIVERED:
            delivered_on = (
                _day_month(status_text, placed_on, forward=True)
                if placed_on
                else _day_month(status_text, today)
            ) or _relative_day(status_text, today)
            if delivered_on is None:
                _warn_undated(status_text)
        tiles.append(
            OrderTile(
                order_id=order_id,
                line_item_id=(query.get("lineitemid") or [""])[0],
                shipment_id=(query.get("shipmentid") or [""])[0],
                package_id=(query.get("packageid") or ["1"])[0],
                pop_path=href,
                title=title,
                status_text=status_text.strip(),
                status_note=note or None,
                placed_on=placed_on,
                delivered_on=delivered_on,
                delivered_time=_delivered_time(status_text) if delivered_on else None,
                position=sum(
                    1 for t in tiles if t.order_id == order_id and t.title == title
                ),
            )
        )
    return tiles


@dataclass(frozen=True)
class BusinessRequest:
    """What the Business order-list call needs, read off the orders shell."""

    token: str
    body: dict[str, Any]

    def form(self, page_number: int) -> dict[str, str]:
        """Build the form for one page of the list (0 is the newest)."""
        return {
            "deliveryHistoryRequestString": json.dumps(
                {**self.body, "pageNumber": page_number}
            ),
            "refMarker": f"ab_ppx_yo_mob_pagination_{page_number}",
        }


def parse_business_shell(page: str) -> BusinessRequest | None:
    """Return the Business order-list call for an orders shell, else ``None``."""
    token = _BUSINESS_TOKEN_RE.search(page)
    state_match = _BUSINESS_STATE_RE.search(page)
    if not token or not state_match:
        return None
    try:
        state = json.loads(html.unescape(state_match.group(1)))
    except ValueError:
        return None
    ids = {key: state.get(key) for key in ("marketplaceId", "businessId", "sessionId")}
    if not all(isinstance(value, str) and value for value in ids.values()):
        return None
    # ``searchKeyword`` must be null: an empty string silently returns no order.
    body: dict[str, Any] = {
        **ids,
        "pageNumber": 0,
        "searchKeyword": None,
        "isTesting": False,
        "isDefaultFilterSelected": False,
        "filters": _BUSINESS_FILTERS,
    }
    if request_id := _BUSINESS_REQUEST_ID_RE.search(page):
        body["originalRequestId"] = request_id.group(1)
    return BusinessRequest(token=html.unescape(token.group(1)), body=body)


def business_history_failed(fragment: str) -> bool:
    """Whether the Business order list reports a server-side error."""
    return bool(_BUSINESS_EXCEPTION_RE.search(fragment))


def business_cards_found(fragment: str) -> int:
    """How many cards of the Business order list are in a shape we read."""
    return len(_BUSINESS_CARD_RE.findall(fragment))


def business_card_count(fragment: str) -> int | None:
    """How many cards the Business order list says it rendered."""
    match = _BUSINESS_COUNT_RE.search(fragment)
    return int(match.group(1)) if match else None


def _text(raw: str) -> str:
    return " ".join(html.unescape(raw).split())


def parse_business_cards(fragment: str, today: date) -> list[OrderTile]:
    """Return the order lines of a Business order list, in page order.

    A card carries no order date and no package id; an in-flight card links
    straight to its tracking page, a delivered one to its order page.
    """
    tiles: list[OrderTile] = []
    for position, match in enumerate(_BUSINESS_CARD_RE.finditer(fragment)):
        href = html.unescape(match.group(1))
        body = match.group(3)
        status = _BUSINESS_STATUS_RE.search(body)
        status_text = _text(status.group(1)) if status else ""
        kind, confirmed = classify_order_text(status_text)
        if match.group(2) == "cancelledDeliveryCard" or kind == SKIP:
            continue
        query = {k.lower(): v for k, v in parse_qs(urlparse(href).query).items()}
        order_id = (query.get("orderid") or query.get("oid") or [""])[0]
        if not order_id:
            warn_once(
                "business-card-without-order",
                "An Amazon Business order card named no order, so it is left"
                " out; Amazon may have changed how the list links its orders.",
            )
            continue
        if kind is not None and not confirmed:
            warn_once(
                f"plausible-line={_mask(status_text)}",
                f'The Amazon order-line text "{_mask(status_text)}" was read as'
                f" {kind} from wording we have not seen confirmed yet; please"
                " confirm it is right.",
            )
        title_match = _BUSINESS_TITLE_RE.search(body)
        title = _text(title_match.group(1)) if title_match else ""
        note = _BUSINESS_NOTE_RE.search(body)
        # A delivered card names no item; its title keeps it apart from the
        # order's other lines without depending on its place in the list.
        line_item = (query.get("itemid") or [""])[0] or (
            "t" + hashlib.sha1(title.encode()).hexdigest()[:10]
        )
        delivered_on = None
        if kind is ParcelStatus.DELIVERED:
            delivered_on = _day_month(status_text, today) or _relative_day(
                status_text, today
            )
            if delivered_on is None:
                _warn_undated(status_text)
        tiles.append(
            OrderTile(
                order_id=order_id,
                line_item_id=line_item,
                shipment_id=(query.get("shipmentid") or [""])[0],
                package_id="1",
                pop_path=href,
                title=title,
                status_text=status_text,
                status_note=_text(note.group(1)) if note else None,
                placed_on=None,
                delivered_on=delivered_on,
                delivered_time=_delivered_time(status_text) if delivered_on else None,
                position=position,
                follow=is_track_page_path(href),
            )
        )
    return tiles


def _mask(text: str) -> str:
    """Hide digits so a moving date cannot make a warning repeat."""
    return re.sub(r"\d+", "#", text)


def _delivered_time(status_text: str) -> time | None:
    """Return the time of day a delivered line names, if any."""
    for pattern in DELIVERED_TIME_PATTERNS:
        if match := pattern.search(status_text):
            return _parse_time(match["time"])
    return None


def _warn_undated(status_text: str) -> None:
    """Report a delivered line whose text says more than we could date."""
    # A bare "Delivered" carries no date to read; anything longer should.
    if status_text.strip().lower() in STATUS_PREFIXES:
        return
    if any(p.fullmatch(status_text.strip()) for p in UNDATED_DELIVERED_PATTERNS):
        return
    masked = _mask(status_text)
    warn_once(
        f"undated-delivery={masked}",
        f'The Amazon order-line text "{masked}" says the parcel was delivered'
        " but gave no date we could read, so the day it was first seen"
        " delivered is used; please share the wording.",
    )


def _split_unanchored_label(label: str) -> tuple[str, str, str]:
    """Split "<title>, <status>[, <note>]" when there is no "Order placed".

    The title may itself contain commas, so the status is the first segment
    after it that opens with a known status text.
    """
    segments = label.split(", ")
    for index in range(1, len(segments)):
        if segments[index].lower().startswith(STATUS_PREFIXES):
            return (
                ", ".join(segments[:index]),
                segments[index],
                ", ".join(segments[index + 1 :]),
            )
    return label, "", ""


def is_track_page_path(path: str) -> bool:
    """Whether an order-line link already points at the tracking page itself."""
    return bool(_TRACK_PAGE_PATH_RE.search(urlparse(path).path))


def parse_track_link(
    page: str, shipment_id: str, order_shipped: bool = False
) -> str | None:
    """Return the ship-track path of this shipment from an order-line page.

    The page of an order with several shipments links each one's tracking
    page; taking the first gave every line the first shipment's tracking id
    (#61). A link naming its shipment wins; one naming none is taken only
    when no link names this shipment.
    """
    paths = [html.unescape(m.group(1)) for m in _TRACK_LINK_RE.finditer(page)]
    return next(
        (p for p in paths if shipment_id and link_shipment(p) == shipment_id),
        None,
    ) or next(
        (p for p in paths if belongs_to_shipment(p, shipment_id, order_shipped)),
        None,
    )


def link_shipment(path: str) -> str:
    """Return the shipment id a tracking link names, or an empty string."""
    query = {k.lower(): v for k, v in parse_qs(urlparse(path).query).items()}
    return (query.get("shipmentid") or [""])[0]


def belongs_to_shipment(
    path: str, shipment_id: str, order_shipped: bool = False
) -> bool:
    """Whether a tracking link can be this shipment's.

    A link naming another shipment never is. A line not yet dispatched has no
    shipment of its own, so a link naming any shipment is someone else's, and
    once another line of its order has shipped, so is a link naming only the
    item: Amazon's page for it shows that shipment's package (#65).
    """
    linked = link_shipment(path)
    if not shipment_id:
        return not linked and not order_shipped
    return not linked or linked == shipment_id


def read_page_state(page: str) -> dict[str, Any]:
    """Return a page's embedded state, private keys included, or ``{}``."""
    match = _STATE_RE.search(page)
    if not match:
        return {}
    try:
        state = json.loads(match.group(1))
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _stops_away(state: dict[str, Any]) -> int | None:
    """Return how many stops the driver has left before this parcel, if shown.

    The callout that names this parcel as the next stop counts as 0.
    """
    tracking = state.get("mapTracking")
    callout = tracking.get("calloutMessage") if isinstance(tracking, dict) else None
    if not isinstance(callout, str) or not callout.strip():
        return None
    text = " ".join(callout.split()).replace("’", "'")
    if match := _STOPS_RE.fullmatch(text):
        return int(match.group(1))
    if _NEXT_STOP_RE.fullmatch(text):
        return 0
    warn_once(
        f"stops-callout={_mask(callout)}",
        f'Amazon showed the stop count as "{_mask(callout)}", in wording we cannot'
        " read yet, so it is left out; please share it.",
    )
    return None


def page_timezone(page: str) -> str | None:
    """Return the IANA zone name a ship-track page declares, if any."""
    return state_timezone(read_page_state(page))


def state_timezone(state: dict[str, Any]) -> str | None:
    """Return the IANA zone name a page's state declares, if any."""
    name = state.get("timezone")
    return name if isinstance(name, str) else None


_WORD_RE = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def _relative_day(text: str, today: date) -> date | None:
    """Resolve "today", "yesterday" or a weekday name in an order-line text."""
    for word in _WORD_RE.findall(text.lower().replace("’", "'")):
        if word in TODAY_WORDS:
            return today
        if word in YESTERDAY_WORDS:
            return today - timedelta(days=1)
        if word in PAST_WEEKDAYS:
            number = PAST_WEEKDAYS[word]
            return today - timedelta(days=(today.weekday() - number) % 7 or 7)
    return None


def _day_range(
    today: date, m1: str, d1: str, m2: str | None, d2: str | None
) -> tuple[date, date] | None:
    """Return the dates a month/day pair (or range) names, rolling into next year."""
    month = MONTHS.get(m1.lower())
    end_month = MONTHS.get((m2 or m1).lower())
    if month is None or end_month is None:
        return None
    try:
        first = date(today.year, month, int(d1))
        if first < today - timedelta(days=1):
            first = first.replace(year=today.year + 1)
        last = date(first.year, end_month, int(d2 or d1))
        if last < first:
            last = last.replace(year=last.year + 1)
    except ValueError:
        return None
    return first, last


def arrival_days(text: str | None, today: date) -> tuple[date, date] | None:
    """Return the first and last day an order line says the shipment arrives.

    The first language pattern that matches the whole line decides, so a
    timed line never qualifies.
    """
    text = (text or "").strip()
    for pattern in ARRIVAL_PATTERNS:
        if (match := pattern.fullmatch(text)) is None:
            continue
        groups = match.groupdict()
        if groups.get("rel"):
            day = today + timedelta(days=groups["rel"].lower() in TOMORROW_WORDS)
            return day, day
        if groups.get("weekday"):
            number = UPCOMING_WEEKDAYS.get(groups["weekday"].lower())
            if number is None:
                return None
            day = today + timedelta(days=(number - today.weekday()) % 7)
            return day, day
        return _day_range(
            today, match["m1"], match["d1"], groups.get("m2"), groups.get("d2")
        )
    return None


def _named_day(text: str, today: date) -> date | None:
    """Return the day a timed text names: today, tomorrow, or a weekday.

    A language's own pattern first; failing that, the first day word of any
    language in the text (today, a weekday, tomorrow), so a language need not
    list every phrasing of a day it already has the words for.
    """
    match = next((m for p in WINDOW_DAY_PATTERNS if (m := p.match(text))), None)
    if match is not None:
        groups = match.groupdict()
        if groups.get("weekday"):
            number = UPCOMING_WEEKDAYS.get(groups["weekday"].lower())
            if number is None:
                return None
            return today + timedelta(days=(number - today.weekday()) % 7)
        return today + timedelta(days=match["rel"].lower() in TOMORROW_WORDS)
    words = _DAY_WORD_RE.findall(text.lower().replace("\u2019", "'"))
    for position, word in enumerate(words):
        if word in TODAY_WORDS:
            return today
        if (number := UPCOMING_WEEKDAYS.get(word)) is not None:
            return today + timedelta(days=(number - today.weekday()) % 7)
        # Spanish "la mañana" is the morning, not tomorrow.
        if word in TOMORROW_WORDS and words[position - 1 : position] != ["la"]:
            return today + timedelta(days=1)
    return None


def _overnight(text: str, read_at: datetime, zone: tzinfo) -> tuple[str, str] | None:
    """Return an overnight window: the next one whose end is still ahead."""
    if not any(p.match(text) for p in OVERNIGHT_PATTERNS):
        return None
    match = _WINDOW_RE.search(text)
    start = _parse_time(match.group(1)) if match else None
    end = _parse_time(match.group(2)) if match else None
    if start is None or end is None or start == end:
        return None
    now = read_at.astimezone(zone)
    window_to = datetime.combine(now.date(), end, tzinfo=zone)
    if window_to <= now:
        window_to += timedelta(days=1)
    window_from = datetime.combine(window_to.date(), start, tzinfo=zone)
    if window_from >= window_to:
        window_from -= timedelta(days=1)
    return window_from.isoformat(), window_to.isoformat()


def _times_on(text: str, day: date, zone: tzinfo) -> tuple[str, str] | None:
    """Return the window a text's time range spans on ``day``, if readable."""
    match = _WINDOW_RE.search(text)
    if match is None:
        return None
    start = _parse_time(match.group(1))
    end = _parse_time(match.group(2))
    if start is None or end is None or start >= end:
        return None
    return (
        datetime.combine(day, start, tzinfo=zone).isoformat(),
        datetime.combine(day, end, tzinfo=zone).isoformat(),
    )


def _promise_message(state: dict[str, Any]) -> str:
    promise = state.get("promise")
    message = promise.get("promiseMessage") if isinstance(promise, dict) else None
    return message if isinstance(message, str) else ""


def _promised_on(
    state: dict[str, Any], placed_on: date | None, today: date
) -> date | None:
    """Return the day an untrackable shipment's promise names (#47), else ``None``.

    The promise carries no year, so it is read forward from the order date:
    it can only fall after the order was placed.
    """
    if state.get("exceptionStateIdentifier") not in UNTRACKABLE_STATES:
        return None
    message = _promise_message(state)
    day = (
        _day_month(message, placed_on, forward=True)
        if placed_on
        else _day_month(message, today)
    )
    if day is None:
        warn_once(
            f"untrackable-promise={_mask(message)}",
            f'Amazon cannot track this shipment and promised it as "{_mask(message)}",'
            " which names no day we can read, so it stays in transit; please"
            " share it.",
        )
    return day


def _arrival_window(
    text: str | None, track: TrackInfo | None, read_at: datetime | None
) -> tuple[str, str] | None:
    """Return the window an order line names, in the page's time zone.

    A day alone gives the whole day. A timed line gives its times only when
    the tracking page has no promise of its own: that one was read already,
    and a window it dropped must not come back through the order line.
    """
    zone = (track.zone if track else None) or (read_at.tzinfo if read_at else None)
    if read_at is None or zone is None:
        return None
    text = (text or "").strip()
    today = read_at.astimezone(zone).date()
    days = arrival_days(text, today)
    if days is None and any(p.match(text) for p in OVERNIGHT_PATTERNS):
        if track and _promise_message(track.state):
            return None
        if (overnight := _overnight(text, read_at, zone)) is None:
            _warn_unread_arrival(text)
        return overnight
    if days is None:
        day = _named_day(text, today)
        if day is None:
            _warn_unread_arrival(text)
            return None
        if not (track and _promise_message(track.state)) and (
            window := _times_on(text, day, zone)
        ):
            return window
        days = (day, day)
    return (
        datetime.combine(days[0], time.min, tzinfo=zone).isoformat(),
        datetime.combine(
            days[1], time.max.replace(microsecond=0), tzinfo=zone
        ).isoformat(),
    )


def _warn_unread_arrival(text: str) -> None:
    """Report an arrival line we could not give a day."""
    if not text.lower().startswith(ARRIVAL_LEADS):
        return
    warn_once(
        f"arrival={_mask(text)}",
        f'Amazon said the parcel is "{_mask(text)}", in wording we cannot read'
        " yet, so it has no delivery day; please share it.",
    )


def _parse_time(text: str) -> time | None:
    for shape in ("%I:%M %p", "%I:%M%p", "%I %p", "%I%p", "%H:%M", "%HH%M", "%HH"):
        try:
            return datetime.strptime(text.strip().upper(), shape).time()
        except ValueError:
            continue
    return None


def _event_day(text: str, today: date) -> date | None:
    """Resolve a timeline date header, including "Today" and "Yesterday"."""
    word = text.strip().rstrip(",").lower()
    if word in TODAY_WORDS:
        return today
    if word in YESTERDAY_WORDS:
        return today - timedelta(days=1)
    day = _day_month(text, today)
    if day is None and text:
        masked = _mask(text)
        warn_once(
            f"event-date={masked}",
            f'The Amazon tracking timeline has a date "{masked}" we could not'
            " read, so its events are left out; please share it.",
        )
    return day


def _parse_events(page: str, zone: tzinfo | None, today: date) -> list[dict[str, Any]]:
    """Read the timeline: date headers, then time / message / location."""
    events: list[dict[str, Any]] = []
    current_day: date | None = None
    pending: dict[str, Any] | None = None
    for kind, raw_text in _EVENT_PART_RE.findall(page):
        text = html.unescape(raw_text).strip()
        if kind == "date":
            current_day = _event_day(text, today)
        elif kind == "time":
            pending = {"day": current_day, "time": _parse_time(text)}
        elif pending is not None and kind == "message":
            pending["message"] = text
        elif pending is not None and kind == "location":
            pending["location"] = text or None
            events.append(pending)
            pending = None
    parsed: list[dict[str, Any]] = []
    for event in events:
        if event["day"] is None or not event.get("message"):
            continue
        moment = datetime.combine(
            event["day"], event["time"] or time(0, 0), tzinfo=zone
        )
        parsed.append(
            {
                "timestamp": moment.isoformat(),
                "message": event["message"],
                "location": event["location"],
            }
        )
    return parsed


def parse_delivery_photo(page: str) -> str | None:
    """Return the proof-of-delivery photo URL from a tracking page, if any.

    Only Amazon's own fleet has shown this card; a third-party carrier's page
    has no such element and yields ``None``.
    """
    for region in _POD_REGION_RE.findall(page):
        for tag in _POD_IMG_RE.findall(region):
            found = dict(_POD_SRC_RE.findall(tag))
            for key in ("data-src", "src"):
                url = html.unescape((found.get(key) or "").strip())
                # A lazy placeholder is an inline data: URI, never the photo.
                if url and not url.startswith("data:"):
                    return url
    return None


def _clean_line(fragment: str) -> str | None:
    return html.unescape(_TAG_RE.sub("", fragment)).strip() or None


def _address_parts(fragment: str) -> dict[str, str | None]:
    """Split an address on its line breaks: first line, city/state/ZIP last."""
    lines = [line for part in _BREAK_RE.split(fragment) if (line := _clean_line(part))]
    city_state_zip = lines[-1] if len(lines) > 1 else None
    street = lines[:-1] if city_state_zip else lines
    zip_match = _US_ZIP_RE.search(city_state_zip) if city_state_zip else None
    return {
        "line1": street[0] if street else None,
        "line2": ", ".join(street[1:]) or None,
        "city_state_zip": city_state_zip,
        "postal_code": zip_match.group(1) if zip_match else None,
    }


def _mobile_ship_to(page: str) -> dict[str, str | None]:
    """Read the recipient and address without a desktop map card.

    The mobile order details page's map card or "Ship to" section, else the
    shipping address section of amazon.de's tracking page.
    """
    name = _MOBILE_NAME_RE.search(page)
    address = _MOBILE_ADDRESS_RE.search(page)
    if name and address:
        return {
            "name": _clean_line(name.group(1)),
            **_address_parts(address.group(1)),
        }
    block = _SHIP_TO_BLOCK_RE.search(page)
    if block:
        return {"name": _clean_line(block.group(1)), **_address_parts(block.group(2))}
    section = _SHIPPING_ADDRESS_RE.search(page)
    if section:
        lines = [
            line
            for part in _PARAGRAPH_RE.findall(section.group(1))
            if (line := _clean_line(part))
        ]
        if lines:
            return {"name": lines[0], **_address_parts("<br>".join(lines[1:]))}
    return {}


def _grouping_shipment(attributes: str) -> str | None:
    """Return the shipment id an order-page item's grouping id encodes."""
    match = _GROUPING_RE.search(attributes)
    if not match:
        return None
    encoded = match.group(1)
    try:
        decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (binascii.Error, ValueError):
        return None
    found = _GROUPING_SHIPMENT_RE.search(decoded.decode("utf-8", "replace"))
    return found.group(1) if found else None


def parse_seller(page: str, shipment_id: str) -> str | None:
    """Return who sold the shipment's items, from the order page.

    An order shipped in parts may have a seller per shipment; the items of
    this shipment decide, else the page's only seller.
    """
    sellers: list[tuple[str | None, str]] = []
    for attributes, body in _MERCHANT_RE.findall(page):
        text = " ".join(html.unescape(_TAG_RE.sub("", body)).split())
        if ":" not in text:
            continue
        name = text.split(":", 1)[1].strip()
        if name:
            sellers.append((_grouping_shipment(attributes), name))
    own = [name for shipment, name in sellers if shipment and shipment == shipment_id]
    names = list(dict.fromkeys(own or [name for _, name in sellers]))
    if not names or (not own and len(names) > 1):
        return None
    return ", ".join(names)


# Sellers that only sell downloads: their orders never become a parcel (#120).
_DIGITAL_SELLERS: Final = frozenset({"audible"})


def is_digital_seller(seller: str | None) -> bool:
    """Whether the shipment's seller sells nothing that is ever shipped."""
    return seller is not None and seller.casefold() in _DIGITAL_SELLERS


def parse_ship_to(page: str) -> dict[str, str | None]:
    """Return the recipient and address of the tracking page's map card.

    Empty when the page names no recipient at all. The
    address is left out when Amazon marks it hidden; a locker shows its own
    address here, not the buyer's home.
    """
    card = _MAP_CARD_RE.search(page)
    if card is None:
        return _mobile_ship_to(page)
    attrs = {
        key: html.unescape(value).strip()
        for key, value in _MAP_ATTR_RE.findall(card.group(0))
    }
    hidden = attrs.get("data-hide-address", "").lower() == "true"

    def value(key: str) -> str | None:
        return attrs.get(key) or None

    city_state_zip = None if hidden else value("data-city-state-zip")
    zip_match = _US_ZIP_RE.search(city_state_zip) if city_state_zip else None
    return {
        "name": value("data-name"),
        "line1": None if hidden else value("data-line1"),
        "line2": None if hidden else value("data-line2"),
        "city_state_zip": city_state_zip,
        "postal_code": zip_match.group(1) if zip_match else None,
    }


def _carrier_code(match: re.Match[str] | None) -> str | None:
    if not match:
        return None
    return _ALIASES_FOLDED.get(match.group(1).lower(), match.group(1))


def header_carrier_code(header: str) -> str | None:
    """Return the courier a delivery-card header names, or ``None``."""
    return _carrier_code(_HEADER_CARRIER_RE.search(header))


def parse_track_page(
    page: str,
    today: date,
    zone: tzinfo | None,
    full_state: dict[str, Any] | None = None,
) -> TrackInfo:
    """Parse a ship-track page into carrier, tracking id, state and timeline.

    ``zone`` is the page's zone, resolved by the client off the event loop;
    ``full_state`` is the page's state when the client already read it.
    """
    if full_state is None:
        full_state = read_page_state(page)
    state = _drop_private(full_state)
    header = _CARRIER_HEADER_RE.search(page)
    carrier_header = header.group(1) if header and header.group(1) else None
    carrier_code = (
        header_carrier_code(carrier_header)
        if carrier_header
        else _carrier_code(_CARRIER_RE.search(page))
    )
    tracking_match = _TRACKING_ID_RE.search(page)
    tracking_id = state.get("trackingId") or (
        tracking_match.group(1) if tracking_match else None
    )
    page_zone = state_timezone(state)
    return TrackInfo(
        tracking_id=str(tracking_id) if tracking_id else None,
        carrier_code=carrier_code,
        timezone=page_zone,
        carrier_header=carrier_header,
        zone=zone,
        events=_parse_events(page, zone, today),
        state=state,
        delivery_photo_url=parse_delivery_photo(page),
        stops_away=_stops_away(full_state),
        live_token=parse_live_token(page),
        ship_to=parse_ship_to(page),
    )


def parse_live_token(page: str) -> str | None:
    """Return the token the live map's position request carries, if any."""
    match = _LIVE_TOKEN_RE.search(page)
    return match.group(1) if match else None


def live_token_rejected(payload: Any) -> bool:
    """Whether the live map refused the token (it answers 200 either way)."""
    return isinstance(payload, dict) and payload.get("responseCode") == (
        _LIVE_TOKEN_REJECTED
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _epoch(value: float | None) -> datetime | None:
    # No capture settles seconds against milliseconds, so both are read.
    if value is None:
        return None
    if value > 1e11:
        value /= 1000
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def parse_live_location(payload: Any) -> LiveReading | None:
    """Read the live map's answer; ``None`` when Amazon reports a failure.

    The delivery address's coordinates sit beside the driver's and are never
    read.
    """
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    details = payload.get("packageLocationDetails")
    if not isinstance(details, dict):
        return None
    transporter = details.get("transporterDetails")
    geo = transporter.get("geoLocation") if isinstance(transporter, dict) else None
    position = None
    if isinstance(geo, dict):
        latitude = _number(geo.get("latitude"))
        longitude = _number(geo.get("longitude"))
        located = _number(geo.get("locationTime"))
        if latitude is not None and longitude is not None:
            position = DriverPosition(
                latitude=latitude,
                longitude=longitude,
                accuracy=_number(geo.get("accuracy")),
                located_at=_epoch(located),
            )
    # A string on the wire ("5"), and null once the driver is at the door.
    stops = details.get("stopsRemaining")
    stops_remaining = (
        int(stops)
        if isinstance(stops, int | str) and str(stops).strip().isdigit()
        else None
    )
    state = details.get("trackingObjectState")
    return LiveReading(
        state=state if isinstance(state, str) else None,
        stops_remaining=stops_remaining,
        position=position,
    )


def delivery_window(
    state: dict[str, Any], read_at: datetime, zone: tzinfo | None
) -> tuple[str, str] | None:
    """Return the predicted delivery window from a tracking page's state.

    The message gives the times in the account's language, with the day when
    it names one (today, tomorrow, a weekday); without one the window is today's.
    """
    message = _promise_message(state)
    if zone is None:
        return None
    if _WINDOW_RE.search(message):
        if overnight := _overnight(message, read_at, zone):
            return overnight
        today = read_at.astimezone(zone).date()
        day = _named_day(message, today) or today
        if window := _times_on(message, day, zone):
            return window
    elif len(_ANY_TIME_RE.findall(message)) < 2:
        return None
    warn_once(
        f"delivery-window={_mask(message)}",
        f'Amazon announced the delivery window "{message}" in a'
        " shape we could not read, so it is left out; please share it.",
    )
    return None


def _guess_carrier(domain: str, track: TrackInfo) -> str | None:
    """Name the courier from the tracking id when the page does not."""
    if domain not in _LA_POSTE_STOREFRONTS or not track.tracking_id:
        return None
    header = (track.carrier_header or "").lower()
    if header and header not in UNNAMED_CARRIER_HEADERS:
        return None
    if not _LA_POSTE_ID_RE.fullmatch(track.tracking_id):
        return None
    warn_once(
        "carrier-guess=la-poste",
        "An amazon.fr tracking page named no courier, so La Poste (Colissimo)"
        " was guessed from the shape of the tracking id; please confirm the"
        " courier your parcel came with.",
    )
    return LA_POSTE_GUESS


def _warn_unread_line(lead: OrderTile, track: TrackInfo | None) -> None:
    """Report an order line that gave neither an order date nor a status.

    The tracking page still gives the parcel a status, so nothing else would
    show it. The line itself holds the product title and is never logged.
    """
    if track is None or lead.placed_on or lead.status_text:
        return
    promise = _promise_message(track.state)
    warn_once(
        f"unread-line={_mask(promise)}",
        "An Amazon order line gave no order date and no status we could read,"
        " so its whole text is shown as the item name; please share the line"
        " without the product name."
        + (f' The tracking page says "{promise}".' if promise else ""),
    )


def build_record(
    domain: str,
    tiles: list[OrderTile],
    track_path: str | None,
    track: TrackInfo | None,
    *,
    read_at: datetime | None = None,
    ship_to: dict[str, str | None] | None = None,
    seller: str | None = None,
) -> dict[str, Any]:
    """Assemble the raw shipment record the parcel mapping works on.

    ``tiles`` are the order lines of one shipment; the first one speaks for
    the shipment's status text.
    """
    lead = tiles[0]
    _warn_unread_line(lead, track)
    tracking_id = track.tracking_id if track else None
    # The order line's page shows the address too, for a shipment whose
    # tracking page is missing or shows none.
    if track and track.ship_to.get("name"):
        ship_to = track.ship_to
    ship_to = ship_to or {}
    progress = (track.state.get("progressTracker") if track else None) or {}
    carrier_code = track.carrier_code if track else None
    guessed = None
    if track and carrier_code is None:
        guessed = _guess_carrier(domain, track)
    window = (
        delivery_window(track.state, read_at, track.zone) if track and read_at else None
    ) or _arrival_window(lead.status_text, track, read_at)
    promised_on = None
    if track:
        moment = read_at or datetime.now().astimezone()
        today = (moment.astimezone(track.zone) if track.zone else moment).date()
        promised_on = _promised_on(track.state, lead.placed_on, today)
    return {
        "domain": domain,
        "order_id": lead.order_id,
        "shipment_id": lead.shipment_key,
        "package_id": lead.package_id,
        "line_item_ids": [tile.line_item_id for tile in tiles if tile.line_item_id],
        "barcode_source": "tracking_id" if tracking_id else "shipment_key",
        "tracking_id": tracking_id,
        "carrier_code": carrier_code or guessed,
        "carrier_guessed": guessed is not None,
        "delivery_photo_entity_id": None,
        "carrier_header": track.carrier_header if track else None,
        "order_status": lead.status_text or None,
        "order_status_note": lead.status_note,
        "placed_on": lead.placed_on.isoformat() if lead.placed_on else None,
        "delivered_on": lead.delivered_on.isoformat() if lead.delivered_on else None,
        "delivered_time": lead.delivered_time.isoformat("minutes")
        if lead.delivered_time
        else None,
        "milestone": progress.get("lastReachedMilestone") if progress else None,
        "delivery_window": list(window) if window else None,
        "promised_on": promised_on.isoformat() if promised_on else None,
        "stops_away": track.stops_away if track else None,
        "events": track.events if track else [],
        "items": [tile.title for tile in tiles],
        "pop_path": lead.pop_path,
        "track_path": track_path,
        "page_state": track.state if track else {},
        "seller": seller,
        "ship_to_name": ship_to.get("name"),
        "ship_to_line1": ship_to.get("line1"),
        "ship_to_line2": ship_to.get("line2"),
        "ship_to_city_state_zip": ship_to.get("city_state_zip"),
        "ship_to_postal_code": ship_to.get("postal_code"),
    }

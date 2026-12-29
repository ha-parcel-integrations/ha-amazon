"""Amazon account client: sign in from the stored token, read order pages.

Each poll exchanges the refresh token for fresh website cookies, reads the orders page and follows the order lines that are
still moving. The contract the coordinator relies on:

* :class:`AmazonAuthError` only when Amazon no longer accepts the stored
  sign-in (a rejected token, a redirect to a sign-in page, a password form) —
  an outage must never push users into a sign-in they cannot complete,
* ``async_get_parcels`` returns one raw record per shipment,
* ``aiohttp.ClientError`` propagates untouched.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import date, datetime, timedelta, timezone, tzinfo
from http.cookies import SimpleCookie
from typing import Any, NamedTuple

import aiohttp
from homeassistant.util import dt as dt_util
from yarl import URL

from ..const import (
    DELIVERED_LOOKBACK_DAYS,
    MAX_BUSINESS_PAGES,
    MAX_ORDER_PAGES,
    MAX_TRACK_LOADS,
    ORDERS_PATHS,
    REQUEST_PAUSE_SECONDS,
    ParcelStatus,
)
from .auth import exchange_token_for_cookies
from .errors import AmazonApiError, AmazonAuthError, AmazonLiveRefusedError
from .locales import classify_order_text
from .pages import (
    BUSINESS_HISTORY_PATH,
    DISABLE_CSD_QUERY,
    LIVE_LOCATION_PATH,
    BusinessRequest,
    LiveReading,
    OrderTile,
    belongs_to_shipment,
    build_record,
    business_card_count,
    business_cards_found,
    business_history_failed,
    describe_page,
    header_carrier_code,
    is_csd_encrypted,
    is_digital_seller,
    is_track_page_path,
    link_shipment,
    live_token_rejected,
    looks_signed_out,
    orders_chunk_link,
    orders_page_link,
    parse_business_cards,
    parse_business_shell,
    parse_live_location,
    parse_live_token,
    parse_order_tiles,
    parse_seller,
    parse_ship_to,
    parse_track_link,
    parse_track_page,
    read_page_state,
    state_timezone,
)
from .parcels import delivered_at, parse_iso, resolve_status, warn_once

_LOGGER = logging.getLogger(__name__)

# suite: allow browser user-agent (the order pages are the website, scraped as a mobile browser)
WEB_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
# suite: allow browser user-agent (amazon.com redirects the iPhone one from the tracking page to order details, #63)
DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ORDER_DETAILS_PATH = "/your-orders/order-details"

_ShipmentKey = tuple[str, str, str]


class _Read(NamedTuple):
    """A shipment's last record, when it was read and the status it resolved to."""

    record: dict[str, Any]
    at: datetime
    status: ParcelStatus


async def _page_zone(name: str | None) -> tzinfo | None:
    """Resolve a tracking page's zone off the event loop; unusable means none."""
    if not name:
        return None
    try:
        return await dt_util.async_get_time_zone(name)
    except (ValueError, OSError):
        # A malformed name, or an overlong one; Amazon's text, not ours.
        return None


def record_shipment(record: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Return the Amazon shipment a record is, whatever its barcode."""
    return (record.get("order_id"), record.get("shipment_id"), record.get("package_id"))


def _business_request(shell: str) -> BusinessRequest:
    request = parse_business_shell(shell)
    if request is None:
        raise AmazonApiError("Amazon Business orders page changed")
    return request


class AmazonClient:
    """Reads one Amazon storefront on behalf of one config entry."""

    def __init__(
        self, domain: str, refresh_token: str, session: aiohttp.ClientSession
    ) -> None:
        """Initialise with the storefront, stored token and per-entry session."""
        self._domain = domain
        self._refresh_token = refresh_token
        self._session = session
        self._requests = 0
        # Shipments read in full once delivered are never fetched again, not
        # even after a restart: they are stored with the entry (#95).
        self._final: dict[_ShipmentKey, dict[str, Any]] = {}
        # Final shipments whose page had a delivery photo. The link dies a few
        # days after the read and is never stored, so after a restart these
        # are read once more for a fresh one.
        self._photo_finals: set[_ShipmentKey] = set()
        self._photo_rereads: set[_ShipmentKey] = set()
        # Last record and read time per shipment, so a capped cycle can
        # rotate through the rest without a barcode flipping in between.
        self._last: dict[_ShipmentKey, _Read] = {}
        # Day a shipment was first read as delivered without a delivery date.
        self._undated: dict[_ShipmentKey, date] = {}
        # When a shipment's own page last failed, so one page Amazon keeps
        # refusing (or no longer serves) waits its turn instead of failing
        # every poll.
        self._deferred: dict[_ShipmentKey, datetime] = {}
        # Shipments sold by a digital-only seller: never a parcel, never read again.
        self._digital: set[_ShipmentKey] = set()
        # Whether the last poll had read every shipment it lists at least once.
        self._listing_complete = True
        # Business: a delivered card drops its shipment and tracking link, so
        # the in-flight card's are kept to carry the parcel over.
        self._business_lines: dict[tuple[str, str], tuple[str, str]] = {}
        # A delivered line's page may link no tracking page (amazon.de), so the
        # in-flight one is kept: without it the parcel loses its tracking id.
        self._track_paths: dict[_ShipmentKey, str] = {}
        # Kept out of the records: the link opens without signing in, and a
        # record is what reaches attributes and event payloads.
        self._photo_urls: dict[tuple[Any, Any, Any], str] = {}
        # Tracking id -> tracking page and the live map's token, kept out of
        # the records like the photo link.
        self._live: dict[str, tuple[str, str]] = {}
        # Whether tracking pages are asked for as a desktop browser: unknown
        # until one lands on order details, False once that is refused.
        self._desktop_track: bool | None = None
        # How far back delivered shipments are read, from the delivered list's
        # retention: never less than the lookback, so events keep working.
        self._reach_days = DELIVERED_LOOKBACK_DAYS
        self._reach_count = 0
        # Shipments the last poll left for a later one: older deliveries, and
        # on start the restored ones still on their way.
        self.catch_up_pending = False

    def set_delivered_reach(self, filter_type: str, amount: int) -> None:
        """Read as far back as the delivered list shows: N days or N parcels."""
        if filter_type == "parcels":
            self._reach_days, self._reach_count = DELIVERED_LOOKBACK_DAYS, amount
        else:
            self._reach_days = max(amount, DELIVERED_LOOKBACK_DAYS)
            self._reach_count = 0

    def _reach(self, tiles: list[OrderTile], today: date) -> set[_ShipmentKey]:
        """Return the listed delivered shipments the delivered list can show.

        Orders come newest first, so the first N delivered shipments listed
        are the N most recent ones.
        """
        cutoff = today - timedelta(days=self._reach_days)
        reach: set[_ShipmentKey] = set()
        seen: set[_ShipmentKey] = set()
        for tile in tiles:
            if not tile.delivered or tile.key in seen:
                continue
            seen.add(tile.key)
            if (
                not tile.delivered_on
                or tile.delivered_on >= cutoff
                or len(seen) <= self._reach_count
            ):
                reach.add(tile.key)
        return reach

    def _unlisted_finals(
        self, groups: dict[_ShipmentKey, list[OrderTile]], today: date
    ) -> dict[_ShipmentKey, dict[str, Any]]:
        """Delivered shipments read before but not listed now, still in reach.

        The walk stops once nothing on a page needs reading, so a parcel
        delivered weeks ago may sit on a page it no longer loads.
        """
        never = datetime.min.replace(tzinfo=timezone.utc)
        unlisted = sorted(
            ((key, record) for key, record in self._final.items() if key not in groups),
            key=lambda item: parse_iso(delivered_at(item[1])) or never,
            reverse=True,
        )
        listed = sum(1 for group in groups.values() if group[0].delivered)
        room = max(self._reach_count - listed, 0)
        cutoff = today - timedelta(days=self._reach_days)
        kept: dict[_ShipmentKey, dict[str, Any]] = {}
        for key, record in unlisted:
            moment = parse_iso(delivered_at(record))
            if (moment and dt_util.as_local(moment).date() >= cutoff) or len(
                kept
            ) < room:
                kept[key] = record
        return kept

    async def _authenticate(self) -> None:
        """Mint fresh website cookies from the refresh token."""
        cookies = await exchange_token_for_cookies(
            self._session, self._domain, self._refresh_token
        )
        jar = self._session.cookie_jar
        for item in cookies:
            cookie: SimpleCookie = SimpleCookie()
            name = item["Name"]
            cookie[name] = str(item["Value"]).strip('"')
            cookie[name]["domain"] = item["domain"]
            cookie[name]["path"] = item.get("Path") or "/"
            cookie[name]["secure"] = bool(item.get("Secure", True))
            jar.update_cookies(cookie, URL(f"https://www.{self._domain}/"))

    async def _fetch_page(
        self,
        path: str,
        *,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Load one signed-in page (a POST with ``form``), mapping every failure."""
        page, _ = await self._fetch_landing(path, form=form, headers=headers)
        return page

    async def _fetch_landing(
        self,
        path: str,
        *,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        """Load one signed-in page; also return the path it landed on.

        Returned rather than kept on the client: the live tracker loads pages
        while a poll runs.
        """
        if self._requests:
            await asyncio.sleep(REQUEST_PAUSE_SECONDS)
        self._requests += 1
        url = path if path.startswith("http") else f"https://www.{self._domain}{path}"
        sent = {"User-Agent": WEB_USER_AGENT, **(headers or {})}
        request = (
            self._session.post(url, data=form, headers=sent)
            if form is not None
            else self._session.get(url, headers=sent)
        )
        async with request as response:
            status = response.status
            if status in (401, 403):
                raise AmazonAuthError(f"HTTP {status}", status_code=status)
            if status in (429, 503):
                _LOGGER.debug("Amazon answered HTTP %s for %s", status, URL(url).path)
                header = response.headers.get("Retry-After")
                try:
                    retry_after = float(header) if header else None
                except ValueError:
                    retry_after = None  # an HTTP-date; the coordinator backs off itself
                raise AmazonApiError(
                    f"HTTP {status}", status_code=status, retry_after=retry_after
                )
            if status != 200:
                raise AmazonApiError(f"HTTP {status}", status_code=status)
            landed_on = response.url.path
            page = await response.text()
        if "/ap/signin" in landed_on or looks_signed_out(page):
            raise AmazonAuthError("redirected to sign-in")
        return page, landed_on

    async def _fetch_tiles(self, today: date) -> list[OrderTile]:
        """Read the orders page, falling back to the legacy history path."""
        failure: AmazonApiError | None = None
        returned: list[str] = []
        for path in ORDERS_PATHS:
            try:
                page, landed_on = await self._fetch_landing(path)
            except AmazonAuthError:
                raise
            except AmazonApiError as err:
                if err.status_code in (429, 503):
                    raise
                failure = err
                continue
            if tiles := parse_order_tiles(page, today):
                return await self._more_tiles(path, page, tiles, today, "")
            if is_csd_encrypted(page):
                page, landed_on = await self._fetch_landing(
                    f"{path}?{DISABLE_CSD_QUERY}"
                )
                if tiles := parse_order_tiles(page, today):
                    return await self._more_tiles(
                        path, page, tiles, today, f"&{DISABLE_CSD_QUERY}"
                    )
            if parse_business_shell(page) is not None:
                return await self._fetch_business_tiles(path, page, today)
            returned.append(describe_page(landed_on, page))
        if failure is not None:
            raise failure
        # An account with no recent orders gets here legitimately; the same
        # outcome after a layout change would otherwise be silent.
        warn_once(
            "no-order-lines",
            "No order lines were recognised on the Amazon orders page. If you"
            " have recent orders, Amazon may have changed the page. What came"
            f" back: {'; '.join(returned)}.",
        )
        return []

    async def _more_tiles(
        self, path: str, page: str, tiles: list[OrderTile], today: date, extra: str
    ) -> list[OrderTile]:
        """Follow the orders page to its next pages while they can still matter.

        Orders come newest first, so the walk ends at the first page holding
        nothing open, nothing delivered within the lookback window, and nothing
        the delivered list shows that has not been read yet.
        """
        if path != ORDERS_PATHS[0]:
            return tiles
        cutoff = today - timedelta(days=DELIVERED_LOOKBACK_DAYS)
        seen = {tile.order_id for tile in tiles}
        page_tiles = tiles
        for page_number in range(1, MAX_ORDER_PAGES + 1):
            link = orders_page_link(page, page_number) or orders_chunk_link(page)
            reach = self._reach(tiles, today)
            if link is None or not any(
                not tile.delivered
                or not tile.delivered_on
                or tile.delivered_on >= cutoff
                or (tile.key in reach and tile.key not in self._final)
                for tile in page_tiles
            ):
                return tiles
            if page_number == MAX_ORDER_PAGES:
                warn_once(
                    "order-pages-capped",
                    f"The Amazon orders list is longer than {MAX_ORDER_PAGES} pages;"
                    " older orders are not read.",
                )
                return tiles
            try:
                page = await self._fetch_page(f"{link}{extra}")
            except AmazonAuthError:
                raise
            except AmazonApiError as err:
                if err.status_code in (429, 503):
                    raise
                return tiles
            page_tiles = [
                tile
                for tile in parse_order_tiles(page, today)
                if tile.order_id not in seen
            ]
            if not page_tiles:
                return tiles
            seen.update(tile.order_id for tile in page_tiles)
            tiles = tiles + page_tiles
        return tiles

    async def _fetch_business_tiles(
        self, path: str, shell: str, today: date
    ) -> list[OrderTile]:
        """Read an Amazon Business order list, which the orders page loads itself.

        Page after page, as the page does on scroll, until one comes back with
        no card.
        """
        request = _business_request(shell)
        renewed = False
        tiles: list[OrderTile] = []
        first_rendered: int | None = None
        for page_number in range(MAX_BUSINESS_PAGES):
            try:
                fragment = await self._post_business(request, page_number)
            except AmazonAuthError as err:
                if err.status_code != 403 or renewed:
                    raise
                # A stale anti-forgery token: a fresh shell carries a new one.
                renewed = True
                request = _business_request(await self._fetch_page(path))
                fragment = await self._post_business(request, page_number)
            if business_history_failed(fragment):
                raise AmazonApiError("Amazon Business order list reported an error")
            rendered = business_card_count(fragment)
            found = business_cards_found(fragment)
            if rendered and rendered > found:
                warn_once(
                    "unread-business-cards",
                    "Amazon showed more Business order cards than could be read,"
                    " so some parcels may be missing; Amazon may have changed how"
                    " the cards look.",
                )
            if page_number == 0:
                first_rendered = rendered
            tiles.extend(
                self._carry_business_line(tile)
                for tile in parse_business_cards(fragment, today)
            )
            if not (found if rendered is None else rendered):
                break
        else:
            warn_once(
                "business-pages-capped",
                f"The Amazon Business order list is longer than {MAX_BUSINESS_PAGES}"
                " pages; older orders are not read.",
            )
        # An empty list may be a silent failure; it must not forget anything.
        if tiles:
            listed = {(tile.order_id, tile.title) for tile in tiles}
            self._business_lines = {
                line: known
                for line, known in self._business_lines.items()
                if line in listed
            }
        if not tiles and not first_rendered:
            warn_once(
                "no-business-lines",
                "The Amazon Business order list came back empty. If you have"
                " orders from the last three months, Amazon may have changed"
                " how the list is requested.",
            )
        return tiles

    async def _post_business(self, request: BusinessRequest, page_number: int) -> str:
        origin = f"https://www.{self._domain}"
        return await self._fetch_page(
            BUSINESS_HISTORY_PATH,
            form=request.form(page_number),
            headers={
                "Accept": "text/html,*/*",
                "X-Requested-With": "XMLHttpRequest",
                "anti-csrftoken-a2z": request.token,
                "Origin": origin,
                "Referer": f"{origin}{ORDERS_PATHS[0]}",
            },
        )

    @property
    def business_lines(self) -> list[list[str]]:
        """The remembered Business lines, in a shape that can be stored."""
        return [
            [order, title, shipment, path]
            for (order, title), (shipment, path) in self._business_lines.items()
        ]

    def restore_business_lines(self, lines: list[list[str]]) -> None:
        """Take back the Business lines remembered before a restart."""
        self._business_lines = {
            (line[0], line[1]): (line[2], line[3])
            for line in lines
            if isinstance(line, list) and len(line) == 4
        }

    @property
    def track_paths(self) -> list[list[str]]:
        """The remembered tracking pages, in a shape that can be stored."""
        return [[*key, path] for key, path in self._track_paths.items()]

    def restore_track_paths(self, paths: list[list[str]]) -> None:
        """Take back the tracking pages remembered before a restart."""
        self._track_paths = {
            (path[0], path[1], path[2]): path[3]
            for path in paths
            if isinstance(path, list)
            and len(path) == 4
            and all(isinstance(part, str) for part in path)
        }

    @property
    def final_count(self) -> int:
        """How many delivered shipments are read in full and no longer fetched."""
        return len(self._final)

    @property
    def final_shipments(self) -> list[list[Any]]:
        """The delivered shipments read in full, in a shape that can be stored."""
        return [
            [*key, record, key in self._photo_finals]
            for key, record in self._final.items()
        ]

    def restore_final_shipments(self, shipments: list[list[Any]]) -> None:
        """Take back the delivered shipments read before a restart."""
        final: dict[_ShipmentKey, dict[str, Any]] = {}
        photos: set[_ShipmentKey] = set()
        for item in shipments:
            if not (
                isinstance(item, list)
                and len(item) == 5
                and all(isinstance(part, str) for part in item[:3])
                and isinstance(item[3], dict)
            ):
                continue
            key = (item[0], item[1], item[2])
            # Read before the seller (and the progress-tracker link) was
            # read: read once more. A parcel without a tracking link at all
            # stays, or it would be read again on every start.
            if "seller" not in item[3]:
                continue
            record = item[3]
            # Stored before its courier wording was read (#110): the header
            # is all it takes, no new read.
            header = record.get("carrier_header")
            if header and not record.get("carrier_code"):
                record = {**record, "carrier_code": header_carrier_code(header)}
            final[key] = record
            if item[4] is True:
                photos.add(key)
        self._final = final
        self._photo_finals = photos
        self._photo_rereads = set(photos)

    @property
    def moving_shipments(self) -> list[list[Any]]:
        """The last read of every shipment still on its way, in a shape that can be stored."""
        return [
            [*key, read.record, read.at.isoformat()]
            for key, read in self._last.items()
            if key not in self._final
        ]

    def restore_moving_shipments(self, shipments: list[list[Any]]) -> None:
        """Take back the last read of the shipments on their way before a restart."""
        for item in shipments:
            if not (
                isinstance(item, list)
                and len(item) == 5
                and all(isinstance(part, str) for part in item[:3])
                and isinstance(item[3], dict)
                and isinstance(item[4], str)
            ):
                continue
            at = parse_iso(item[4])
            if at is None:
                continue
            key = (item[0], item[1], item[2])
            self._last.setdefault(key, _Read(item[3], at, resolve_status(item[3])))

    def limit_photo_rereads(self, shipments: set[tuple[Any, Any, Any]]) -> None:
        """Read again only the restored shipments whose photo will be shown."""
        self._photo_rereads &= shipments

    def _carry_business_line(self, tile: OrderTile) -> OrderTile:
        """Keep a Business parcel's shipment once its card reads as delivered."""
        line = (tile.order_id, tile.title)
        if tile.shipment_id:
            self._business_lines[line] = (tile.shipment_id, tile.pop_path)
            return tile
        known = self._business_lines.get(line)
        if known is None:
            return tile
        return dataclasses.replace(
            tile, shipment_id=known[0], pop_path=known[1], follow=True
        )

    async def _read_shipment(
        self, tiles: list[OrderTile], today: date, order_shipped: bool = False
    ) -> dict[str, Any]:
        """Follow the order line to its tracking page and build the record."""
        lead_path = tiles[0].pop_path
        lead_page: str | None = None
        track_path: str | None = None
        track_page: str | None = None
        # A Business order page is never followed: it has no tracking on it.
        if tiles[0].follow and is_track_page_path(lead_path):
            # amazon.fr links an in-flight line straight to its tracking page.
            track_path = lead_path
            track_page = await self._fetch_track_page(lead_path)
        elif tiles[0].follow:
            shipment_id = tiles[0].shipment_id
            remembered = self._track_paths.get(tiles[0].key)
            # A path remembered before #61 may be another shipment's.
            if remembered and not belongs_to_shipment(
                remembered, shipment_id, order_shipped
            ):
                remembered = None
            if (
                remembered
                and shipment_id
                and link_shipment(remembered) == shipment_id
                and tiles[0].key in self._last
            ):
                # Naming this very shipment, it is what the order line's page
                # would link again; loading that page only costs a request.
                track_path = remembered
            else:
                lead_page = await self._fetch_page(lead_path)
                track_path = (
                    parse_track_link(lead_page, shipment_id, order_shipped)
                    or remembered
                )
            if track_path:
                track_page = await self._fetch_track_page(track_path)
        if track_path:
            self._track_paths[tiles[0].key] = track_path
        track = None
        if track_page is not None:
            # Without a usable zone of its own, the page's times are the
            # user's: Home Assistant's zone, never naive.
            state = read_page_state(track_page)
            zone = await _page_zone(state_timezone(state))
            track = parse_track_page(
                track_page, today, zone or dt_util.get_default_time_zone(), state
            )
            # A line not yet dispatched has neither, legitimately.
            if (
                track.tracking_id is None
                and not track.events
                and track.state.get("shortStatus") != "ORDER_PLACED"
            ):
                warn_once(
                    "empty-track-page",
                    "A shipment tracking page held no tracking id and no timeline;"
                    " Amazon may have changed the page.",
                )
        elif classify_order_text(tiles[0].status_text)[0] in (
            ParcelStatus.IN_TRANSIT,
            ParcelStatus.OUT_FOR_DELIVERY,
        ):
            warn_once(
                "no-track-link",
                "A shipped Amazon order line linked to no tracking page we could"
                " find, so its carrier, tracking id and timeline are missing;"
                " Amazon may use a different tracking page on this storefront.",
            )
        record = build_record(
            self._domain,
            tiles,
            track_path,
            track,
            read_at=dt_util.now(),
            ship_to=parse_ship_to(lead_page) if lead_page else None,
            seller=self._seller(tiles[0], lead_page),
        )
        if track is not None and track.delivery_photo_url:
            self._photo_urls[record_shipment(record)] = track.delivery_photo_url
        if track is not None and track.tracking_id and track.live_token and track_path:
            self._live[track.tracking_id] = (track_path, track.live_token)
        return record

    def _seller(self, lead: OrderTile, lead_page: str | None) -> str | None:
        """Read the seller off the order page, else keep the last one read."""
        if lead_page is not None:
            return parse_seller(lead_page, lead.shipment_id)
        last = self._last.get(lead.key)
        return last.record.get("seller") if last else None

    async def _fetch_track_page(self, path: str) -> str:
        """Load a tracking page, as a desktop browser where Amazon needs that.

        amazon.com sends the iPhone user agent from the tracking page to the
        order details, which carries no page state or timeline we read (#63).
        """
        page: str | None = None
        if self._desktop_track is not True:
            page, landed_on = await self._fetch_landing(path)
            if self._desktop_track is False or _ORDER_DETAILS_PATH not in landed_on:
                return page
            self._desktop_track = True
        try:
            desktop, landed_on = await self._fetch_landing(
                path, headers={"User-Agent": DESKTOP_USER_AGENT}
            )
            if _ORDER_DETAILS_PATH not in landed_on:
                return desktop
        except AmazonAuthError:
            pass  # Only this retry was refused; the mobile page decides below.
        if page is None:
            page = await self._fetch_page(path)
        self._desktop_track = False
        warn_once(
            "desktop-track-refused",
            "Amazon sends this storefront's tracking pages to the order details,"
            " for a desktop browser too; the delivery photo is read from there,"
            " the timeline and stop count stay empty.",
        )
        return page

    def _merge_shared_tracking(
        self, records: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Fold shipments Amazon lists apart but ships in one parcel (#54)."""
        merged: list[dict[str, Any]] = []
        by_code: dict[str, dict[str, Any]] = {}
        for record in records:
            code = record.get("tracking_id")
            if not code or code not in by_code:
                if code:
                    # A copy, so the cached record does not grow every poll.
                    record = {**record, "items": list(record["items"])}
                    by_code[code] = record
                merged.append(record)
                continue
            kept = by_code[code]
            kept["items"].extend(record["items"])
            kept["line_item_ids"] = [
                *kept["line_item_ids"],
                *(i for i in record["line_item_ids"] if i not in kept["line_item_ids"]),
            ]
            photo = self._photo_urls.get(record_shipment(record))
            if photo:
                self._photo_urls.setdefault(record_shipment(kept), photo)
        return merged

    def delivery_photo_url(self, shipment: tuple[Any, Any, Any]) -> str | None:
        """Return the delivery photo's link for a shipment, if its page had one."""
        return self._photo_urls.get(shipment)

    async def async_fetch_photo(self, url: str) -> tuple[bytes, str | None]:
        """Download a delivery photo; the link is signed, so it needs no sign-in."""
        async with self._session.get(url) as response:
            if response.status != 200:
                raise AmazonApiError(
                    f"HTTP {response.status}", status_code=response.status
                )
            return await response.read(), response.content_type

    async def async_live_location(self, tracking_id: str) -> LiveReading | None:
        """Ask the live map where the driver bringing a parcel is.

        Uses the cookies of the last poll. A refused token is renewed once by
        loading the tracking page again.
        """
        known = self._live.get(tracking_id)
        if known is None:
            return None
        path, token = known
        payload = await self._post_live(tracking_id, token)
        if live_token_rejected(payload):
            fresh = parse_live_token(await self._fetch_page(path))
            if fresh is None:
                raise AmazonLiveRefusedError("tracking page carries no live token")
            self._live[tracking_id] = (path, fresh)
            payload = await self._post_live(tracking_id, fresh)
            if live_token_rejected(payload):
                warn_once(
                    "live-token-refused",
                    "Amazon's live map refused a token fresh from the tracking"
                    " page; live tracking pauses until the next account poll.",
                )
                raise AmazonLiveRefusedError("live map refused a fresh token")
        return parse_live_location(payload)

    async def _post_live(self, tracking_id: str, token: str) -> Any:
        async with self._session.post(
            f"https://www.{self._domain}{LIVE_LOCATION_PATH}",
            data={"trackingId": tracking_id, "csrfToken": token},
            headers={
                "User-Agent": WEB_USER_AGENT,
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
            },
        ) as response:
            if response.status in (401, 403):
                raise AmazonLiveRefusedError(
                    f"HTTP {response.status}", status_code=response.status
                )
            if response.status != 200:
                raise AmazonApiError(
                    f"HTTP {response.status}", status_code=response.status
                )
            try:
                return await response.json(content_type=None)
            except ValueError as err:
                # A sign-in page instead of JSON; the next poll deals with it.
                raise AmazonLiveRefusedError("live map answered no JSON") from err

    def _is_final(
        self, key: _ShipmentKey, tiles: list[OrderTile], read: _Read, today: date
    ) -> bool:
        """Whether a shipment is delivered and needs no further reads.

        The milestone can say delivered before the order line carries the
        delivery date; reading it once more the next day picks that date up.
        """
        status = read.status
        # Waiting at a pickup point: its order line already reads delivered, but
        # the collection is still to come.
        if status is ParcelStatus.AT_PICKUP_POINT:
            return False
        # The resolved status, so a parcel collected from a locker counts too.
        if not (tiles[0].delivered or status is ParcelStatus.DELIVERED):
            return False
        if delivered_at(read.record) is not None:
            return True
        return self._undated.setdefault(key, today) < today

    def _waiting_at_pickup_point(self, key: _ShipmentKey) -> bool:
        last = self._last.get(key)
        return last is not None and last.status is ParcelStatus.AT_PICKUP_POINT

    def _last_tried(self, key: _ShipmentKey) -> datetime | None:
        tried = [self._last[key].at] if key in self._last else []
        if key in self._deferred:
            tried.append(self._deferred[key])
        return max(tried, default=None)

    @property
    def listing_complete(self) -> bool:
        """Whether every listed shipment has been read (or refused) at least once.

        After a restart the capped fan-out needs a few polls for that, and a
        shipment it reaches late is not a new one.
        """
        return self._listing_complete

    async def async_get_parcels(
        self, *, starting: bool = False
    ) -> list[dict[str, Any]]:
        """Return one raw record per shipment worth showing.

        While ``starting``, deliveries older than the lookback and shipments
        restored from before the restart are left for a later poll: reading
        them holds up Home Assistant's start.
        """

        # The pause is between the loads of one poll, not before its first.
        self._requests = 0
        await self._authenticate()
        # Home Assistant's zone, not the OS's: a container often runs on UTC.
        today = dt_util.now().date()
        tiles = await self._fetch_tiles(today)

        groups: dict[_ShipmentKey, list[OrderTile]] = {}
        for tile in tiles:
            groups.setdefault(tile.key, []).append(tile)
        self._last = {k: v for k, v in self._last.items() if k in groups}
        self._undated = {k: v for k, v in self._undated.items() if k in groups}
        self._deferred = {k: v for k, v in self._deferred.items() if k in groups}
        self._digital &= set(groups)
        unlisted: dict[_ShipmentKey, dict[str, Any]] = {}
        if groups:  # An empty list may be a bad page, not an empty account.
            unlisted = self._unlisted_finals(groups, today)
            self._final = {
                k: v for k, v in self._final.items() if k in groups or k in unlisted
            }
            self._photo_finals &= set(self._final)
            self._photo_rereads &= set(groups)
            self._track_paths = {
                k: v for k, v in self._track_paths.items() if k in groups
            }

        shipped_orders = {tile.order_id for tile in tiles if tile.shipment_id}
        cutoff = today - timedelta(days=DELIVERED_LOOKBACK_DAYS)
        reach = self._reach(tiles, today)
        work: list[_ShipmentKey] = []
        # Delivered before the lookback, read only for the delivered list.
        backfill_keys: set[_ShipmentKey] = set()
        for key, group in groups.items():
            lead = group[0]
            if key in self._digital:
                continue
            if key in self._final and key not in self._photo_rereads:
                continue
            if (
                lead.delivered
                and lead.delivered_on
                and lead.delivered_on < cutoff
                and not self._waiting_at_pickup_point(key)
            ):
                if key not in reach:
                    continue
                backfill_keys.add(key)
            work.append(key)
        if starting:
            # A restored delivery is only here for a fresh photo link.
            later = backfill_keys | {
                key for key in work if key in self._last or key in self._final
            }
            self.catch_up_pending = any(key in later for key in work)
            work = [key for key in work if key not in later]
        else:
            self.catch_up_pending = False

        never = datetime.min.replace(tzinfo=timezone.utc)
        # Parcels still moving come first; the delivered list can wait a poll.
        work.sort(
            key=lambda key: (key in backfill_keys, self._last_tried(key) or never)
        )
        # Only a shipment that loads a page counts against the cap; a
        # delivered Business card is read off the list and costs nothing.
        loads = 0
        failed_in_a_row = 0
        for key in work:
            if groups[key][0].follow:
                if loads >= MAX_TRACK_LOADS:
                    continue
                loads += 1
            try:
                record = await self._read_shipment(
                    groups[key], today, key[0] in shipped_orders
                )
            except AmazonAuthError:
                raise
            except (AmazonApiError, aiohttp.ClientError, TimeoutError) as err:
                status = err.status_code if isinstance(err, AmazonApiError) else None
                known_bad = key in self._deferred
                self._deferred[key] = datetime.now(timezone.utc)
                # One failed page keeps the rest of the poll. A second in a row
                # is Amazon throttling or failing the account, so the poll
                # fails, unless that page already failed before: a page Amazon
                # no longer serves must not fail every poll.
                if failed_in_a_row and (status in (429, 503) or not known_bad):
                    raise
                failed_in_a_row += 1
                _LOGGER.debug(
                    "Keeping a shipment's last record: its page failed (%s)",
                    f"HTTP {status}" if status else type(err).__name__,
                )
                continue
            failed_in_a_row = 0
            self._deferred.pop(key, None)
            self._photo_rereads.discard(key)
            if is_digital_seller(record.get("seller")):
                self._digital.add(key)
                self._last.pop(key, None)
                self._final.pop(key, None)
                self._photo_finals.discard(key)
                continue
            read = self._last[key] = _Read(
                record, datetime.now(timezone.utc), resolve_status(record)
            )
            if self._is_final(key, groups[key], read, today):
                self._final[key] = record
                self._undated.pop(key, None)
                if key in self._photo_urls:
                    self._photo_finals.add(key)
                else:
                    self._photo_finals.discard(key)
            else:
                self._final.pop(key, None)
                self._photo_finals.discard(key)

        self._listing_complete = all(
            key in self._last or key in self._deferred for key in work
        )
        records: list[dict[str, Any]] = []
        for key in groups:
            if key in self._digital:
                continue
            if key in self._final:
                records.append(self._final[key])
            elif key in self._last:
                records.append(self._last[key].record)
        records.extend(unlisted.values())
        # A record restored from before the seller was known to be digital.
        records = [r for r in records if not is_digital_seller(r.get("seller"))]
        records = self._merge_shared_tracking(records)
        listed = {record_shipment(record) for record in records}
        self._photo_urls = {
            shipment: url
            for shipment, url in self._photo_urls.items()
            if shipment in listed
        }
        codes = {record.get("tracking_id") for record in records}
        self._live = {code: v for code, v in self._live.items() if code in codes}
        return records

"""Follow Amazon's own driver on the live map while a parcel is out for delivery.

Opt-in, separate from the coordinator's poll: one light request per parcel
every minute, with the cookies and token the last poll left behind.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import HOT_INTERVAL_MINUTES, LIVE_INTERVAL_SECONDS, ParcelStatus
from .client import AmazonClient
from .errors import AmazonApiError, AmazonAuthError, AmazonLiveRefusedError
from .pages import LiveReading
from .parcels import warn_once

_LOGGER = logging.getLogger(__name__)

LIVE_TIMEOUT_SECONDS = 20
# The states a real live map has shown. DELIVERED ends the stop.
_DELIVERED = "DELIVERED"
_KNOWN_STATES = {"PICKED_UP", "YOU_ARE_NEXT", _DELIVERED}


def _is_live_candidate(parcel: dict) -> bool:
    """Only Amazon's own fleet has the live map, and only on the delivery day."""
    return (
        parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
        and parcel.get("carrier") == "Amazon"
        and parcel["raw"].get("barcode_source") == "tracking_id"
        and bool(parcel["raw"].get("tracking_id"))
    )


class LiveTracker:
    """Asks for the driver's position of every parcel Amazon is delivering."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: AmazonClient,
        request_refresh: Callable[[], Awaitable[None]],
    ) -> None:
        """Start idle; the coordinator hands the parcels over after each poll."""
        self._hass = hass
        self._entry = entry
        self._client = client
        self._request_refresh = request_refresh
        # Barcode -> tracking id of the parcels worth following.
        self._targets: dict[str, str] = {}
        self._readings: dict[str, LiveReading] = {}
        # Parcels the live map called delivered before the poll caught up.
        self._finished: set[str] = set()
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._listeners: list[Callable[[], None]] = []
        self._busy = False
        self._paused_until: datetime | None = None

    @property
    def barcodes(self) -> list[str]:
        """The parcels followed, one driver tracker each."""
        return list(self._targets)

    def reading(self, barcode: str) -> LiveReading | None:
        """Return the live map's last answer for a parcel."""
        return self._readings.get(barcode)

    @property
    def located(self) -> int:
        """How many followed parcels have a driver position (diagnostics)."""
        return sum(1 for r in self._readings.values() if r.position is not None)

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``listener`` whenever the parcels or their positions may have changed."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            self._listeners.remove(listener)

        return _remove

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def async_set_parcels(self, parcels: list[dict]) -> None:
        """Follow the parcels of the last poll that Amazon is delivering now."""
        targets = {
            parcel["barcode"]: str(parcel["raw"]["tracking_id"])
            for parcel in parcels
            if _is_live_candidate(parcel)
        }
        self._readings = {b: r for b, r in self._readings.items() if b in targets}
        self._finished &= set(targets)
        # A poll that still lists the parcel lifts a pause.
        self._paused_until = None
        self._targets = targets
        if targets and self._unsub_timer is None:
            self._unsub_timer = async_track_time_interval(
                self._hass,
                self._async_tick,
                timedelta(seconds=LIVE_INTERVAL_SECONDS),
                cancel_on_shutdown=True,
            )
            # The first position now, not a minute later.
            self._entry.async_create_background_task(
                self._hass, self._async_tick(), "amazon_orders live map"
            )
        elif not targets:
            self.async_stop()
        self._notify()

    @callback
    def async_stop(self) -> None:
        """Stop asking; the entry unloads or nothing is out for delivery."""
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    async def _async_tick(self, _now: datetime | None = None) -> None:
        if self._busy or not self._targets:
            return
        if self._paused_until is not None:
            if dt_util.utcnow() < self._paused_until:
                return
            self._paused_until = None
        self._busy = True
        delivered = False
        try:
            for barcode, code in list(self._targets.items()):
                if barcode in self._finished:
                    continue
                if self._paused_until is not None:
                    break
                answered, reading = await self._async_read(code)
                if not answered:
                    # A one-off failure keeps the last position; a pause may
                    # last a quarter of an hour, too long for a stale one.
                    if self._paused_until is not None:
                        self._readings.pop(barcode, None)
                    continue
                if reading is None:
                    self._readings.pop(barcode, None)
                    continue
                self._readings[barcode] = reading
                if reading.state not in _KNOWN_STATES:
                    warn_once(
                        f"live-state={reading.state}",
                        f'Amazon\'s live map reported the state "{reading.state}",'
                        " which we have not seen before; please share it.",
                    )
                if reading.state == _DELIVERED:
                    self._finished.add(barcode)
                    delivered = True
        finally:
            self._busy = False
        self._notify()
        if delivered:
            # The poll then fires the delivered event and fetches the photo.
            await self._request_refresh()

    async def _async_read(self, code: str) -> tuple[bool, LiveReading | None]:
        """Return whether the live map answered, and what it said."""
        try:
            async with asyncio.timeout(LIVE_TIMEOUT_SECONDS):
                return True, await self._client.async_live_location(code)
        except AmazonApiError as err:
            if err.status_code in (429, 503) or isinstance(
                err, (AmazonAuthError, AmazonLiveRefusedError)
            ):
                # Throttled or refused: wait for the account's own poll, which
                # also decides on a reauth.
                self._paused_until = dt_util.utcnow() + timedelta(
                    minutes=HOT_INTERVAL_MINUTES
                )
            _LOGGER.debug("Amazon's live map failed: %s", err.detail)
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Amazon's live map failed: %s", type(err).__name__)
        return False, None

"""Device tracker for Amazon: the driver bringing each parcel, on the live map."""

from __future__ import annotations

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AmazonConfigEntry
from .account.live import LiveTracker
from .device import ATTRIBUTION, build_device_info

PARALLEL_UPDATES = 0


def driver_unique_id(entry_id: str, barcode: str) -> str:
    """Return the unique id of the tracker for the driver bringing a parcel."""
    return f"{entry_id}_driver_{barcode}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AmazonConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add one driver tracker per parcel followed and keep the set in sync."""
    coordinator = entry.runtime_data.coordinator
    live = coordinator.live
    registry = er.async_get(hass)
    known: set[str] = set()

    @callback
    def _sync() -> None:
        current = set(live.barcodes) if live else set()
        if live and (new := current - known):
            known.update(new)
            async_add_entities(
                [AmazonDriver(live, entry, barcode) for barcode in sorted(new)]
            )
        # After a restart, a parcel the capped fan-out has not reached yet is
        # not gone; with the option off, every tracker goes.
        if live and not coordinator.listing_complete:
            return
        keep = {driver_unique_id(entry.entry_id, barcode) for barcode in current}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == "device_tracker" and entity.unique_id not in keep:
                # Removed via the registry, not self-removal, to avoid ghost entities.
                registry.async_remove(entity.entity_id)
        known.intersection_update(current)

    _sync()
    if live:
        entry.async_on_unload(live.async_add_listener(_sync))


class AmazonDriver(TrackerEntity):
    """Where Amazon's driver is while bringing one parcel."""

    _attr_has_entity_name = True
    _attr_translation_key = "driver"
    _attr_attribution = ATTRIBUTION

    def __init__(
        self, live: LiveTracker, entry: AmazonConfigEntry, barcode: str
    ) -> None:
        """Initialise the tracker."""
        self._live = live
        self._barcode = barcode
        self._attr_unique_id = driver_unique_id(entry.entry_id, barcode)
        self._attr_translation_placeholders = {"barcode": barcode}
        self._attr_device_info = build_device_info(entry)  # type: ignore[assignment]  # TrackerEntity types it None, but a device is allowed
        self._read()

    async def async_added_to_hass(self) -> None:
        """Follow the live map's answers."""
        await super().async_added_to_hass()
        self.async_on_remove(self._live.async_add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self._read()
        self.async_write_ha_state()

    def _read(self) -> None:
        reading = self._live.reading(self._barcode)
        position = reading.position if reading else None
        self._attr_available = position is not None
        self._attr_latitude = position.latitude if position else None
        self._attr_longitude = position.longitude if position else None
        self._attr_location_accuracy = (
            position.accuracy if position and position.accuracy is not None else 0
        )
        self._attr_extra_state_attributes = (
            {
                "barcode": self._barcode,
                "stops_remaining": reading.stops_remaining,
                "next_stop": reading.state == "YOU_ARE_NEXT",
                "located_at": position.located_at.isoformat()
                if position.located_at
                else None,
            }
            if reading and position
            else {"barcode": self._barcode}
        )

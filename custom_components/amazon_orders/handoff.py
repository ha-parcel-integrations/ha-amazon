"""Hand parcels over to the suite's carrier integrations.

Amazon is a shop: it knows what was ordered, the carrier knows where the parcel
is. Handing a parcel to the carrier's integration gives the user its delivery
window, pickup point and full history. Whatever the carrier does not accept
simply stays listed here.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .account.parcels import warn_once
from .const import (
    CONF_CONTENTS,
    CONF_COUNTRY,
    CONF_HAND_OFF,
    CONF_POSTAL_CODE,
    CONF_TRACKING_CODE,
    DEFAULT_HAND_OFF,
    DOCS_CARRIERS_URL,
    DOMAIN,
    HAND_OFF_CARRIERS,
    HAND_OFF_COVERED_BY,
    HAND_OFF_WITHOUT_ISSUE,
    SERVICE_TRACK_PARCEL,
    SERVICE_UNTRACK_PARCEL,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

# The order list is incomplete after a restart (the fan-out is capped), so a
# missing code is only forgotten once it is old enough to be truly gone.
FORGET_AFTER = timedelta(days=30)

# A Colis Privé id is the 12-digit parcel number followed by the delivery
# postcode (5 digits in France, 4 in Belgium and Luxembourg); colis_prive
# appends a hub's postcode itself. amazon.com.be puts a "B" before a Belgian
# postcode (#118).
_COLIS_PRIVE_ID_RE = re.compile(r"(\d{12})(?:B(\d{4})|(\d{4,5}))")


def _track_data(domain: str, code: str, storefront: str | None) -> dict[str, str]:
    """Return the carrier's ``track_parcel`` fields for this code.

    A "B" before the postcode names Belgium. Otherwise a 4-digit postcode is
    Belgian or Luxembourgish and only amazon.com.be names which; elsewhere the country is left out and the carrier picks its hub by
    postcode alone, or refuses when that is ambiguous.
    """
    if domain == "colis_prive" and (match := _COLIS_PRIVE_ID_RE.fullmatch(code)):
        number, belgian, postcode = match.groups()
        data = {CONF_TRACKING_CODE: number, CONF_POSTAL_CODE: belgian or postcode}
        if belgian:
            data[CONF_COUNTRY] = "be"
        elif len(postcode) == 5:
            data[CONF_COUNTRY] = "fr"
        elif storefront == "amazon.com.be":
            data[CONF_COUNTRY] = "be"
        return data
    return {CONF_TRACKING_CODE: code}


def issue_id(carrier_domain: str) -> str:
    """One Repair issue per carrier domain, shared by every Amazon entry."""
    return f"carrier_not_set_up_{carrier_domain}"


def async_clear_issues(hass: HomeAssistant) -> None:
    """Drop every carrier issue, once no Amazon entry is left to need one."""
    for domain, _, _ in HAND_OFF_CARRIERS.values():
        ir.async_delete_issue(hass, DOMAIN, issue_id(domain))


def _shipment_key(parcel: dict[str, Any]) -> str | None:
    """Return the order line this parcel is, or ``None`` when Amazon did not say.

    Order id, shipment id and package id together name one package of one
    order. All three must be present: a partial key could match another
    package of the same order.
    """
    raw = parcel.get("raw") or {}
    parts = [raw.get("order_id"), raw.get("shipment_id"), raw.get("package_id")]
    if not all(parts):
        return None
    return ":".join(str(part) for part in parts)


def _hand_off_target(parcel: dict[str, Any]) -> str | None:
    """Return the carrier domain this parcel belongs to, else ``None``."""
    raw = parcel["raw"]
    if parcel.get("carrier") == "Amazon":
        return None
    # A stand-in barcode is not something a carrier can look up.
    if raw.get("barcode_source") != "tracking_id" or not parcel.get("barcode"):
        return None
    # A wrong guess would hide the parcel here and strand it at the carrier.
    if raw.get("carrier_guessed"):
        return None
    target = HAND_OFF_CARRIERS.get(str(raw.get("carrier_code")).lower())
    return target[0] if target else None


class HandOff:
    """Per-entry hand-off state: what was handed over, and the calls to do it."""

    def __init__(self, hass: HomeAssistant, entry_id: str, options: Any) -> None:
        """Remember the entry; the stored state is read on first use."""
        self._hass = hass
        self._entry_id = entry_id
        self._options = options
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.hand_off.{entry_id}"
        )
        self._loaded = False
        # code -> {"domain": carrier domain, "since": ISO time of the hand-off,
        #          "shipment": order:shipment:package, when Amazon named it}
        self._handed: dict[str, dict[str, str]] = {}
        # Codes that already failed this session; retried only after a reload.
        self._failed: set[str] = set()

    @property
    def _started(self) -> bool:
        """Whether Home Assistant is done starting (``is_running`` is true earlier)."""
        return self._hass.state is CoreState.running

    @property
    def enabled(self) -> bool:
        """Whether the user wants parcels handed off."""
        return bool(self._options.get(CONF_HAND_OFF, DEFAULT_HAND_OFF))

    async def _load(self) -> None:
        if self._loaded:
            return
        stored = await self._store.async_load() or {}
        self._handed = dict(stored.get("handed", {}))
        self._loaded = True

    async def _save(self) -> None:
        await self._store.async_save({"handed": self._handed})

    async def async_remove(self) -> None:
        """Forget the stored state when the entry is removed."""
        await self._store.async_remove()

    async def _track(
        self, domain: str, code: str, contents: str | None, storefront: str | None
    ) -> bool:
        """Hand a code to the carrier; ``False`` when the carrier refused it."""
        data = _track_data(domain, code, storefront)
        # The parcel is hidden here once handed off, so the carrier keeps the titles.
        if contents:
            data[CONF_CONTENTS] = contents
        try:
            await self._hass.services.async_call(
                domain, SERVICE_TRACK_PARCEL, data, blocking=True
            )
        except (HomeAssistantError, vol.Invalid) as err:
            # vol.Invalid: an older release of the carrier whose schema does not
            # take one of the fields yet, which is no HomeAssistantError.
            _LOGGER.warning(
                "The %s integration did not accept tracking code %s (%s)."
                " Add it there by hand if you want it tracked by %s; it stays"
                " listed here until then.",
                domain,
                code,
                err,
                domain,
            )
            return False
        return True

    async def _untrack(self, domain: str, code: str, storefront: str | None) -> None:
        """Take a superseded code off the carrier; a refusal is logged, not raised."""
        data = {
            CONF_TRACKING_CODE: _track_data(domain, code, storefront)[
                CONF_TRACKING_CODE
            ]
        }
        if not self._hass.services.has_service(domain, SERVICE_UNTRACK_PARCEL):
            _LOGGER.warning(
                "Amazon now ships the parcel with tracking code %s under a new"
                " code; the %s integration has no untrack_parcel service, so"
                " remove %s there by hand",
                code,
                domain,
                code,
            )
            return
        try:
            await self._hass.services.async_call(
                domain, SERVICE_UNTRACK_PARCEL, data, blocking=True
            )
        except (HomeAssistantError, vol.Invalid) as err:
            _LOGGER.warning(
                "The %s integration did not untrack superseded code %s (%s);"
                " remove it there by hand",
                domain,
                code,
                err,
            )
            return
        _LOGGER.info(
            "Amazon ships the parcel once tracked as %s under a new tracking"
            " code; untracked %s at the %s integration",
            code,
            code,
            domain,
        )

    async def _release_relabelled(self, parcels: list[dict]) -> bool:
        """Untrack handed-off codes whose package Amazon now ships under another code.

        Only a package that is in this poll's order list counts: its order line
        names the same order, shipment and package as the handed-off code, but a
        different real tracking id (the seller relabelled it, often with another
        courier). A code that is merely missing from the list is never touched:
        after a restart the list is incomplete, so absence proves nothing.
        """
        now_by_key: dict[str, dict] = {}
        for parcel in parcels:
            key = _shipment_key(parcel)
            raw = parcel.get("raw") or {}
            if (
                key is not None
                and parcel.get("barcode")
                and raw.get("barcode_source") == "tracking_id"
            ):
                now_by_key[key] = parcel
        changed = False
        for code, handed in list(self._handed.items()):
            current = now_by_key.get(handed.get("shipment") or "")
            if current is None or current.get("barcode") == code:
                continue
            # Unconfirmed: that Amazon keeps order, shipment and package ids
            # when a seller relabels a package. Say so once, so a wrong
            # untrack gets reported.
            warn_once(
                "hand_off_relabelled",
                "Amazon now ships a handed-off package under a new tracking"
                " code (same order, shipment and package); the old code was"
                " untracked at its integration. That this is the same package"
                " is assumed from those ids, not confirmed.",
            )
            await self._untrack(
                handed["domain"], code, (current.get("raw") or {}).get("domain")
            )
            del self._handed[code]
            changed = True
        self._warn_unmatched_relabel(parcels, now_by_key)
        return changed

    def _warn_unmatched_relabel(
        self, parcels: list[dict], now_by_key: dict[str, dict]
    ) -> None:
        """Surface the case the relabel match cannot see, without acting on it.

        If Amazon gave a relabelled package new shipment or package ids, no key
        matches and nothing is untracked. Seen from here: the handed-off code
        is gone from an order that is still listed, and that order now has a
        real tracking id nobody handed off. That is only a hint (a second
        package of the order looks the same), so it is logged once and nothing
        is untracked.
        """
        listed = {parcel.get("barcode") for parcel in parcels}
        new_by_order: dict[str, int] = {}
        for key, parcel in now_by_key.items():
            if parcel.get("barcode") not in self._handed:
                order = key.split(":", 1)[0]
                new_by_order[order] = new_by_order.get(order, 0) + 1
        for code, handed in self._handed.items():
            key = handed.get("shipment") or ""
            if not key or code in listed or key in now_by_key:
                continue
            if new_by_order.get(key.split(":", 1)[0]):
                warn_once(
                    "hand_off_relabel_unmatched",
                    "An order with a handed-off package now lists a new tracking"
                    " code under other shipment or package ids, and the handed-off"
                    " code is gone from it. If the seller relabelled the package,"
                    " Amazon changed those ids: the old code was left at its"
                    " integration and has to be removed by hand.",
                )
                return

    def _covered(self, domain: str) -> bool:
        """Whether an account-based integration already lists this carrier's parcels."""
        return any(
            self._hass.config_entries.async_entries(other)
            for other in HAND_OFF_COVERED_BY.get(domain, ())
        )

    def _sync_issues(self, needed: set[str]) -> None:
        """Raise an issue for a missing carrier; clear it once the carrier is there.

        An issue is never cleared because its parcels went away: a user who
        ignored it would be nagged again by the next such parcel.
        """
        for domain, name, slug in HAND_OFF_CARRIERS.values():
            if domain in HAND_OFF_WITHOUT_ISSUE:
                continue
            if self._hass.services.has_service(
                domain, SERVICE_TRACK_PARCEL
            ) or self._covered(domain):
                ir.async_delete_issue(self._hass, DOMAIN, issue_id(domain))
            elif domain in needed:
                url = f"{DOCS_CARRIERS_URL}#{slug}"
                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    issue_id(domain),
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="carrier_not_set_up",
                    translation_placeholders={"carrier": name, "url": url},
                    learn_more_url=url,
                )

    async def async_process(self, parcels: list[dict]) -> list[dict]:
        """Hand parcels over and return the ones still shown here.

        A parcel is only handed off once it has a real tracking id, so from then
        on the carrier is the authority on it and its own retention cleans it
        up. The one exception is a package this poll still lists under a new
        tracking id (see ``_release_relabelled``): its old code is untracked.
        """
        await self._load()

        if not self.enabled:
            # The issue itself offers turning this off as the way out.
            async_clear_issues(self._hass)
            if self._handed:
                self._handed = {}
                await self._save()
            return parcels

        changed = await self._release_relabelled(parcels) if self._started else False
        needed: set[str] = set()
        shown: list[dict] = []
        for parcel in parcels:
            code = parcel.get("barcode")
            if code in self._handed:
                continue
            target = _hand_off_target(parcel)
            if (
                target is None
                or code is None
                or parcel["delivered"]
                or code in self._failed
                or not self._started
            ):
                shown.append(parcel)
                continue
            if not self._hass.services.has_service(target, SERVICE_TRACK_PARCEL):
                needed.add(target)
                shown.append(parcel)
            elif await self._track(
                target,
                code,
                parcel.get("contents"),
                (parcel.get("raw") or {}).get("domain"),
            ):
                self._handed[code] = {
                    "domain": target,
                    "since": dt_util.utcnow().isoformat(),
                }
                if (key := _shipment_key(parcel)) is not None:
                    self._handed[code]["shipment"] = key
                changed = True
            else:
                self._failed.add(code)
                shown.append(parcel)

        seen = {p.get("barcode") for p in parcels}
        cutoff = dt_util.utcnow() - FORGET_AFTER
        stale = [
            code
            for code, handed in self._handed.items()
            if code not in seen
            and (since := dt_util.parse_datetime(handed["since"])) is not None
            and since < cutoff
        ]
        for code in stale:
            del self._handed[code]
            changed = True

        if self._started:
            self._sync_issues(needed)
        if changed:
            await self._save()
        return shown

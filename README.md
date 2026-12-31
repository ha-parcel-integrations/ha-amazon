# Amazon Parcel Tracker

<!-- ha-marketplace:exclude-start -->
[![Release](https://img.shields.io/github/v/release/ha-parcel-integrations/ha-amazon.svg)](https://github.com/ha-parcel-integrations/ha-amazon/releases)
[![Downloads](https://img.shields.io/github/downloads/ha-parcel-integrations/ha-amazon/total.svg)](https://github.com/ha-parcel-integrations/ha-amazon/releases)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5.svg)](https://hacs.xyz)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
<!-- ha-marketplace:exclude-end -->

> 📦 Part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/), a family of package-tracking integrations for Home Assistant that all publish the same parcel format, statuses and events, so they plug into cross-carrier automations and the optional [Parcel Aggregator](https://github.com/ha-parcel-integrations/ha-parcel-aggregator). Browse the other carriers on the website.
>
> 💬 Questions or feedback? Join the discussion on the [Home Assistant community](https://community.home-assistant.io/t/packages-postnl-dhl-nl-dpd-and-gls-parcel-integration/112433/).

A custom Home Assistant integration that tracks your [Amazon](https://www.amazon.com) orders. Sign in to your own Amazon account once, and every shipment of your recent orders is imported automatically — no tracking codes to enter. Add the integration once per Amazon country and account you shop with.

Built on the [ha-parcel-integrations](https://ha-parcel-integrations.github.io/) format: it publishes the same canonical parcel format, statuses and events as the other carrier integrations, so it plugs straight into the [Parcel Aggregator](https://github.com/ha-parcel-integrations/ha-parcel-aggregator) and cross-carrier automations.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Options](#options)
- [Removal](#removal)
- [Sensors](#sensors)
- [Parcel status reference](#parcel-status-reference)
- [Delivery photo](#delivery-photo)
- [Stops away](#stops-away)
- [Live driver tracking](#live-driver-tracking)
- [Events](#events)
- [Examples](#examples)
- [Debugging](#debugging)
- [Troubleshooting](#troubleshooting)
- [Related integrations](#related-integrations)
- [Disclaimer](#disclaimer)
- [Credits](#credits)
- [Contributing](#contributing)
- [License](#license)

## Features

- Auto-imports every shipment of your recent orders — no per-parcel setup
- One entry per Amazon country and account, each with its own sign-in, so two people in a household can each add their own account on the same Amazon
- Amazon Business accounts too (seen on amazon.fr): every order of the account from the last three months, whoever placed or paid for it
- Per-parcel sensor with the canonical status (`registered` / `in_transit` / `out_for_delivery` / `delivered` / …), Amazon's own status text and a link to the tracking page
- The delivery carrier Amazon names (for example Dragonfly or DHL) on every parcel
- Hands parcels over to the matching carrier integration when you have it set up, for a delivery window, pickup point and full history (see [Hand-off to carrier integrations](#hand-off-to-carrier-integrations))
- Summary sensors: incoming parcels, next delivery, recently delivered parcels
- Read-only **Deliveries** calendar
- Amazon's proof-of-delivery photo as an image entity, for parcels Amazon's own fleet delivers (see [Delivery photo](#delivery-photo))
- How many stops the driver still has before your parcel, while Amazon's own fleet is on its way (see [Stops away](#stops-away))
- Opt-in: the driver on Home Assistant's map, updated every minute while Amazon's own fleet delivers your parcel (see [Live driver tracking](#live-driver-tracking))
- Events + device triggers for no-code automations (parcel registered, status changed, delivered, delivery time changed)
- Opt-in per-parcel status history
- Manual refresh button and a diagnostic last-update sensor

## Requirements

- Home Assistant 2025.12 or newer
- An Amazon account for the country you want to follow. You sign in on Amazon's own page in your browser, so your password never goes through Home Assistant.
- A browser on any device to complete that sign-in once (including any verification Amazon asks for).

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

1. Open the Marketplace and search for **Amazon**.
2. Install it.
3. Restart Home Assistant.

Or click the button below to open it directly in the Marketplace:

[![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ha-parcel-integrations&repository=ha-amazon&category=integration)

### Manual

Copy `custom_components/amazon_orders` into your `config/custom_components/` folder and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=amazon_orders)

Or set it up by hand: add the integration via **Settings → Devices & Services → Add Integration → Amazon**.

1. Pick the Amazon country you shop on.
2. Open the sign-in link shown in your own browser. It is Amazon's sign-in for the Alexa app. That is expected: Home Assistant signs in as an Alexa device, so it gets a lasting sign-in without ever seeing your password.
3. Sign in with the account's **current** login email and complete any verification Amazon asks for. An old email may still log in on Amazon's website, but the sign-in then registers nothing: the "Home Assistant Parcels" device never appears and the orders come back empty.
4. You end up on a page whose address starts with `https://www.amazon.com/ap/maplanding`, even if you shop on another country's Amazon. It may look blank or like an error, but that page is the goal. Copy its full address from the address bar and paste it back into Home Assistant straight away.

A device named "*your name*'s Home Assistant Parcels" then appears in your Amazon account under *Manage Your Content and Devices*. That is this integration. Removing it there signs Home Assistant out, and Home Assistant then asks you to sign in again.

Add the integration again to follow another country or another Amazon account. Entries are named after the account, so two accounts on one country stay apart. If Amazon stops accepting the stored sign-in, Home Assistant asks you to repeat these steps.

Each sign-in, whether for a second country or a fresh one after reauth, adds another (numbered) "Home Assistant Parcels" device to the device list in your Amazon account; the old ones can be removed there.

Only shipments of recent orders are followed: those still on their way, those delivered in the last week, and older deliveries as far back as the delivered parcels option shows (read once, then remembered). Older deliveries are read after Home Assistant has started, so they never slow down the start. To keep the load on Amazon low, at most ten shipments are read per update, so a very large number of open orders catches up over several updates.

## Options

Open **Configure** on the integration entry:

| Section | Option | Default | Description |
|---|---|---|---|
| Delivered parcels | Filter by / amount | last 7 days | How long delivered parcels stay visible on the delivered sensor. Amazon is read as far back as this asks for, within the orders the first five pages of Amazon's order list show. |
| Parcel history | Include status history | off | Adds a `history` attribute per parcel with each status update. |
| Carrier integrations | Hand off parcels to carrier integrations | on | Passes parcels to the carrier's own integration. See below. |
| Live driver tracking | Follow the Amazon driver on the map | off | Adds a driver tracker per parcel, updated every minute while Amazon's own fleet delivers it. See [Live driver tracking](#live-driver-tracking). |

Polling isn't one of these settings: the integration polls on a dynamic,
status-driven schedule with nothing to configure.

## Hand-off to carrier integrations

Amazon only knows what you ordered. The carrier that delivers the parcel knows
much more: the delivery window, the pickup point, the full tracking history.
So when a carrier has its own integration in the
[ha-parcel-integrations](https://ha-parcel-integrations.github.io/carriers/)
family and you have it set up, this integration hands the parcel over to it and
stops listing it, so you do not see it twice. Today that covers
**DHL** (the `dhl` integration), **Colis Privé**, **Dragonfly**, **Equick**, **La Poste**,
**Poste Italiane**, **YunExpress**,
**DPD** (a myDPD account for the Netherlands, France, Germany or another
country DPD's own app covers; no repair notice asks you to add DPD), **bpost**
(a bpost hub set up for your postal code; with only a My bpost account the
parcel stays listed here as well) and **USPS** (a USPS entry set up with API
Tracking; with only Informed Delivery the parcel stays listed here, and no
repair notice asks you to add it).

On amazon.fr, a tracking page sometimes names no courier at all. When its
tracking number has the Colissimo shape (a digit, a letter, then 11 digits), the
parcel is shown as La Poste's, but it stays here: a guess is never handed over.
A page that names La Poste itself is handed over like any other, and so is
one that names Colis Privé. A Colis Privé parcel goes to the Colis Privé hub
set up for its delivery postcode (France, Belgium and Luxembourg); with no
hub for that postcode it stays listed here.
The log says once that the courier was guessed, so you can tell us if it was
right.

- It is on by default and can be turned off under **Configure**; the last step
  of adding the integration asks about it too. Turning it off lists those parcels
  here again; they also stay in the carrier integrations.
- If the carrier integration is not set up, the parcel simply stays here, and a
  repair notice links to that carrier's page so you can add it. You can ignore
  the notice.
- Parcels from other carriers, Amazon's own deliveries and shipments without a
  tracking number are never handed over, and neither are parcels that are
  already delivered.
- If a carrier integration refuses a tracking number (for example because it
  has more than one account to choose from), a warning in the log says so, and
  the parcel stays listed here. Add the number to that integration by hand if
  you want it tracked there.
- The parcel's `contents` (the item titles, or your own text from
  `amazon_orders.update_contents`) goes along, so the carrier integration shows
  what is inside. A change made here after the hand-over does not follow; set it
  in the carrier integration instead.
- Once handed over, a parcel belongs to the carrier integration, which also
  follows a return and removes the parcel after its own retention period.
- If Amazon later lists the same package under a new tracking number (the
  seller relabelled it, sometimes with another courier), the old number is
  removed from the carrier integration it was handed to, and the new one is
  treated like any other parcel. Nothing is removed just because a number no
  longer appears in your order list.

## Dynamic polling

Polling isn't a setting here — the integration adjusts its own cadence to
what your tracked parcels are actually doing:

- **Quiet hours** — no polling between 00:00–06:00 local time, aside from one
  catch-up check at each end of that window (around midnight and around 6
  AM), so an overnight update is never missed.
- **Hot (every 15 minutes)** — all day while any tracked parcel is due today
  (on its way or out for delivery, with a delivery day or window that lies
  entirely on today), and for a parcel out for delivery from an hour before
  its window opens (or immediately if no window is known yet). Amazon's vans
  set off hours before the window and often deliver ahead of it.
- **Normal (every 45 minutes)** — for anything else still on its way.
- **Idle (every 2 hours)** — with nothing on its way, since every update signs in
  again and reads your orders page. It never fully stops: that's also how a new
  shipment on your account gets discovered.
- A small, fixed per-hub offset is added on top, so not every Amazon
  hub out there polls at exactly the same second.

Every parcel is remembered across restarts with what was last read about it,
so starting Home Assistant only signs in and reads your orders list. Right
after the start, parcels on their way show what was read before the restart.
Their tracking pages are read again once Home Assistant has started, and so is
the page of a delivered parcel with a photo in the delivered list, because
Amazon's link to the photo expires. A parcel that is new since the last run is
read straight away.

When the tracking page predicts a delivery window (amazon.fr shows one for a
parcel out for delivery, for example "14:00 - 16:30"; amazon.de writes
"Ankunft heute 7h – 13h", or "Now arriving today 3 pm - 6 pm" in English), it fills `planned_from` /
`planned_to` and the delivery calendar. When the order line only names a day
("Arriving tomorrow", "Arriving Oct 27-29", "Arriving 20 November",
"Arriving Wednesday", "Arriving now", "Zustellung: Freitag", "Llega hoy", "Llega mañana", "Llegará el 27 de noviembre",
"Wordt bezorgd tussen 3 december en 5 december"), the window is that whole day, or
the whole span of days, shown in the calendar as an all-day event, until a
timed window replaces it. An order line with
times ("Arriving today 6 pm – 10 pm", "Now arriving today 2 PM - 4 PM") gives
that window when the parcel has no tracking page of its own yet. An overnight
window ("Arriving overnight 1 AM – 6 AM") is placed in the coming night.
Without either, a parcel that is out for
delivery is treated as "hot" and polled every 15 minutes until it is delivered.

## Removal

Standard HA removal applies: **Settings → Devices & Services → Amazon → ⋮ → Delete**. Your stored sign-in is removed with the entry, and the "Home Assistant Parcels" device is signed out of your Amazon account too (if Amazon cannot be reached, remove it there yourself).

## Sensors

| Entity | Description |
|---|---|
| `sensor.amazon_<storefront>_incoming_parcels` | Number of active shipments, full list under the `parcels` attribute |
| `sensor.amazon_<storefront>_parcel_<code>` | One per shipment, named after its tracking id; state is the canonical status, attributes carry the full normalised parcel |
| `sensor.amazon_<storefront>_next_delivery` | Earliest expected delivery moment across all active parcels |
| `sensor.amazon_<storefront>_en_route_to_pickup_point` | Incoming parcels on their way to a pickup point that have not arrived yet |
| `sensor.amazon_<storefront>_awaiting_pickup` | Incoming parcels that are ready to collect at a pickup point |
| `sensor.amazon_<storefront>_delivered_parcels` | Recently delivered parcels (see the retention option) |
| `calendar.amazon_<storefront>_deliveries` | Read-only calendar of expected deliveries, no extra API calls |
| `image.amazon_<storefront>_delivery_photo_<code>` | One per delivered parcel with a photo in the delivered list (see [Delivery photo](#delivery-photo)) |
| `sensor.amazon_<storefront>_last_successful_update` | Diagnostic: when Amazon was last polled successfully |

`<storefront>` is the Amazon site of the entry, for example `amazon_nl`: `sensor.amazon_amazon_nl_incoming_parcels`. With several accounts, rename the devices to tell them apart. Entities created before 1.10.1 keep their old entity IDs.

A delivered parcel moves from its per-parcel sensor to the delivered sensor automatically.

### Parcel attributes

Every parcel has the same attributes as in the other carrier integrations. Two of them hold what is particular to Amazon:

| Attribute | Type | Description |
|---|---|---|
| `raw` | dict | The record the integration read from Amazon's pages. Will be removed in a later major version |
| `extra` | dict | Other useful fields, such as the order number, what Amazon says about the delivery, where the parcel was left or the stops the driver has left; `{}` when there are none. An empty field is left out. [API fields](docs/api-fields.md) lists every field and what we do with it. Kept out of the recorder database |

`raw` will be removed in a later major version, so move your dashboards and
automations to `extra` ([announcement](https://github.com/orgs/ha-parcel-integrations/discussions/83)).
Home Assistant shows a message under **Settings → System → Repairs** when an
automation or script seems to read `raw`. It does not check dashboards, template
sensors and custom cards.

Each parcel's `contents` shows the titles of its order lines; the `amazon_orders.update_contents` action replaces that with your own text for a tracking code (an empty text clears it); it also titles the calendar event and shows on the next-delivery sensor. With several accounts it goes to every account that lists the code; name one with the optional `config_entry_id` (needed for a code no account lists yet). Text set on a parcel that has no tracking id yet moves to its tracking id once Amazon shows one.

### Next expected update

The diagnostic **Next expected update** sensor estimates when the next automatic refresh is due, so a dashboard can tell current data from a stalled integration. It is unknown when polling is disabled or before the first successful poll; allow a small grace period, since the time is an estimate. See [Polling diagnostics](docs/polling-diagnostics.md).

## Parcel status reference

The `status` field is the carrier-agnostic enum shared by the whole integration family:

| Status | Meaning |
|---|---|
| `registered` | Amazon says the order has not been dispatched yet |
| `in_transit` | In an Amazon or carrier facility, or on the way between them |
| `out_for_delivery` | With the courier today |
| `delivered` | Delivered, including left in the letterbox or collected from an Amazon Locker or a pickup point (amazon.fr's "Prélevé le …", amazon.nl's "Opgehaald op …", which also set `pickup`). A shipment Amazon cannot track (such as a letter sent without tracking) counts as delivered on its promised day once that day is more than 3 days past |
| `unknown` | A status we have not mapped yet; it is logged once as a warning. An order line with no tracking whose wording is not recognised is `unknown` too, and is not counted as incoming |

Amazon also reports other situations (a parcel waiting at a pickup point, a return, a delivery problem), but none of those have been seen on a real parcel yet, so they are not mapped. If your parcel shows `unknown`, the warning in the log names what Amazon said.

Order-line wording is recognised in English, Dutch, French, German, Spanish, Italian, Swedish and Polish. The main English wording is confirmed against real orders on amazon.com, the main Dutch wording against real orders on amazon.com.be, the main French wording against real orders on amazon.fr and "Llega hoy", "Llega mañana", "Llegará …" and "Entregado" against real orders on amazon.es, and "Consegnato …", "Rimborsato", "Reso avviato" and "Reso completo" against real orders on amazon.it; the rest are best guesses, so the first time one is used the log asks you to confirm it. Cancelled, returned, refunded and digital order lines and in-store purchases (Whole Foods Market) are not shown, nor are orders sold by Audible, such as an audiobook pre-order.

Amazon's own human-readable text is always available as `raw_status`.

Amazon writes the tracking timeline in the language of your account. English, Dutch, German and French timeline wording is mapped; another language's timeline still gives the right parcel status (that comes from a language-independent code), but the individual history entries come back without one, and the log names each unmapped line so it can be added.

## Delivery photo

When Amazon's own fleet delivers a parcel it usually takes a photo of where it left it. The integration shows that photo as an image entity, served by Home Assistant behind its own sign-in. Use it on a dashboard like any image entity, or in a notification.

The entity exists and holds the photo by the time the `amazon_orders_parcel_delivered` event fires, and the event names it in `extra.delivery_photo_entity_id` (left out when there is no photo), so an automation can use it right away:

```yaml
image: >-
  {% set photo = trigger.event.data.extra.get('delivery_photo_entity_id') %}
  {{ '/api/image_proxy/' ~ photo if photo else '' }}
```

A ready-to-paste automation is in [`examples/automations/notify_with_delivery_photo.yaml`](examples/automations/notify_with_delivery_photo.yaml).

Things to know:

- **Only Amazon's own fleet.** A parcel carried by Dragonfly, DHL or Colis Privé has no photo and no entity.
- **It lasts as long as the parcel is in the delivered list** (see the retention option). The entity then goes away.
- **Right after Home Assistant starts, the photo can take a moment to load.** It is downloaded in the background so it doesn't hold up the start.
- **The photo has to be on the tracking page at the moment the parcel reads as delivered.** Amazon Business parcels that are delivered don't load that page, so they usually have no photo.

## Stops away

While Amazon's own fleet has a parcel on its way to you, the tracking page counts the driver's remaining stops. While the parcel is out for delivery, the parcel sensor carries that number as `extra.stops_away` (`1` when Amazon says your parcel is the driver's next stop, left out when Amazon shows no count), for example for a notification when the driver is close:

```yaml
triggers:
  - trigger: template
    value_template: >-
      {{ (state_attr('sensor.amazon_orders_parcel_<code>', 'extra') or {}).get('stops_away') in [1, 2, 3, 4] }}
```

Things to know:

- **It is as fresh as the last poll.** Out-for-delivery parcels are polled every 15 minutes, so a driver can pass a few stops in between. With [live driver tracking](#live-driver-tracking) on, the driver's tracker has a fresher count (`stops_remaining`, Amazon's own number, every minute), so the two can differ.
- **A change in the count fires no event**, only the sensor updates.
- **Only the German, English and French wording is read so far** ("8 Stopps entfernt", "Du bist der nächste Halt", "8 stops away" on amazon.de, "5 livraisons avant la vôtre." on amazon.fr). Other wording is logged once as a warning, so it can be added.

## Live driver tracking

Turn on **Follow the Amazon driver on the map** in the options, and each parcel
that Amazon's own fleet has out for delivery gets a `device_tracker` for its
driver (for example `device_tracker.amazon_amazon_fr_driver_<code>`). It asks
Amazon's live map for the driver's position every minute, the way the tracking
page does, and the tracker shows the driver on Home Assistant's map. Its
attributes say which parcel it follows (`barcode`), the stops left before yours
(`stops_remaining`), whether yours is the next stop (`next_stop`) and when the
position was taken (`located_at`).

For a notification when the driver is close, combine it with the
[Proximity](https://www.home-assistant.io/integrations/proximity/) integration
or a zone, or watch for any driver whose next stop is yours:

```yaml
triggers:
  - trigger: template
    value_template: >-
      {{ states.device_tracker
         | selectattr('attributes.next_stop', 'defined')
         | selectattr('attributes.next_stop')
         | list | count > 0 }}
```

Things to know:

- **Off by default.** Each check is one more request on your Amazon account.
  It only runs while a parcel is out for delivery with Amazon's own fleet, and
  stops once nothing is.
- **Only Amazon's own fleet.** A parcel that DHL, DPD or another carrier
  delivers has no live map on Amazon.
- **The tracker comes and goes with the delivery.** It appears when the parcel
  is out for delivery, is unavailable until the live map has a position, and
  is removed once the parcel is no longer out for delivery.
- **The delivery ends the tracking.** When the live map says delivered, the
  integration reads your orders straight away, so the parcel's delivered event
  and photo come within a minute instead of at the next poll.
- **The route is recorded** like any device tracker's, so the map card can
  draw it (`hours_to_show`). The recorder's retention decides how long it is
  kept.
- **It steps back when Amazon refuses.** If Amazon throttles or refuses the
  live map, tracking waits for the next account poll before asking again.
- **Seen on amazon.fr only so far.** Another storefront may not offer the live
  map; the tracker then stays unavailable.

## Events

The integration fires these on the event bus (also available as device triggers on the Amazon device):

| Event | When |
|---|---|
| `amazon_orders_parcel_registered` | A new parcel appears in the active list |
| `amazon_orders_parcel_status_changed` | A parcel's canonical status changes (`old_status` / `new_status` in the payload), except the final hop to delivered |
| `amazon_orders_parcel_delivered` | A parcel is delivered |
| `amazon_orders_parcel_delivery_time_changed` | A parcel's expected delivery time changes to a new value (`old_planned_from`, `new_planned_from`, `old_planned_to`, `new_planned_to` in the payload) |

Every payload is the full normalised parcel plus the hub's `device_id`. Events are suppressed on the first refresh after start-up.

## Examples

Ready-to-paste automations and dashboard snippets live in [`examples/`](examples/), such as notifying you when a parcel is out for delivery.

### Community Lovelace cards

Third-party cards that work with this integration's sensors:

- [jonisnet/ha-parcel-card](https://github.com/jonisnet/ha-parcel-card)
- [klaptafel/ha-package-tracker-card](https://github.com/klaptafel/ha-package-tracker-card)

## Debugging

```yaml
logger:
  logs:
    custom_components.amazon_orders: debug
```

## Troubleshooting

- **Setup keeps asking me to sign in again** — Amazon ended the stored sign-in (for example after a password change or a security check). Follow the sign-in steps again; nothing else needs to change.
- **I don't end up on a `maplanding` page** — finish every step Amazon shows (verification code, passkey, puzzle) in the same browser tab. If you land on another Amazon page, open a fresh sign-in link from Home Assistant and try again, if needed in a private window.
- **Setup works but every sensor stays at 0, and no "Home Assistant Parcels" device shows up in my Amazon account** — you probably signed in with an old login email that Amazon still accepts on its website. Remove the entry and add it again with the account's current login email.
- **The pasted address is rejected** — copy the whole address, including everything after the `?`, and paste it straight away. If it still fails, open a fresh sign-in link; each link is meant for one sign-in.
- **A parcel shows `unknown`** — Amazon said something we have not mapped yet. The log line "Unrecognised Amazon status" names it: please [open an issue](https://github.com/ha-parcel-integrations/ha-amazon/issues/new?template=unrecognised_status.yml) with that line.
- **"An Amazon order placed … shows no status and no tracking page"** — that order is left out of the incoming parcels. Look it up in your Amazon account by its order date; if it is a parcel on its way, open an issue saying what Amazon shows for it.
- **An order shows up as a parcel named after a shipment code** — that order line has no tracking page yet, so it is keyed on Amazon's shipment code until a tracking id appears.
- **Nothing is imported** — only orders from the last few months show on Amazon's orders page, and only recent shipments are followed. Check the log for a warning that no order lines were recognised: it also appears when you simply have no recent orders, but otherwise Amazon may have changed the page.
- **A Business parcel is missing** — only the first five pages of the Business order list are read (the newest orders of the last three months, whoever placed or paid for them), and the log says so once when the list is longer. If Amazon shows more cards than could be read, or a card names no order, the log says so once.
- **A delivered parcel has the wrong delivery day** — when Amazon's wording for the delivery day is not recognised, the day the parcel was first seen as delivered is used, and the log names the wording once so it can be added.

## Related integrations

This integration is part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/) — a family of
parcel-carrier integrations that all publish the same canonical parcel format,
statuses and events.

- [**Parcel Aggregator**](https://github.com/ha-parcel-integrations/ha-parcel-aggregator) rolls every installed carrier
  up into one set of sensors.
- Browse [the organisation](https://ha-parcel-integrations.github.io/) for the current list of supported carriers.

## Disclaimer

This is an independent, community-built project. It is not affiliated with, endorsed by, sponsored by, or supported by Amazon, Home Assistant, or any other third party referenced in this project. Please don't contact Amazon for support with this integration.

All third-party trademarks, trade names, product names, logos, and other brand assets are the property of their respective owners. References to them are solely to identify the relevant carrier or service and do not imply affiliation, sponsorship, or endorsement. Nothing in this project grants or implies any licence or right to use third-party brand assets.

This integration may rely on public, unofficial, or undocumented carrier interfaces, accessed with your own account or API key where required. These may change or be withdrawn without notice and may be subject to Amazon's terms. Data is sent only to Amazon's own services or those of its group; this project operates no servers of its own. You are responsible for ensuring that your use complies with applicable law and those terms. Use is at your own risk; see the [licence](LICENSE) for warranty limitations.

This integration reads the Amazon website with your own signed-in account and may break when Amazon changes it.

## Credits

The Amazon sign-in and device-registration flow is adapted from [alexapy](https://gitlab.com/keatontaylor/alexapy) by Keaton Taylor and Alan Tse (Apache-2.0), the library behind [Alexa Media Player](https://github.com/alandtse/alexa_media_player). Thank you to its maintainers for working out and maintaining that flow. See [NOTICE](NOTICE) for the licence details. The suite disclaimer above applies to these projects too.

## Contributing

Pull requests and issues are welcome. Please open an issue before
submitting a large change.

Amazon's wording lives in one file per language in
[`custom_components/amazon_orders/account/locales/`](custom_components/amazon_orders/account/locales/)
(`de.py`, `fr.py`, `nl.py`, …). To add a phrase your account shows, or a
whole language, change only that file. Put wording you saw on your own
account under `confirmed`, and wording you expect but have not seen under
`plausible`.

## License

[MIT](LICENSE)

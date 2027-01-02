# Working in this repository

Home Assistant custom integration for **Amazon** parcel tracking.
Distributed via the Marketplace; not part of HA core. One carrier in the
[ha-parcel-integrations](https://github.com/ha-parcel-integrations) suite,
**generated from ha-carrier-template** — everything outside *Carrier-specific
notes* is suite-wide; when in doubt check the template or a sibling repo.
No DTO layer.

API mechanics — endpoints, parameters, status vocabularies — live in the
private `carrier-research/amazon-logistics/api/` and are **never** copied here.

## Shared conventions — fetch when relevant

Suite-wide rules live in
[`.github/CONVENTIONS.md`](https://github.com/ha-parcel-integrations/.github/blob/main/CONVENTIONS.md)
and are **not** repeated here. Don't fetch it every session — fetch it **before**
you act in one of these areas:

| Before you … | Fetch `CONVENTIONS.md` § |
|---|---|
| touch entities, sensors, config/options flow, coordinator, diagnostics, translations | *Home Assistant developer docs* (its table points on to the canonical HA page — don't rely on memory) |
| add/rename a parcel field, a `ParcelStatus`, or a bus event; change the sort/first-refresh; touch unmapped-status logging | *Parcel contract* — exact key set, units, sort, events + suppression; `tests/account/test_parcels.py::test_normalize_publishes_exactly_the_canonical_keys` guards the key set |
| change which optional field this carrier populates vs. always returns `None` | Update `const.py`'s `CAPABILITIES` in the same commit — it feeds the comparison table on the docs site, so a field that starts (or stops) coming back non-null and isn't reflected there is a wrong claim on the website, not just a stale comment. If this carrier has more than one backend (a country-specific transport, not just a config option) with genuinely different field support, `CAPABILITIES` should be a `CAPABILITIES_BY_VARIANT` dict instead — one frozenset per backend, so a field only some backends populate doesn't get silently intersected away or overclaimed for the rest. A field you could not verify (no real parcel yet) goes in `PENDING_CAPABILITIES` instead of being left out — the site then says "awaiting data" rather than claiming the API never exposes it; move it into `CAPABILITIES` once confirmed |
| ship anything that rests on unconfirmed data | *Unconfirmed data* — one-shot WARNINGs for every guessed shape/code |
| consider "fixing" a lint/pattern the skill flags (poll interval, inline client, sync requests) | *Deliberate skill divergences* — likely intentional, don't re-flag |
| commit, bump, tag, release, or write release notes; add a feature without a test | *Workflow / Commits / Versioning / Testing* |

**Suite-wide tripwires, kept inline on purpose:**
- **First refresh in `__init__.py`, before `async_forward_entry_setups`** — from
  a forwarded platform HA can't catch `ConfigEntryNotReady` and half-sets-up the
  entry. Runtime-only; tests don't catch a regression.
- **Setup stale-entity sweep is scoped to `domain == "sensor"` and skips
  `non_parcel_unique_ids`** — else it deletes the refresh button / the
  summary+diagnostic sensors. Add a new non-parcel sensor's unique_id to the set.
- **Per-parcel sensors are removed by the summary sensor** via
  `entity_registry.async_remove` (self-removal races and leaves ghosts).
- **The pickup-point summaries are a pair.** A carrier that can deliver to a
  pickup point or locker exposes both `en_route_to_pickup_point` and
  `awaiting_pickup`, even before a real parcel has shown the status or flag
  (they read 0 until then; record it in `PENDING_*`). A carrier without pickup
  points exposes neither and keeps `pickup` constantly False.
  See *Parcel contract* in `CONVENTIONS.md`. Say "pickup point", not
  "ServicePoint"/"parcel shop"/"locker", for the generic concept; the
  example carrier demonstrates both canonical sensors.

## Carrier-specific notes

API mechanics (the sign-in chain, the shape of each response, vocabularies,
what was tried and failed) live in the private
`carrier-research/amazon-logistics/api/` and are never copied here. This
section keeps decisions only.

**Removing an entry deregisters its device, best effort.** `async_remove_entry`
signs the "Home Assistant Parcels" device out of the Amazon account so it does
not linger in the device list. It never raises, never blocks removal, has a
short timeout and is never retried; a failure is one debug line. The entry
stores only the storefront domain, so the regional-then-global API host
fallback runs again.

**Variants are layouts, not countries.** Every page shape is tried on every
storefront; the storefront named next to a shape below is where it was first
seen, not where it lives. A probe of amazon.nl (2026-12-06) found shapes first
reported elsewhere: the orders list's chunk paging (amazon.de), the mobile
order details with the "Ship to" section (amazon.com) and the
`progress-tracker/package` tracking link (amazon.fr). Amazon rolls a new
layout out next to the old one, and the user agent (mobile or desktop) picks
between them, so a fix for one storefront's "new" page usually applies to all.
Never branch on the storefront for page structure; only wording (`locales/`),
date order and courier guesses (`_LA_POSTE_STOREFRONTS`) differ per country.

**Sign-in durability, partly open.** The maintainer built and shipped ahead of
the research gate. Continuously polling installs hold one sign-in across
restarts without a reauth. Still unanswered: whether a sign-in survives days
with Home Assistant off, and whether signing in on a second install with the
same account ends the first one's sign-in.

Account model reading Amazon's own signed-in surfaces: a named maintainer
exception for Amazon **only**, never a precedent for another carrier. Prefer
the structured state a response carries over anything meant for display.

- **One config entry per Amazon account per country** (`unique_id` =
  `<storefront>:<account id from the registration>`, else the device serial
  when Amazon names no account); `single_config_entry` is deliberately not
  set. Entries from 0.2.0 and earlier are keyed on the storefront alone and
  adopt the account key on their first reauth, as does an entry keyed on its
  serial (Amazon named no account): neither has an account to check against,
  so its reauth takes the new key, unless another entry already holds it
  (`already_configured`). Reauth of an account-keyed entry with another
  account aborts `wrong_account`.
- **Sign-in is a pasted link, never a password form.** Entry data holds the
  storefront, the refresh token and the device serial, all redacted in
  diagnostics. Never fall back to a password login.
- **"No order lines" says what came back** (`describe_page`): path, title, size,
  a few counts. A bot check and a new layout read the same otherwise. Only
  structure goes in, because users paste this line into public issues.
- **Encrypted order cards are read again once.** Amazon sometimes serves the
  orders page with its cards encrypted for its own script to decrypt; a page
  without order lines that carries the marker is fetched once more in the
  readable form (`DISABLE_CSD_QUERY`). `describe_page` reports `encrypted yes` when even that
  stayed encrypted.
- **The consumer orders list is read page by page** (#79). The client follows
  the **pagination bar's own link** to the next page (`orders_page_link`: only
  inside the bar, only the orders path, so the bar's filter is kept) and reads
  the same page again in the readable form when the list is encrypted. It stops at a page
  with nothing open, nothing delivered within `DELIVERED_LOOKBACK_DAYS` and
  nothing in the delivered reach (below) that is not cached yet, at
  a page adding no new order, and at `MAX_ORDER_PAGES` (one-shot warning only
  when a further page exists); a failed later page keeps what was read, a
  429/503 or a refused session fails the poll. The newer layout has no bar
  (amazon.de, reporter, 2026-12-01; amazon.nl too by 2026-12-06): its page
  names the next chunk of orders itself (`orders_chunk_link`); the last chunk
  names none. A
  storefront paginating another way is read as one page. An old line
  whose wording or date can't be read keeps the walk going to the cap.
- **`stops_away` comes from the live map's callout** (confirmed on amazon.de by #24's reporter, 2026-11-09): text only, so it is
  parsed from "N Stopps entfernt", "N stops away" (the English wording is
  plausible, not yet seen by our own users) or
  amazon.fr's "N livraisons avant la vôtre." (confirmed 2026-11-27; the
  singular is plausible), a trailing full stop allowed. The
  callout naming the parcel as the next stop reads as 0: "Du bist der nächste
  Halt" is confirmed on amazon.de (2026-11-23), the "Sie" and English forms are
  plausible. `extra` counts the same way as every carrier: the other stops before
  yours, only while `out_for_delivery`. Other wording warns once, masked. The rest of
  the live map's state is dropped from `page_state`: it holds the delivery
  address's coordinates. No event for a count change, and the account poll is not made
  faster for it (every poll loads several pages on the user's account).
- **Live driver tracking is opt-in** (`CONF_LIVE_TRACKING`, off by default;
  built on amazon.fr captures of a real delivery, 2026-11-27, but not yet run
  on a live parcel; the position's timestamp is read as seconds or
  milliseconds, since no capture settles the unit). `account/live.py` runs beside the
  coordinator, not in it: every `LIVE_INTERVAL_SECONDS` it makes one light
  request per parcel that is `out_for_delivery`, carried by `Amazon` and keyed
  on a real tracking id, with the cookies of the last poll and a token the
  tracking page carries. The client keeps that token to itself, like the photo
  link, and renews it once from the tracking page when refused. One
  `device_tracker` per followed parcel (`driver_unique_id`), added and removed
  with the followed set like the photo entities (removal waits for
  `listing_complete`); all of them go when the option is off. The delivery
  address's coordinates sit in the same answer and are never read. The
  driver's are recorded like any tracker's (maintainer decision, so the map
  can draw the route) but stay out of diagnostics. Delivered on the live map
  asks the coordinator for a refresh,
  so the delivered event and photo do not wait for the next poll. 429/503,
  a refused session (401/403, a sign-in page) and a token refused again right
  after renewal (warns once) pause it until the next account poll; it never
  raises reauth, the poll does. A pause drops the last position; a one-off
  failure (a timeout, another HTTP error) keeps it.
  Only `PICKED_UP`, `YOU_ARE_NEXT` and `DELIVERED` have been seen; another
  state warns once.
- **Auth failure -> reauth once, then polling pauses** (`AmazonAuthError` ->
  `ConfigEntryAuthFailed`). 429 and 503 back off through the coordinator,
  except a single shipment page that fails (#49; any status, a timeout or a
  connection error): that shipment keeps its last record and goes to the back
  of the fan-out queue, and the poll carries on. A second failed shipment page
  in a row fails the poll (throttling, or an outage), unless it is a non-429/503
  failure of a page that already failed before: a page Amazon no longer serves
  (an archived order's 404) must not fail every poll. The orders list itself
  always fails the poll. A failed shipment counts as tried for
  `listing_complete`, so one page Amazon keeps refusing does not hold back
  `registered` for good. The refused path (no query) is logged at debug.
- **Fan-out is capped** (`MAX_TRACK_LOADS` shipments that load a page per
  cycle, stalest first; a delivered Business card loads none, so it is never
  counted and never waits;
  a delivered shipment is cached once it has a delivery date, or from the day
  after it first read as delivered without one). Delivered longer ago than
  `DELIVERED_LOOKBACK_DAYS`, a shipment is followed only within the
  **delivered reach**, which the retention option sets (`set_delivered_reach`):
  the newest N delivered shipments listed, or N days with the lookback as
  floor. Without it a restart left the delivered list empty whatever the
  option said. That backfill sorts behind every other shipment in the fan-out,
  and the first refresh skips it (`backfill=False`, `backfill_pending`): it
  holds up setup, and backfilling 10 shipments took 25 s on a real account.
  `async_catch_up` runs it in the background once Home Assistant has started
  (or straight after setup on a reload). The cache (`client._final`) is
  persisted in the Business-lines store (key `final`, #95): re-reading every
  delivered shipment after a restart made the first refresh hold up Home
  Assistant's start for ~37 s on a busy account. It keeps listed shipments,
  and unlisted ones still within the reach (the walk stops once a page needs
  no reading, so an older delivery's page is not loaded any more); it is never
  pruned by an empty list. The last read of every shipment still on its way
  is persisted too (key `moving`, with its read time, #95): the first refresh
  shows those restored records and leaves their pages, and the photo
  re-reads, to `async_catch_up` (`starting=True`, `catch_up_pending`). Only the
  sign-in, the orders list and shipments new since the last run hold up the
  start; a new one is read at once, since a stand-in barcode would become a
  tracking id a minute later and replace its entity. Events stay safe: the
  first refresh fires none, and the catch-up compares against the restored
  state, so a parcel delivered while Home Assistant was off fires
  `delivered` once it has started. The **idle tier**
  (`IDLE_INTERVAL_MINUTES`) is a local divergence from the suite's tiers
  because every poll costs several requests. So is the **due-today hot
  tier** (#90): an `in_transit` or `out_for_delivery` parcel whose window lies
  entirely on today keeps the account hot from 06:00, whatever the hour of the
  window. Amazon's vans leave hours early and deliver ahead of the window; a
  shipment that went out and arrived within one mid-tier interval was never
  seen out for delivery. A span of days is not due today; `problem`,
  `returning` and `registered` never are.
- **Barcode** is the tracking id. A shipment without a tracking page is keyed
  on a stand-in from its order and line (flagged in `raw["barcode_source"]`),
  which changes to the tracking id if one appears later. That change is a
  rename, not a new parcel: the coordinator carries the stand-in's last state
  over (keyed on order, shipment and package, and on the order line id,
  because a line gains its shipment id only once it ships), so `registered` does not fire
  twice. The user's `update_contents` text moves with it (the hand-off takes
  it along), but only within one run: the stand-in mapping is not stored. After a restart the capped fan-out needs a few polls to read every
  shipment again; until `client.listing_complete`, a barcode that turns up
  counts as already known, so a busy account is not flooded with `registered`.
  Two shipments that come back with the same tracking id are one parcel
  (#54, amazon.de): the first listed keeps its record and gains the other's
  items and line ids, so one code never yields two entities.
  A tracking link takes either form, `ship-track?` or `progress-tracker/package?`
  (never a sub-path such as the delivery survey): amazon.nl's order details
  link a delivered shipment's tracking page only in the second, so its
  delivered parcels lost their tracking id, carrier and timeline. A cached
  delivered shipment read without any tracking page is read once more after
  a restart, which picks such a link up.
  An order line's page of an order with several shipments links each one's
  tracking page (#61, amazon.com): the link whose `shipmentId` is the line's
  own wins, a link naming no shipment is taken only when none does, and a
  line not yet dispatched never takes a link naming a shipment. Nor, once
  another line of its order has shipped, a link naming only the item
  (`itemId`, no `shipmentId`, #65, amazon.com): Amazon's page for it shows the
  shipped package's tracking id. An order with no shipped line still follows
  that link. Taking the
  first link gave every line of the order the first shipment's tracking id,
  which the merge above then folded into one parcel. A remembered tracking
  page that fails either rule is ignored the same way, since paths
  stored before the fix may be wrong.
  A delivered line's page may link no tracking page (amazon.de), so the client
  remembers each shipment's tracking page from its in-flight reads (keyed on
  order, shipment and package) and follows it once delivered; without it the
  parcel fell back to the stand-in, lost its tracking id, its photo and the
  `delivered` event. The memory is persisted next to the Business lines (same
  store, key `track_paths`), pruned to listed shipments, never by an empty list.
- **Status resolution:** milestone, else the tracking page's `shortStatus`
  (language-independent; an unmapped value warns once like a milestone), else
  newest mappable timeline event, else order-line text (`account/locales/`), else `unknown` + one warning. A line
  with no tracking page and no recognised text is `unknown`, never `registered`,
  and is kept out of the incoming list (`coordinator.unresolved`); only an
  explicitly recognised not-yet-dispatched text gives `registered`. A line
  with nothing to read at all (no status text, no tracking page) warns once
  per shipment with its order date (`raw["placed_on"]`) and item count
  instead (#93): no id or title, but enough to find the order. Cancelled,
  returned, refunded, digital (amazon.de's `Deine digitale Bestellung ist
  bereit`, #112) and in-store (amazon.com's `Purchased at Whole Foods Market`,
  #124) lines are skipped at parse time. A shipment whose seller is
  digital-only (`_DIGITAL_SELLERS` in `account/pages.py`: `Audible`, #120,
  an amazon.de audiobook pre-order that reads `vorbestellt` and so looked
  like a parcel) is dropped once its order page is read and never loaded
  again in that run (`client._digital`); a restored record with that seller
  is dropped too. Only sellers a real order has shown. The vocabulary has a
  confirmed table (English, plus the Dutch seen on amazon.com.be and amazon.nl, including the
  `retourzending gestart`/`voltooid` return lines, #94, and `geannuleerd`, #129, the French
  seen on amazon.fr, the German delivered wording a reporter confirmed on
  amazon.de, amazon.de's `erwartet` (#88, #96) and `erstattet`, a refunded order (#99), its `vorbestellt`, a pre-order and so `registered` (#111), and amazon.es's `llega`/`llegará`, which are `in_transit` like
  `arriving` because they show before the parcel leaves the depot, and
  `entregado`, #48; amazon.it's `consegnato`, `rimborsato` and `reso completo`,
  #106, and its `reso avviato`, a started return; amazon.com's `now arriving`, a revised estimate that also
  reads `tomorrow`, `arriving now`, seen minutes before delivery and so
  `out_for_delivery`, and `amazon now delivery`, an Amazon Now order on its
  way, #62) and a separate
  plausible table (the other languages and the unseen wording, plus amazon.com's
  `your delivery is taking longer than expected`, a late parcel that is still
  `in_transit`, #83): resolving through a plausible entry logs a
  one-shot confirmation request, and an entry moves to confirmed only once a real
  line shows it. Milestones and short statuses are mapped only once a
  real page has shown them (`ORDERED`, `SHIPPED`, `OUT_FOR_DELIVERY`,
  `DELIVERED`; `ORDER_PLACED`, `IN_TRANSIT`, `OUT_FOR_DELIVERY`, `DELIVERED`,
  `PICKED_UP`, `AVAILABLE_FOR_PICKUP`): do not add names no capture has shown. An unmapped milestone
  warns once even when the timeline resolves the status (maintainer decision): that warning is
  how the milestone map grows, so don't silence it.
- **An untrackable shipment is assumed delivered** (#47, maintainer decision):
  a shipment the page flags as untrackable (`UNTRACKABLE_STATES`: still
  expected, an amazon.de letter without tracking; or past its promised day
  with short status `UNTRACKABLE`, an amazon.fr parcel never scanned, #108)
  otherwise stays `in_transit` or `unknown` for good. Its promise
  names a day ("Wahrscheinlich 14. Oktober zugestellt", "Était prévu le
  8 octobre"), read forward from the
  order date into `raw["promised_on"]`; once that day is more than
  `UNTRACKABLE_GRACE` (3 days) past, the status is `delivered` ahead of the
  milestone, and `delivered_at` is that day, never empty, because the
  `days` retention keeps an empty `delivered_at` for good. A promise naming no
  readable day warns once and the shipment stays in transit.
- **`sender` is the seller** the order page names per item
  (`data-oui-component="orderedMerchant"`, "label : seller" in any language,
  `raw["seller"]`, maintainer decision). An order shipped in parts picks the
  items whose grouping id encodes this shipment; without one, the page's only
  seller, never a guess among several. A tracking page has no seller, so a
  read that skips the order page keeps the last seller, a restored one
  included. A cached delivered
  shipment stored without the `seller` key predates this and is read once more. One stored
  without a `carrier_code` is not: the code is filled from its stored
  `carrier_header` on restore (#110), without a request. Redacted in
  diagnostics: a marketplace seller can be a private person.
- **`None` on purpose:** `weight`, `dimensions` (`pickup_point` too,
  until a real name is seen).
- **`receiver` and the ship-to address** come from the desktop tracking
  page's map card, else the mobile order details page's map card or "Ship to"
  section, else amazon.de's `shippingAddress` section (#97, desktop and mobile
  alike, one paragraph per line, town before postcode) (`receiver` =
  `raw["ship_to_name"]`, plus `ship_to_line1`, `_line2`, `_city_state_zip`,
  `_postal_code`; the postal code is read only as a trailing five-digit
  number, so a US ZIP or amazon.de's postcode, never e.g. a UK one).
  A shipment whose tracking page is missing or names nobody takes them from
  the order line's page, which the poll loads anyway (amazon.nl's lands on
  the order details): older orders link no tracking page at all.
  A locker shows its own address. All of it is redacted in diagnostics.
  There is no gift flag: the only signal is a gift message the buyer may delete.
- **`pickup`** is `is_pickup(collected, status, event statuses)`: Amazon has no
  structured route flag, so it is true once the status or any timeline event
  maps to `AT_PICKUP_POINT`, or when the order line starts with a locale's
  `collected` wording (amazon.fr's `Prélevé le <date>`, an Amazon Locker parcel
  already collected, #58; it is `delivered` and gives its day like `Livré`;
  amazon.nl's `Opgehaald op <date>`, a DHL pickup point, #116, whose timeline
  reads "Beschikbaar voor ophalen" (`at_pickup_point`) and "Opgehaald door
  klant" (the delivered event, so `delivered_at` is the collection); without
  that event a `PICKED_UP` parcel had no `delivered_at` and the `days`
  retention kept it for good); `pickup_point` stays `None` until a real name is
  seen. Both pickup sensors (`en_route_to_pickup_point`, `awaiting_pickup`) are
  exposed. A parcel waiting at an Amazon pickup point is `at_pickup_point`
  (amazon.fr, #81): short status `AVAILABLE_FOR_PICKUP` and the timeline's
  "Livré au point de collecte Amazon", though its order line already reads
  `Livré : <date>`. Such a parcel is never cached as final and keeps being read
  past the delivered lookback while its last record says so, so the collection
  (`PICKED_UP`, mapped delivered) is seen. Pending: a pickup point's name, and
  any milestone or other storefront's wording.
- **Window:** `planned_window` (Home Assistant's zone) and `planned_for_status` in
  `account/parcels.py` keep the predicted window and empty it once delivered;
  `next_delivery` skips a parcel whose window has ended.
- **Delivery window** only when the tracking page predicts one: the times come
  from the promise text, the day from the day word it carries (`today`,
  `tomorrow`, a weekday: the next such day, today included; the first
  today, weekday or tomorrow word of any language in the text decides, after
  the per-language `window_day` patterns; Spanish `la mañana` is the morning,
  not tomorrow), else **today** (maintainer decision, #77). Amazon's countdown
  to its predicted end is not read: that end can fall well inside the
  announced window. So a day word a
  language has no word for (`upcoming_weekdays`, `tomorrow`) is silently read
  as today: add the word. The fr, es, it, pl and sv weekdays and the fr, it,
  pl, sv "tomorrow" are plain vocabulary, not yet seen on a real Amazon line. Times that cannot be read (a reversed window,
  or two times joined in an unknown way) warn once with the promise text, digits unmasked (maintainer decision).
  Never on a delivered parcel. amazon.de's
  promise reads "Zustellung heute 17h - 19h" (#24), so the `17h`/`17h30` shape
  is read too, as are bare 12-hour hours (`3 pm - 6 pm`, #39), and amazon.fr's
  "Arrive aujourd’hui 13:15 - 17:15" (#77). Day words: `Ankunft`/`Zustellung` +
  `heute`/`morgen`/a weekday, `[Now] arriving` + `today`/`tomorrow`, amazon.fr's
  `Arrive aujourd’hui`, or amazon.nl's
  `Bezorging op <weekday>` (times joined by `en`: `tussen 18h en 22h`),
  rescheduled `Bezorging nu op <weekday>` and `Bezorging` + `vandaag`/`morgen`, in the page's zone.
  Fallback: an order line naming only a day (`Arriving tomorrow`, `today`,
  `Arriving Oct 27`, `Oct 27-29`, `Oct 30-Nov 2`, day first as amazon.de
  writes in English, `Arriving 20 November`, `3-5 November`,
  `20 November - 18 December`, and `Arriving Wednesday` for the next such
  weekday, today included (#40); amazon.de's
  `Zustellung: <Wochentag>` (#27, colon optional) for the next such weekday,
  today included, `Ankunft`/`Zustellung` + `heute`/`morgen`, and
  `Zustellung: 20. Oktober` or `Zustellung: 20. Oktober - 21. Oktober`, and
  `Erwartet 10. Dezember–11. Dezember` (#96; `Erwartet bis <Wochentag>` is
  `in_transit` but gives no day: "by", not "on");
  amazon.es's `Llega hoy`/`Llega mañana` and `Llegará el 27 de noviembre`,
  a weekday ahead of the day allowed (#48: the reporter described its shape,
  not a verbatim line); amazon.nl's `Wordt bezorgd tussen 3 december en
  5 december` (#72, both months always written);
  matched whole so a timed line never qualifies) gives a
  whole-day window, 00:00 to 23:59:59 in the page's zone, else the HA zone
  `read_at` carries; the calendar shows it as an all-day event (#43). The timed window wins when both exist. A timed order
  line (`Arriving today 6 pm – 10 pm`, #40) gives its times only when the
  tracking page carries no promise of its own; otherwise, or when
  the times are unreadable, it gives the day its `window_day` word names.
  An overnight window (`Arriving overnight 1 AM – 6 AM`, amazon.com, #62,
  in the order line and the promise alike) is the next
  one whose end is still ahead of the read, so a window read at 07:00 is the
  coming night's; it starts the evening before when it spans midnight. The
  order line's overnight times follow the same promise rule as any timed
  line. `Arriving now` (#62) is today.
  An order line starting with a locale's `arrival_leads` (English
  `arriving`, Spanish `llega`, which also catches `llegará`) that gives no
  day warns once, masked. Only the wording a
  real line has shown: `am <date>` is deliberately not read, and no other
  language is. The two
  weekday fields are separate on purpose — `upcoming_weekdays` names days
  ahead, `past_weekdays` the past weekday a delivered line can carry. No structured date exists to prefer: an in-flight tracking page's promise
  carries the same text as the order line ("Arriving tomorrow", seen
  2026-10-25).
- **Delivered day** from the order line's date, else from a relative word
  (today, yesterday, a French weekday within the past week). A day with no
  delivered event is midnight in Home Assistant's zone, never UTC, unless the
  line names its time (`Delivered on November 25 at 9:02 PM`, amazon.com, #62:
  `raw["delivered_time"]`, read in the same zone). A delivered text
  longer than the bare status word that gives no day warns once, so the
  wording can be added, except a locale's `undated_delivered` shape
  (amazon.com's Amazon Now `Delivered in 12 mins`, #62, and a same-day
  order's `Delivered in 2 hrs 26 mins`, #104), which names no day
  by design: the day it is first seen stands in.
- **An order line is split on its own "order placed" anchor** (English,
  French, German, and amazon.es's `Pedido realizado 18 de diciembre de 2026`,
  #119, whose "de" the placed-date pattern allows, and amazon.nl's
  `Bestelling geplaatst 30 december 2026`), else by looking for the first comma-separated segment
  that opens with a known status wording. A line that gives neither an order
  date nor a status warns once when its tracking page was read (that page's
  status otherwise hides the miss), without the line: it holds the title. amazon.de's
  "Bestellung aufgegeben [am] 2. November 2026, Zustellung: Dienstag" (#27)
  needed the German anchor *and* a plain `zustellung` prefix: without both the
  status segment came out empty, so the parcel resolved to `unknown` and was
  hidden from the incoming list altogether. The anchor rests on a reported
  label, not our own capture — treat a storefront whose label shape is
  unconfirmed the same way, since a missed anchor silently hides a parcel
  rather than logging anything useful.
- **Dates are read day-first, then month-first.** The European storefronts
  write "3 October" / "Order placed 2 October 2026"; amazon.com writes
  "November 9" / "Order placed November 8, 2026" (#32). Day-first is tried
  first on purpose: a text that reads both ways is far likelier to be the
  European shape. The same two shapes serve the order line's placed and
  delivered dates and the tracking timeline's date headers.
- **The delivery photo is an `image` entity, and its link never reaches `raw`**
  (maintainer decision, 2026-11-03, after the hacs/default review). The URL is a
  **presigned S3 link** (confirmed by the reporter, 2026-10-11): it opens without
  signing in and shows the user's front door, while anything in `raw` reaches
  attributes and recorded event payloads. So the client keeps the link to itself
  (`delivery_photo_url()`), not in the record, and Home Assistant serves the bytes
  behind its own authentication. `delivery_photo_entity_id` (in `extra` and
  `raw`, added by `_async_sync_photos`) is what an automation gets instead. Only Amazon's own fleet renders the card. Parse it from
  the lazy `data-src`, never `src` (a `data:` placeholder), and keep the
  `<noscript>` twin as the fallback anchor — it has no class, so it survives a
  class rename. Don't hardcode the bucket host: it is regional and only one
  storefront's has been seen. **Two tripwires:** photos are synced *before*
  `_fire_change_events`, through the platform's awaitable add, because an
  automation on the delivered event loads the image at once; don't move that to a
  coordinator listener. And the link dies about 72 h after we read the page, while
  a delivered shipment enters `client._final` and is never re-read, so the bytes
  are downloaded straight away and kept in memory (only for parcels the delivered
  list shows). The link is never stored: a persisted final shipment carries only
  a had-a-photo flag, and after a restart exactly those whose parcel the
  delivered list shows (`limit_photo_rereads`, by the retention option) are read
  once more for a fresh link. The first refresh downloads the bytes in a
  background task, not before setup returns: it fires no events, and the image
  entity fetches a missing photo itself; every later refresh still waits for them.
  A photo object is kept while its link is the same, and one lock per photo
  serialises the downloads, so the hand-off right after start waits for the
  background download instead of starting a second one. A 4xx from the photo
  host marks the link expired: it is not tried again until a re-read brings a
  new link. A card that
  appears only after the parcel went final is never seen, a restart included
  (only a shipment that already had one is read again): no capture has shown
  that lag, so a shipment isn't held back for it.
- **A tracking page without a usable zone** (none, or a name that does not
  resolve) dates its timeline and predicted window in Home Assistant's zone:
  naive timestamps break the contract and were read as UTC.
- **The timeline is in the account's language.** A locale's `events` holds only wording
  a real account has shown (English, plus Dutch, German, French and Italian
  from their storefronts); wording another maintained integration reads from
  its users' accounts counts as shown (maintainer decision) — unlike
  the order-line status, it has no plausible tier, because a wrong guess here silently
  mis-states history. Messages are matched after stripping trailing `.`/`!`: Amazon
  ends some and not others. Status resolution is unaffected either way (the
  milestone and `shortStatus` are language-independent and answer first), so an
  unmapped language costs history quality and log noise, not correctness.
- **`raw` carries the whole shipment record**; privacy is the diagnostics
  redaction's job only. It has exactly one documented exception to the suite's
  "`raw` is never trimmed" rule: `_STATE_DROP` in `account/pages.py` drops the
  map-provider key Amazon embeds beside the delivery state, matched in any
  case (amazon.com writes `hereMapsAPIKey`, #32). It is a
  third-party credential rather than anything about the parcel, so it is
  dropped where the record is read instead of being carried into every
  parcel's attributes. Add nothing else to that set.
- **`extra` is an allowlist** next to `raw`, which stays unchanged until a later
  major version removes it. `account/extra_fields.py` places every field of the
  shipment record, `page_state` included, in `EXTRA_FIELDS` or
  `WITHHELD_FIELDS`. A field about the parcel or its delivery is published,
  unless it is personal, a secret, only of use to the carrier, or already in a
  contract field. Codes that open or sign in to something, links that open
  without signing in and live coordinates never are. A field other carriers have
  too gets the shared name; one only this carrier has keeps its own in
  snake_case. Empty fields are left out. There is no unknown-field warning as in
  the other carriers: `build_record` makes the record, so a new field in it is
  ours to place (a test checks that), and little in `page_state` is about the parcel. The rules and the shared
  names are in
  [`EXTRA_FIELDS.md`](https://github.com/ha-parcel-integrations/.github/blob/main/EXTRA_FIELDS.md).
- **`raw_usage.py` is temporary**: a repair issue for automations and scripts
  that seem to read `raw`. It searches their text, so it can miss one or name
  one too many. It only runs once Home Assistant has started, and the issue is
  cleared when the last entry is *removed*, not unloaded: deleting an issue also
  forgets that the user ignored it. Remove it together with `raw`.
- **Keep `docs/api-fields.md` current, in the same commit**, when Amazon's pages
  give a field or value we did not know, a field moves between the two sets or
  gets another name, the integration starts or stops using a field, or a real
  response confirms a type. A test compares the field names, the `extra` names
  and the headings. It does not notice a stale *Type*, *Used by* or *Why*, so
  check those yourself.
- **An order line may link straight to its tracking page** (amazon.fr does
  for in-flight lines): it is then read as the tracking page, one request
  instead of two. Only the tracking page's own path counts, never a sub-path
  under it: a delivered line's page links a delivery-feedback survey there
  ahead of the real tracking link, so the tracking-link pattern stays narrow.
  A remembered tracking page whose link names the line's own shipment id is
  loaded straight away, without the order line's page: that page would link
  the same one. A remembered link naming no shipment still goes through it.
- **amazon.com sends the iPhone user agent from the tracking page to the
  order details** (#63, confirmed by the reporter's page source, 2026-11-29):
  that page has no page state and no timeline we read, which is what #32
  saw. A tracking page that lands on `/your-orders/order-details` is loaded
  once more with `DESKTOP_USER_AGENT`, and the client then asks for tracking
  pages that way for the rest of its life; other storefronts never land
  there and keep the mobile one. Whether Amazon takes our cookies with the
  desktop agent is unconfirmed, so a refusal of that retry never raises
  reauth: the mobile page stands, the client stops trying until a restart,
  and it warns once. The order details' own delivery-photo component is read
  as a photo region too, so the photo comes either way.
- **Amazon Business** (seen on amazon.fr): the orders page is an empty shell
  and the list comes from a separate call whose parameters and anti-forgery
  token the shell carries; the client switches to it only when the shell
  says Business and the page has no consumer tile, so other accounts are
  untouched. It asks for **every** order of the last three months (any
  buyer, any payer, any organisation; maintainer decision, so parcels the
  organisation pays for are not missed), never the page's own fallback,
  which is the narrowest option. It reads page after page, as the page does
  on scroll, until one comes back with no card, capped at
  `MAX_BUSINESS_PAGES` with a one-shot warning: pages vary in size, and the
  list is sorted by order date, so a parcel still on its way can sit past
  the first page. A rejected token gets one fresh shell,
  then reads as an auth error. An empty list warns once: a malformed call
  returns the same empty list as an account without orders. So do a card
  with no order and fewer readable cards than the list says it rendered,
  since either silently drops a parcel. In-flight cards
  link to the tracking page; a delivered card links to an order page with no
  tracking and is never followed, so the client remembers each line's
  shipment and tracking link (keyed on order and title) to keep the same
  parcel when its card turns delivered. That memory is persisted per entry
  (a `Store`, removed with the entry) so a restart does not change the
  barcode, and an empty list never prunes it. A delivered card it never saw in
  flight is keyed on its order and a digest of its title, never on its place
  in the list.
- **No outgoing parcels:** the account only lists what the user ordered.
- **Wording lives in `account/locales/`, one file per language** (`en.py`,
  `nl.py`, `de.py`, …), as pure data on the `Locale` shape in `base.py`, so a
  native speaker can check or extend one file. `locales/__init__.py` merges
  them, and **every language is always tried**: the language follows the
  account's setting, not the storefront (amazon.de can be set to English,
  amazon.com.be serves Dutch and French). Never pick a locale per entry. Only
  grammar the generic parser can't express (the arrival and window-day shapes)
  is a regular expression in the language file; everything else is a word
  list. `tests/account/test_locales.py` fails when two languages read the same
  word differently.
- **Not built:** browser automation, IMAP parsing, order-level sensors,
  alexapy as a requirement, and a separate `ha-amazon-logistics` repo (Amazon
  Logistics has no tracking outside the signed-in account, so it would be an
  empty shell fed by this integration; its parcels stay here as
  `carrier: "Amazon"`).

## Hand-off to carrier integrations

This integration is a **shop**, not a carrier: it lists what was ordered and
hands each parcel to the suite integration of the courier that delivers it,
which exposes more (delivery window, pickup point, full history).

- **One option, on by default:** "hand off parcels to carrier integrations",
  a section in the options form and the last step of the config flow (shown
  pre-ticked, with one line on why). Turning it off forgets what this entry
  handed off and shows those parcels here again; it untracks nothing.
- **Mapping is a fixed table** from Amazon `carrier_code` to HA domain
  (`DHL_CONNECT -> dhl`, `COLIS_PRIVE_BELU -> colis_prive`,
  `DRAGONFLY -> dragonfly`, `BPOST -> bpost`, `USPS -> usps`, #66,
  `LA_POSTE -> laposte`, #74, `EQUICK -> equick`, #89,
  `POSTE_ITALIANE -> poste_italiane`, #110, `YUNEXPRESS -> yunexpress`,
  #29), looked up in lower case
  because Amazon's casing of a code varies. `_CARRIER_NAMES` is keyed the
  same way and gives the carrier's own spelling (`bpost`, not the title-case
  fallback `Bpost`), so the aggregator's dedupe matches. DHL goes to `dhl`, never `dhl_nl` (no
  `track_parcel` there). `DPDDE` (DPD Germany, #41) is named `DPD` and
  handed off to `dpd` (maintainer decision, 2026-12-19): `dpd.track_parcel`
  adds a code to a DPD Germany account too, confirmed there on a live DPD-DE
  parcel, not yet via Amazon. Without such an account the call is refused and
  the parcel stays here; `dpd` raises no Repair issue either way.
  amazon.nl's and amazon.fr's plain `DPD` (#72, #73) is named `DPD` as well
  and **is** in the table (`DPD -> dpd`, maintainer decision, 2026-11-30):
  `dpd.track_parcel` adds it to a myDPD account on DPD's general transport,
  which covers NL and FR; confirmed on one DPD-NL parcel, not yet via Amazon.
  A user whose only DPD entry is PL or AT gets the refusal path (one
  warning, the parcel stays here). On amazon.ca, a tracking page names the courier
  plainly as `Intelcom` rather than by an Amazon code; `account/pages.py`'s
  `_CARRIER_ALIASES` folds it into `DRAGONFLY` before it reaches this table,
  since Intelcom is Dragonfly Shipping's Canadian brand and `ha-dragonfly`'s
  single hub already resolves to whichever country backend its one
  config entry was set up for. On amazon.fr only, a tracking page naming no courier
  (no header, or the generic one) whose id has the Colissimo shape is shown
  as La Poste (`carrier_code: "LA_POSTE"`, not an Amazon code;
  `raw["carrier_guessed"]`, one-shot warning). Never guess on another
  storefront or over a header we could not read, and **never hand off a
  guess** (maintainer decision): a wrong one would hide the parcel here and
  strand it at the carrier. Lift that only once a real hand-off confirms it.
  amazon.fr's header `Expédié avec La Poste` (#74) names it plainly: the
  multi-word names in `_CARRIER_ALIASES` are matched whole (the header regex
  otherwise stops at the first word, which gave `La`), it folds into the same
  `LA_POSTE`, is not a guess, and is handed off to `laposte`. amazon.fr's
  `Expédié avec COLIS PRIVE` (capitals, unaccented; it read as `COLIS`)
  folds the same way into `COLIS_PRIVE_BELU`, so it reaches `colis_prive`
  through the existing row. Its id is the 12-digit parcel number followed by
  the delivery postcode, while `colis_prive` appends a hub's postcode itself
  (so the id as-is came back "not found"); a 16- or 17-digit id is handed off
  as `tracking_code` (12 digits) + `postal_code` (4 or 5 digits).
  amazon.com.be writes a Belgian id as `<12 digits>B<4-digit postcode>`
  (#118, real parcel): the `B` is dropped and names `country: be` on any
  storefront; sent whole, the postcode reached Colis Privé twice. A 5-digit
  postcode adds `country: fr`; a 4-digit one is Belgian or Luxembourgish and
  adds `country: be` only on amazon.com.be (the parcel's `raw["domain"]`),
  else no country, so a single hub still takes it and several refuse it.
  The bare 4-digit shape rests on the carrier's API, not yet on an Amazon page.
  Without a Colis Privé hub for that postcode the call is refused and the
  parcel stays here.
- **Named, not handed off:** `DEUTSCHE_POST` (#89, amazon.de) is letter mail
  without a tracking id.
- **`POSTE_ITALIANE -> poste_italiane`** (#110, maintainer decision): not an
  Amazon code but our alias for amazon.it's header `Consegna con Poste
  Italiane`, matched whole like `La Poste`. Handed off before a real parcel has
  shown that Amazon's tracking id is the code Poste Italiane knows;
  `poste_italiane` accepts any code, so a wrong one reads as not found there.
- **`YunExpress -> yunexpress`** (#29, amazon.ca): Amazon names it plainly, so
  it is no guess and needs no alias. Handed off before a real Amazon parcel has
  shown that its tracking id is the code YunExpress knows; `yunexpress` accepts
  any code, so a wrong one reads as not found there.
- **Airmee is named, never handed off** (#126, amazon.se): `airmee` looks a
  parcel up by the token in its tracking link, while Amazon gives Airmee's
  shipment id. Its `track_parcel` accepts any code, so a hand-off would hide
  the parcel here and leave it not found there.
- **Royal Mail is named, never handed off** (#85, amazon.co.uk): looking a code
  up at Royal Mail sits behind a captcha, so no integration can take one. Its
  code is `Royal`, the first word of the header "Delivery By Royal Mail"; it is
  named as such, without an alias, so stored records read right too.
- **`Equick -> equick`** (#89, amazon.de, maintainer decision): handed off
  before a real Amazon parcel has shown that its tracking id is the code
  Equick knows. If Equick keeps reading such a code as not found, that is the
  first thing to check.
- **Hand off only when `hass.services.has_service(domain, "track_parcel")`**,
  and only after `EVENT_HOMEASSISTANT_STARTED`: during startup the carrier may
  not have registered its service yet, which would read as "not installed".
- **Never handed off:** `carrier: "Amazon"` (Amazon Logistics; amazon.es's
  headers `Enviado con Amazon` (#48) and `Entrega de Amazon` (#119) read as it, as do amazon.com's
  `Delivery facilitated by Amazon` and `Shipped with Amazon`, #62) and any parcel
  without a real tracking id (`raw["barcode_source"]` stand-in).
- **The shop always falls back to showing the parcel itself.** A parcel only
  disappears from this integration once the carrier accepted it. Nothing is
  ever lost.
- **Never untracked at the carrier** (maintainer decision): a parcel is only
  handed off once it has a real tracking id, so it physically exists at the
  carrier, which is from then on the authority on it (returns included) and
  cleans it up through its own retention. Inferring "cancelled" from a code
  leaving the order list is wrong here: after a restart the capped fan-out
  lists only part of the shipments, which would untrack and re-hand parcels.
- **One exception: a relabelled package.** When this poll's order list still
  shows the very package a code was handed off for (same order, shipment and
  package id, `_shipment_key`) under a *different real* tracking id, the
  seller has relabelled it (seen on amazon.de, 2026-12-16: a marketplace
  parcel moved from SunYou to Topyou). The old code is then untracked at its
  carrier (`untrack_parcel`, best effort, a refusal or a missing service is
  one warning) and forgotten here, and the new code is handled like any
  other. This rests on positive evidence in the list just read, never on a
  code's absence, so the reason above does not apply: a package the capped
  fan-out did not read is not looked at. A stand-in barcode is no evidence,
  and hand-offs stored before the package key was remembered are left alone.
  Whether Amazon keeps the shipment id across a relabel is not yet confirmed
  on a real parcel; if it does not, nothing happens.
- **`contents` goes with the hand-off** (the item titles, or the user's own
  `update_contents` value), left out when empty: the parcel is hidden here
  from then on. Every carrier in `HAND_OFF_CARRIERS` must take `contents` on
  `track_parcel`, or the call is refused and the parcel stays here. A later
  `update_contents` here is not pushed on: the carrier is the authority.
- **Handed-off codes are remembered** per entry (code -> domain + hand-off
  time + the package's order/shipment/package key when Amazon names it), so
  the service is not called every poll and the parcel stays hidden here. A
  code is forgotten only when it is missing from the order list
  **and** was handed off more than `FORGET_AFTER` (30 days) ago.
- **Carrier in the table but not set up:** one Repair issue **per carrier
  domain** (not per parcel, not per entry), linking to that carrier's page on
  the docs site; not fixable, ignorable. It is deleted when the carrier's
  service appears, or with the last Amazon entry, never when the parcels
  needing it go away (that would re-nag a user who ignored it).
- **Hand-off without a Repair issue:** `HAND_OFF_WITHOUT_ISSUE` (`usps`,
  `dpd`, maintainer decisions) is handed off when its `track_parcel` exists but
  never raises the issue: `usps` registers it only with an API Tracking entry
  (an API key), so an amazon.com user without one, or with Informed Delivery
  only, would otherwise be nagged; `dpd` adds a code only to a myDPD account,
  which most Amazon customers don't have.
- **Covered by an account-based sibling:** `HAND_OFF_COVERED_BY` (`dhl` ->
  `dhl_nl`, `bpost` -> `bpost`) means a set-up `dhl_nl` entry stops the `dhl`
  Repair issue (and clears a raised one). A bpost account shares the `bpost`
  domain but only a postal-code hub registers `track_parcel`, so any bpost
  entry covers it. The parcel is still shown here, not handed off; the
  aggregator de-duplicates.
- **Carrier in the suite without `track_parcel`** (account-based: PostNL,
  …): no hand-off, no Repair issue. The carrier account already shows the
  parcel; de-duplication is the aggregator's job (carrier record wins over the
  shop record).
- **Carrier not in the suite:** shown here, no Repair issue. Unknown
  `carrier_code` keeps its existing one-shot warning.
- **Service call fails** (`ServiceValidationError`, e.g. invalid code or more
  than one hub): one WARNING per code saying to add it by hand, fall back to
  showing it here, retry only after a reload.
- **Implementation notes.** Delivered parcels are never handed off. Hand-off failures
  catch `HomeAssistantError`, not just `ServiceValidationError`, and
  `vol.Invalid`: an older carrier release whose schema refuses a field raises
  that, and it would otherwise fail every poll. The Repair
  issue is never raised while the option is off, and turning the option off
  clears every carrier issue: the issue itself offers that as the way out. The gate is
  `hass.state is CoreState.running`, not `hass.is_running` (true while still
  starting). The options and config-flow strings carry the option; the docs-site
  slug lives in `HAND_OFF_CARRIERS` and reaches the issue as a placeholder.
- **Attribution:** `account/auth.py` is adapted from alexapy (Apache-2.0). Keep
  its docstring, `NOTICE`, `LICENSE-Apache-2.0` and the README Credits in step,
  and credit alexapy in any commit that touches that code. The docs-site
  carrier entry still owes the same credit. Watch alexapy releases for
  protocol fixes.

## Options and reloads

One sectioned options form (delivered retention, history, hand-off, live
tracking). The flow is an
`OptionsFlowWithReload` and registers **no** update listener (the two may not be
combined). Don't call `async_schedule_reload` from the submit instead: that
reload starts before the new options are saved, so anything built from
`entry.options` at setup (the hand-off switch) keeps the old value.

## Dynamic polling

There is no user-facing polling interval, by suite convention.
`coordinator.py`'s `_hottest_tier_minutes` / `_next_update_interval` recompute
`update_interval` after every refresh: quiet window 00:00-06:00 with two
anchors, *hot* (15 min), *mid* (45 min) for anything else in flight, a
per-install stagger, and `UpdateFailed` with `retry_after` on 429/503. The account
never fully stops polling, since polling is also how a new shipment is discovered.

Local divergences from the suite's tiers:

- **Idle** tier when nothing is in flight.
- **Due-today hot tier** (#90, maintainer decision): an `in_transit` or
  `out_for_delivery` parcel whose whole window lies on today (Home Assistant's
  local day) keeps the account hot from 06:00, whatever the hour of the window,
  because Amazon's vans leave hours before it and often deliver ahead of it. A
  span of days, a parcel due tomorrow or overdue, and `registered`, `problem`
  and `returning` never count. An `out_for_delivery` parcel on another day is
  hot only within `HOT_LOOKAHEAD_HOURS` of `planned_from`, as in the suite. The
  cost is about two more account polls an hour on a delivery day, and every poll
  loads several pages.

## Module layout

| File | Carrier-specific? |
|---|---|
| `account/` (the one source: `auth.py` sign-in, `client.py` request fan-out, `pages.py` response reading, `extra_fields.py` published and withheld fields, `locales/` Amazon's wording per language, `parcels.py` status map + `normalize_parcel`, `coordinator.py`, `live.py` opt-in live map, `errors.py`) | **yes** |
| `const.py` (domain, URLs, `ParcelStatus`, option keys) | partly (URLs) |
| `config_flow.py` | partly (country picker and sign-in link) |
| `sensor.py` / `button.py` / `calendar.py` / `device_trigger.py` | no |
| `device_tracker.py` (the driver on the live map, only with live tracking on) | yes |
| `handoff.py` (hand-off to carrier integrations: service calls, remembered codes in a per-entry `Store`, Repair issues; the carrier table is `HAND_OFF_CARRIERS` in `const.py`, the coordinator runs it in `_async_publish` and re-runs it on `EVENT_HOMEASSISTANT_STARTED`) | partly (the table) |
| `device.py` (shared device-info helper) | no |
| `diagnostics.py` | partly (`TO_REDACT`, `TO_REDACT_EXTRA`) |
| `raw_usage.py` (repair issue for automations and scripts that read `raw`; goes with `raw`) | no |

`parcels.py` is deliberately free of I/O and HA objects so the per-carrier part
stays unit-testable without Home Assistant. Config: `ConfigEntry.runtime_data`
(typed, no `hass.data`), `PARALLEL_UPDATES = 0`, coordinator takes
`config_entry=entry`. `aiohttp.ClientError` is not caught around the update (the coordinator wraps it). Entities: `has_entity_name` + `translation_key`,
`icons.json`, translated units, `_attr_attribution`, `_unrecorded_attributes` on
anything with a parcel list, `raw` or `extra`. Over-redact diagnostics — they get pasted
into public issues.

## Next expected update diagnostic

`next_update` (diagnostic timestamp) is last successful poll + the coordinator's
current interval; the consumer contract lives in `docs/polling-diagnostics.md`.
`poll_paused` is true only when polling is disabled or there is no interval: the
quiet window is not a pause. It is an estimate (stagger, backoff), never proof of
a successful retrieval.

## Running tests

```
python -m pytest tests/ --cov=custom_components.amazon_orders
```

Coverage must stay **above 95%** (silver `test-coverage` rule). Run before
committing. A code change updates the README + this file + `docs/` in the same
commit; the API reference lives in your own private research notes, never in
this repo.

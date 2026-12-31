# API fields

> The `extra` attribute is not in the integration yet. This list shows what it
> will hold.

Every field we know of in the carrier's tracking response, what the integration
uses it for, and whether it is in a parcel's `extra` attribute.

`extra` holds useful details that have no attribute of their own, as the carrier
sends them unless the table says otherwise. A field the carrier leaves empty is
not there. The other fields are left out because the parcel's own attributes
already carry them, because they are personal or secret, or because they only
matter to the carrier itself.

A field the carrier adds later is left out too, and its name is logged once per
restart so it can be given a place here. Missing a field? Open an issue and say
what you want to use it for.

A type is *not confirmed* until we have seen the field in a real response.

The carrier sends web pages, not one data record. The integration reads
the order list, the order page and the tracking page and builds one record
per shipment. The names below are the names in that record. Only
`page_state` and its contents are the carrier's own names.

## Top level

| Field | Type | In `extra` as | Used by the integration for | Why |
|---|---|---|---|---|
| `domain` | string, such as `amazon.nl` | no | `url` | The shop site the order was read from |
| `order_id` | string | `order_number` | – | Order number |
| `shipment_id` | string | no | `barcode` | Personal: an identifier of the order |
| `package_id` | string | no | `barcode` | Only tells the packages of one shipment apart |
| `line_item_ids` | list of strings | no | – | Personal: identifiers of the order lines |
| `barcode_source` | string: `tracking_id`, `shipment_key` | no | – | Tells whether the barcode is a real tracking code |
| `tracking_id` | string | no | `barcode` | Already in `barcode` |
| `carrier_code` | string, such as `DHL_CONNECT` or `DRAGONFLY` | `carrier_code` | – | The code for who delivers the parcel |
| `carrier_guessed` | boolean | no | – | Only tells that the carrier was guessed from the tracking code |
| `carrier_header` | string, such as `Levering door Amazon` | no | – | The text the carrier code is read from |
| `delivery_photo_entity_id` | string, an image entity id | `delivery_photo_entity_id` | – | The image entity that holds the delivery photo |
| `order_status` | string, text in the account's language | no | `raw_status`, `status`, `pickup`, `delivered_at`, `planned_from`, `planned_to` | Already in `raw_status` |
| `order_status_note` | string | `delivery_note` | – | Where the parcel was left |
| `placed_on` | string, such as `2026-10-03` | `placed_on` | – | The day you placed the order |
| `delivered_on` | string, such as `2026-11-29` | no | `delivered_at` | Already in `delivered_at` |
| `delivered_time` | not confirmed | no | `delivered_at` | Already in `delivered_at` |
| `milestone` | string: `ORDERED`, `SHIPPED`, `OUT_FOR_DELIVERY`, `DELIVERED` | no | `status`, `raw_status` | Already in `status` |
| `delivery_window` | list of two ISO 8601 strings | no | `planned_from`, `planned_to` | Already in `planned_from` |
| `promised_on` | not confirmed | no | `delivered_at`, `status`, `delivered` | Only filled for a shipment the carrier cannot follow |
| `stops_away` | integer | `stops_away` | – | Stops the driver has left before this one, while the parcel is out for delivery |
| `items` | list of strings | no | `contents` | Already in `contents` |
| `pop_path` | string | no | `url` | Personal: the path holds the order number |
| `track_path` | string | no | `url` | Personal: the path holds the order number |
| `seller` | string | no | `sender` | Already in `sender` |
| `ship_to_name` | string | no | `receiver` | Personal |
| `ship_to_line1` | string | no | – | Personal |
| `ship_to_line2` | string | no | – | Personal |
| `ship_to_city_state_zip` | string | no | – | Personal |
| `ship_to_postal_code` | string | no | – | Personal |

## `events`

A list of objects: the timeline on the tracking page. `events.message` means
`message` on every entry. Turn on the parcel history option to get these as the
`history` attribute.

| Field | Type | In `extra` as | Used by the integration for | Why |
|---|---|---|---|---|
| `events.timestamp` | ISO 8601 string | no | `history`, `delivered_at` | Already in `history` |
| `events.message` | string, text in the account's language | no | `history`, `raw_status`, `status`, `pickup` | Already in `history` |
| `events.location` | string, a place name | no | – | A place name that can be the receiver's town |

## `page_state`

An object: the data embedded in the tracking page, passed on as it is, except
for the live map and a map provider key. Empty without a tracking page.

| Field | Type | In `extra` as | Used by the integration for | Why |
|---|---|---|---|---|
| `page_state.orderId` | string | no | – | Personal: the order number |
| `page_state.shipmentId` | string | no | – | Personal: an identifier of the order |
| `page_state.itemId` | not confirmed | no | – | Personal: an identifier of the order |
| `page_state.itemIds` | list, only seen empty | no | – | Personal: identifiers of the order lines |
| `page_state.customerId` | string | no | – | Personal: the account id |
| `page_state.themeParameters` | string | no | – | Personal: holds the order and shipment numbers |
| `page_state.signInRedirectUrl` | string | no | – | Personal: the link holds the order and shipment numbers |
| `page_state.trackingId` | string | no | `barcode` | Already in `barcode` |
| `page_state.packageIndex` | string, such as `0` | no | – | No known use outside the carrier |
| `page_state.shortStatus` | string, such as `IN_TRANSIT`, `OUT_FOR_DELIVERY`, `PICKED_UP` or `UNTRACKABLE` | no | `status` | Already in `status` |
| `page_state.timezone` | string, such as `Europe/Paris` | no | `planned_from`, `planned_to`, `history` | Already in `planned_from` |
| `page_state.exceptionStateIdentifier` | string, such as `NOT_APPLICABLE` or `UNTRACKABLE_POST_PROMISED_DELIVERY_DATE` | no | `status`, `delivered_at` | Already in `status` |
| `page_state.healthyStateIdentifier` | string, such as `NOT_APPLICABLE` | no | – | No known use outside the carrier |
| `page_state.timeUntilPredictedDeliveryWindowEnd` | integer | no | – | A countdown whose unit and meaning are not settled |
| `page_state.distanceFromDeliveryCutoffTime` | integer | no | – | No known use outside the carrier |
| `page_state.isLexicalExceptionMessagePresent` | boolean | no | – | No known use outside the carrier |
| `page_state.isMfn` | boolean | no | – | No known use outside the carrier |
| `page_state.isApp` | boolean | no | – | No known use outside the carrier |
| `page_state.deviceType` | string, such as `mobile` | no | – | No known use outside the carrier |
| `page_state.locale` | string, such as `nl_NL` | no | – | No known use outside the carrier |
| `page_state.marketplaceId` | string | no | – | No known use outside the carrier |
| `page_state.realm` | string, such as `GBAmazon` | no | – | No known use outside the carrier |
| `page_state.visitTrigger` | string, such as `NOTIFICATIONS` | no | – | No known use outside the carrier |
| `page_state.cpsData` | object, only seen empty | no | – | No known use outside the carrier |
| `page_state.keepSecondaryUntouched` | boolean | no | – | No known use outside the carrier |
| `page_state.primeDayCheer` | boolean | no | – | No known use outside the carrier |
| `page_state.bfcmCheer` | boolean | no | – | No known use outside the carrier |
| `page_state.holidayCheer` | boolean | no | – | A seasonal flag of the page; others like it come and go |

## `page_state.promise`

An object: the delivery promise shown on the tracking page.

| Field | Type | In `extra` as | Used by the integration for | Why |
|---|---|---|---|---|
| `page_state.promise.promiseMessage` | string, text in the account's language | no | `planned_from`, `planned_to` | Already in `planned_from` |
| `page_state.promise.secondaryPromiseIdentifier` | string, such as `NONE` | no | – | No known use outside the carrier |
| `page_state.promise.pdwHelpIconMessage` | string | no | – | No known use outside the carrier |

## `page_state.progressTracker`

An object: the progress bar of the tracking page.

| Field | Type | In `extra` as | Used by the integration for | Why |
|---|---|---|---|---|
| `page_state.progressTracker.lastReachedMilestone` | string, such as `SHIPPED` | no | `status` | Already in `status` |
| `page_state.progressTracker.lastTransitionPercentComplete` | integer | no | – | No known use outside the carrier |
| `page_state.progressTracker.numberOfReachedMilestones` | integer | no | – | No known use outside the carrier |

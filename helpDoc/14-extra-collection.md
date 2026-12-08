# Extra Collection: using spare vehicle space

A crew has collected every stop on its trip, but the vehicle still has room.
Instead of driving to the plant half empty, the driver asks the supervisor
for nearby work. The supervisor either gives the crew stops that are waiting
on **another crew's** trip (they move across) or tells the crew to go for
weighment.

This is the opposite of [Re-Trip](12-re-trip.md): Re-Trip is for "too much
work left", extra collection is for "work done, room to spare".

> Flow charts are [Mermaid](https://mermaid.js.org/).

---

## 1. Rules at a glance

| Rule | Behaviour |
|---|---|
| Who asks | The **driver/operator** from the app, or anyone with **add** on *Extra Collection Requests* from the web form — a supervisor on a crew's behalf, or a driver using the web. A user who is crew on a trip today can only raise for their own trips. |
| When | The trip is **In Progress** and **every stop on it is done** (collected or missed). A crew with stops left must finish them or raise a Re-Trip. |
| What they send | Optional: spare capacity (kg), a note, and the phone's GPS position. |
| One at a time | At most **one Pending** request per trip. A new one can be raised after the last one is decided. |
| While Pending | The trip **stays In Progress**. The plan's supervisor is notified. |
| Who decides | The trip plan's **supervisor**, anyone with **edit** on *Extra Collection Requests* in the same company/project, or a platform superadmin. |
| Permission | Its own screen, **Schedule Operations → Extra Collection Requests**, in Staff Access Configuration: **view** shows the page, **add** shows *Raise Extra Collection Request*, **edit** allows Assign / Not assigned. Nothing is granted automatically; "Apply defaults" offers driver = view + add, supervisor = view + add + edit. |
| Which stops are offered | Stops still **pending on other open trips** (Scheduled or In Progress) of the **same day, company and project**, nearest first, within a radius (default 5 km). A bin stop the other crew is collecting at that moment (*In Progress*) is not offered. |
| "Nearby" measured from | The GPS position sent with the request; if none, the crew's **last collected stop**. If neither is known, every candidate is listed without distances. |
| Assign | The chosen stops are **added to the requesting crew's running trip** and **taken off the other crew's trip**. Both crews (and the other trip's supervisor, if different) are notified. All or nothing: if one stop was collected meanwhile, nothing moves. |
| Not assigned | Nothing moves. The crew is told: *"No nearby stops were assigned … Please proceed to the plant for weighment."* |
| No decision | After **15 minutes** (`EXTRA_COLLECTION_EXPIRY_MINUTES`) or at midnight after the trip's date, the request **expires**. The crew gets the same "proceed for weighment" message. |
| Driver ends the trip while waiting | The request is **Cancelled**. |

Statuses: **Pending → Assigned / Not Assigned / Expired / Cancelled**.

---

## 2. The flow

```mermaid
flowchart TD
    A(["Driver: all stops done,<br/>vehicle has space"]) --> B["Request extra collection<br/>(spare kg, GPS)"]
    B --> C["Request Pending<br/>trip stays In Progress<br/>supervisor notified"]
    C --> D(["Supervisor: Review nearby stops"])
    D --> E{"Decision"}
    E -- "Assign (pick stops)" --> F["Stops added to crew 1's trip<br/>removed from crew 2's trip"]
    F --> G["Crew 1: 'Extra stops assigned'<br/>Crew 2: 'Collection stop reassigned'"]
    G --> H(["Crew 1 collects them,<br/>then ends trip → weighment"])
    E -- "Not assigned" --> I["Crew 1: 'Proceed to the plant for weighment'"]
    C -- "no decision in 15 min" --> J["Expired → same weighment message"]
    C -- "driver presses End Trip" --> K["Cancelled; trip ends"]
```

---

## 3. Screens

| Who | Where | What |
|---|---|---|
| Supervisor / driver (web) | **Schedule Operations → Extra Collection Requests** (menu entry of its own) | List (opens on *Pending*; a driver sees only their own trips' requests). **Raise Extra Collection Request** (needs *add*): pick company/project and the trip — trips that can't ask yet are greyed out with the reason — vehicle, plan, driver and operator fill in; optional spare kg, note and **Use my current location**. Row **⋮ → Review nearby stops** (needs *edit*) opens the decision dialog: request details, nearby stops with distance, current vehicle and crew, a distance picker, and the two buttons **Not assigned (send for weighment)** and **Assign N stop(s)**. |
| Driver (mobile app) | Trip screen | **To be built in the Flutter app** against the API below: a "Request extra collection" button when every stop is done, a waiting state, and handling of the three outcomes. |
| Supervisor (mobile app) | Notifications | The notification types below arrive already; a review screen in the app can use the same API as the web. |

---

## 4. What "moving" a stop does

* The stop is **removed from crew 2's trip**: its row is soft-deleted, so it
  disappears from crew 2's stop list, the trip's "Collection Points" count, the
  edit form and the driver app. The row keeps `carried_to_assignment = <crew
  1's trip>` and a `status_reason` saying who it went to, as the audit trail.
  This differs from Re-Trip, where the carried row stays visible on the source
  trip.
* On crew 1's trip a **new Pending row** is created after its last stop.
* The stop never comes back on crew 2's trip: plan regeneration
  (`ensure_assignment_collection_points`) treats the moved row as existing, and
  a save from an edit form opened before the move skips it.
* If crew 2's app is stale and scans the moved stop, it gets
  `STOP_CARRIED_OVER`: *"This stop was assigned to another crew. You do not
  need to collect it."* (not "not part of your trip").
* Migration `0042` removes stops that were moved before this rule from the
  giving trip.
* Trips, the request and the stops are row-locked in a fixed order, so a stop
  can never be collected by crew 2 and moved to crew 1 at the same moment.

---

## 5. Notifications (`StaffNotification.notification_type`)

| Type | To | When |
|---|---|---|
| `EXTRA_COLLECTION_REQUESTED` | Plan supervisor | Driver raised a request |
| `EXTRA_COLLECTION_ASSIGNED` | Crew 1 (driver + operator) | Stops were added; `data.stop_ids` are the new stop ids |
| `STOP_REASSIGNED` | Crew 2, and crew 2's supervisor if not the decider. Anyone who is also on crew 1 (same driver on both trips) is skipped: they already got `EXTRA_COLLECTION_ASSIGNED` | Their stop went to another crew; `data.stop_ids` are their (now removed) stop ids |
| `EXTRA_COLLECTION_NOT_ASSIGNED` | Crew 1 | Supervisor chose Not assigned; `data.next_action = "weighment"` |
| `EXTRA_COLLECTION_EXPIRED` | Crew 1 and supervisor | No decision in time; crew's `data.next_action = "weighment"` |

Every notification carries `data.extra_collection_request_id` and
`data.assignment_id` (crew 1's trip).

---

## 6. API reference

Driver app (operator role; same permission as start/end trip):

| Method & path | Body | Result |
|---|---|---|
| `POST /api/v1/operator-mobile/trip-lifecycle/{trip_id}/extra-collection/` | `{spare_capacity_kg?, note?, latitude?, longitude?}` | `201 {extra_collection_request}`. Errors: `400 STOPS_PENDING`, `400 TRIP_NOT_STARTED`, `409 EXTRA_COLLECTION_PENDING` (with the existing request), `409 ALREADY_ENDED` |
| `GET  /api/v1/operator-mobile/trip-lifecycle/{trip_id}/extra-collection/` | — | `{extra_collection_request: {..., status, next_action} \| null}`; `next_action` is `wait`, `collect_assigned_stops` or `weighment` |

Web (and supervisor app; *Extra Collection Requests* permission):

| Method & path | Body | Result |
|---|---|---|
| `GET  /api/v1/schedule-operations/extra-collection-requests/eligible-trips/?company_id=&project_id=` | — | Today's open trips for the raise form: `[{unique_id, vehicle_no, driver_name, operator_name, trip_plan_code, pending_stop_count, eligible, reason}]`. Crew users get only their own trips |
| `POST /api/v1/schedule-operations/extra-collection-requests/` (*add*) | `{assignment_id, spare_capacity_kg?, note?, latitude?, longitude?}` | `201` request. `400` trip not eligible / not yours, `409` already pending |
| `GET  /api/v1/schedule-operations/extra-collection-requests/?status=Pending` (`&mine=true` for plans I supervise) | — | Paginated list |
| `GET  …/extra-collection-requests/{id}/` | — | One request |
| `GET  …/extra-collection-requests/{id}/nearby-stops/?radius_km=5` | — | `{reference_point, reference_source, radius_km, stops: [{stop_id, stop_type, name, distance_km, assignment_id, vehicle_no, crew, waste_type_match, …}]}` |
| `POST …/extra-collection-requests/{id}/assign/` | `{stop_ids: [...], remarks?}` | `200` request (status Assigned). `400` invalid/collected stop, `409` already decided / expired / crew 1's trip ended |
| `POST …/extra-collection-requests/{id}/decline/` | `{remarks?}` | `200` request (status Not Assigned). `409` already decided / expired |

`waste_type_match` is `false` when a bin's waste type is not one the
requesting trip carries; the web shows it as a warning, the supervisor
decides.

Settings (environment): `EXTRA_COLLECTION_EXPIRY_MINUTES` (15),
`EXTRA_COLLECTION_RADIUS_KM` (5, capped at 50). Expiry runs in the built-in
scheduler loop, or by cron with
`python manage.py process_extra_collection_timeouts`.

---

## 7. Not covered / known gaps

* **Live GPS**: "nearby" uses the phone's position sent with the request, not
  the vehicle tracker.
* **Capacity** is shown to the supervisor but not enforced against stop
  weights (bins don't carry an expected weight).
* **No undo**: a wrong assignment is fixed by asking the other crew to raise
  an extra-collection request back, or by editing the daily trip.
* Only stops on **other crews' trips** are offered. Bins that aren't on any
  trip today are not offered.

---

## 8. Code map and tests

| What | Where |
|---|---|
| Model | `app/models/core_modules/daily_operations/trip_extra_collection_request.py` |
| All rules, moving, locking, notifications | `app/services/extra_collection_service.py` |
| Driver endpoint | `app/viewsets/operator_mobile/trip_lifecycle_viewset.py` (`extra_collection`; End Trip cancels a pending request) |
| Supervisor endpoints | `app/viewsets/core_modules/daily_operations/trip_extra_collection_viewset.py` |
| Permission | `app/utils/permission_catalog.py` (`extra-collection-requests` screen), defaults in `app/utils/app_feature_grants.py` `ROLE_SCREEN_TEMPLATES` |
| Expiry | `app/services/daily_trip_scheduler.py`, `management/commands/process_extra_collection_timeouts.py` |
| Web screens | `iwms-frontend/src/pages/admin/modules/core_modules/dailyOperations/extraCollectionRequest/` (list + raise form) |
| Tests | `tests/schedule_setup/test_extra_collection.py` |

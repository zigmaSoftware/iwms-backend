"""Extra collection: a crew with spare room picks up stops from other trips.

See `TripExtraCollectionRequest` for the flow. In short:

    request_extra_collection  driver, trip In Progress with nothing pending
    nearby_stops              supervisor: pending stops on OTHER open trips
                              today, nearest to the vehicle first
    assign_stops              supervisor "Assign": stops move to the
                              requester's trip and leave the other crew's
    decline                   supervisor "Not assigned": requester is told to
                              go to the plant for weighment
    expire_if_due /
    process_timeouts          undecided requests lapse (same message as
                              "Not assigned")
    cancel_pending_for_trip   the driver ended the trip while waiting

Moving a stop: a fresh Pending row is created on the requester's trip and
the source row leaves the other crew's trip — it is soft-deleted (so their
stop list, counts, edit form and app all drop it) and keeps
`carried_to_assignment` + `status_reason` as the audit trail of where it went.
Unlike Re-Trip, where the carried row stays visible on the source trip, the
stop is no longer that crew's work at all. A stale app that scans the moved
stop gets STOP_CARRIED_OVER ("assigned to another crew"), not "not on your
trip" — see `operator_mobile.helpers.raise_if_moved_away`; plan
regeneration (`ensure_assignment_collection_points`) and the trip edit form
never bring the row back.

Lock order is the one Re-Trip uses — trips, then the request, then stops —
with several trips locked in unique_id order, so an assignment here, a
Re-Trip on the other crew's trip and a scan of the same stop queue instead
of deadlocking, and a stop can never be collected on one trip while it
moves to another.
"""

import math
import os
from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.daily_trip_household_collection import (
    DailyTripHouseholdCollection,
)
from app.models.core_modules.daily_operations.trip_extra_collection_request import (
    TripExtraCollectionRequest,
)
from app.models.core_modules.notifications.staff_notification import StaffNotification
from app.services.staff_notification_service import notify_staff

STOP_TYPE_BIN = "bin"
STOP_TYPE_HOUSEHOLD = "household"

_OPEN_TRIP_STATUSES = (
    DailyTripAssignment.STATUS_SCHEDULED,
    DailyTripAssignment.STATUS_IN_PROGRESS,
)

WEIGHMENT_MESSAGE = "Please proceed to the plant for weighment."


class ExtraCollectionError(ValueError):
    """Base class; `str(exc)` is a message fit for the user."""


class ExtraCollectionNotAllowed(ExtraCollectionError):
    """The trip is in a state an extra-collection request cannot start from."""


class ExtraCollectionAlreadyPending(ExtraCollectionError):
    """The trip already has a live Pending request; `.request` is that one."""

    def __init__(self, request):
        super().__init__("An extra collection request for this trip is already waiting for the supervisor.")
        self.request = request


class ExtraCollectionUnavailable(ExtraCollectionError):
    """The request can no longer be decided (decided, expired, trip closed)."""


# ── settings ──────────────────────────────────────────────────────────


def _env_number(name, default, cast=int):
    try:
        value = cast(os.getenv(name, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def timeout_minutes():
    return _env_number("EXTRA_COLLECTION_EXPIRY_MINUTES", 15)


def default_radius_km():
    return _env_number("EXTRA_COLLECTION_RADIUS_KM", 5.0, float)


MAX_RADIUS_KM = 50.0
MAX_NEARBY_RESULTS = 100


# ── small helpers ─────────────────────────────────────────────────────


def _lock_assignment(assignment_id):
    return (
        DailyTripAssignment.objects.select_for_update()
        .filter(unique_id=assignment_id, is_deleted=False)
        .first()
    )


def _crew_of(assignment):
    """Driver + operator on the effective (possibly substituted) template."""
    if assignment is None:
        return []
    template = assignment.alt_staff_template or assignment.staff_template
    if template is None:
        return []
    crew = [staff for staff in (template.driver, template.operator) if staff is not None]
    from app.models.superadmin.staff_management.staffcreation import Staffcreation
    extra_ids = getattr(template, 'extra_operator_id', None) or []
    if isinstance(extra_ids, str):
        extra_ids = [value for value in extra_ids.split(',') if value]
    crew.extend(Staffcreation.objects.filter(staff_unique_id__in=extra_ids, is_deleted=False))
    return list({staff.staff_unique_id: staff for staff in crew}.values())


def _supervisor_of(assignment):
    plan = assignment.trip_plan if assignment else None
    return plan.supervisor if plan else None


def _vehicle_no(assignment):
    vehicle = assignment.vehicle if assignment and assignment.vehicle_id else None
    return getattr(vehicle, "vehicle_no", None)


def _to_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _valid_point(lat, lng):
    lat, lng = _to_float(lat), _to_float(lng)
    if lat is None or lng is None:
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
        return None
    return lat, lng


def haversine_km(a, b):
    lat1, lng1 = map(math.radians, a)
    lat2, lng2 = map(math.radians, b)
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return 2 * 6371.0088 * math.asin(math.sqrt(h))


def deadline_for(request):
    """The configured window, cut short by midnight after the trip's date —
    a decision after the trip's day would move stops onto a trip nobody is
    running any more."""
    deadline = request.expires_at or (
        request.created_at + timedelta(minutes=timeout_minutes())
    )
    assignment = request.assignment
    if assignment is not None and assignment.trip_date:
        day_end = timezone.make_aware(
            datetime.combine(assignment.trip_date + timedelta(days=1), time.min)
        )
        deadline = min(deadline, day_end)
    return deadline


def _notify(recipients, notification_type, title, body, data):
    seen = set()
    for staff in recipients:
        if staff is None or staff.staff_unique_id in seen:
            continue
        seen.add(staff.staff_unique_id)
        # Persist the inbox entry with the assignment, send push after commit.
        notification = StaffNotification.objects.create(
            recipient_staff_id=staff.staff_unique_id, notification_type=notification_type,
            title=title, message=body, data=data,
        )
        def push(recipient=staff, payload=dict(data)):
            from app.services.push_notification_service import send_push_to_staff
            try:
                send_push_to_staff(recipient, title=title, body=body,
                                   data={**payload, 'type': notification_type})
            except Exception:
                import logging
                logging.getLogger(__name__).exception('Extra collection push failed; inbox record retained')
        transaction.on_commit(push)


def _request_data(request, event, **extra):
    return {
        "event": event,
        "extra_collection_request_id": request.unique_id,
        "assignment_id": request.assignment_id,
        **extra,
    }


# ── expiry ────────────────────────────────────────────────────────────


def _expire_locked(request, now):
    if not request.is_pending or now < deadline_for(request):
        return False
    request.status = TripExtraCollectionRequest.STATUS_EXPIRED
    request.reviewed_at = now
    request.review_remarks = "Expired automatically: no supervisor decision in time."
    request.save(update_fields=["status", "reviewed_at", "review_remarks", "updated_at"])

    assignment = request.assignment
    _notify(
        _crew_of(assignment),
        StaffNotification.TYPE_EXTRA_COLLECTION_EXPIRED,
        "No extra collection assigned",
        f"Your supervisor did not assign extra stops for {request.assignment_id}. "
        + WEIGHMENT_MESSAGE,
        _request_data(request, "extra_collection_expired", next_action="weighment"),
    )
    _notify(
        [_supervisor_of(assignment)],
        StaffNotification.TYPE_EXTRA_COLLECTION_EXPIRED,
        "Extra collection request expired",
        f"The extra collection request for {request.assignment_id} expired without a decision.",
        _request_data(request, "extra_collection_expired"),
    )
    return True


@transaction.atomic
def expire_if_due(request, now=None):
    """Expire one request under a row lock. Returns True only on transition."""
    locked = TripExtraCollectionRequest.objects.select_for_update().get(pk=request.pk)
    return _expire_locked(locked, now or timezone.now())


def process_timeouts(now=None):
    """Expire every overdue Pending request exactly once (scheduler hook)."""
    now = now or timezone.now()
    expired = 0
    pending_ids = list(
        TripExtraCollectionRequest.objects.filter(
            status=TripExtraCollectionRequest.STATUS_PENDING, is_deleted=False,
        ).values_list("pk", flat=True)
    )
    for pk in pending_ids:
        with transaction.atomic():
            request = TripExtraCollectionRequest.objects.select_for_update().filter(
                pk=pk, status=TripExtraCollectionRequest.STATUS_PENDING,
            ).first()
            if request is not None and _expire_locked(request, now):
                expired += 1
    return {"expired": expired}


def _live_pending_request(assignment):
    """The trip's Pending request still inside its window, or None. A locking
    read; overdue ones are expired on the way past."""
    now = timezone.now()
    for request in TripExtraCollectionRequest.objects.select_for_update().filter(
        assignment_id=assignment.unique_id,
        status=TripExtraCollectionRequest.STATUS_PENDING,
        is_deleted=False,
    ):
        if not _expire_locked(request, now):
            return request
    return None


def latest_request_for(assignment):
    """The most recent request on the trip (any status), expiring it first
    if it is overdue — what the driver app shows while waiting."""
    request = (
        TripExtraCollectionRequest.objects.filter(
            assignment_id=assignment.unique_id, is_deleted=False,
        )
        .order_by("-created_at")
        .first()
    )
    if request is not None and request.is_pending and expire_if_due(request):
        request.refresh_from_db()
    return request


# ── driver: raise / cancel ────────────────────────────────────────────


@transaction.atomic
def request_extra_collection(
    assignment, *, requested_by, spare_capacity_kg=None, note=None,
    latitude=None, longitude=None,
):
    """Ask the supervisor for nearby stops. The trip stays In Progress.

    Only a running trip whose own stops are all done qualifies — a crew
    with work left should finish it (or raise a Re-Trip) first. At most one
    Pending request per trip, enforced under the trip's row lock.
    """
    assignment = _lock_assignment(getattr(assignment, "unique_id", assignment))
    if assignment is None or assignment.status not in _OPEN_TRIP_STATUSES:
        raise ExtraCollectionNotAllowed("This trip is already closed.")
    if assignment.status != DailyTripAssignment.STATUS_IN_PROGRESS:
        raise ExtraCollectionNotAllowed("Start the trip before asking for extra collection.")
    if assignment.has_pending_stops():
        raise ExtraCollectionNotAllowed(
            "Finish the stops on this trip before asking for extra collection."
        )
    existing = _live_pending_request(assignment)
    if existing is not None:
        raise ExtraCollectionAlreadyPending(existing)

    if spare_capacity_kg not in (None, ""):
        try:
            spare_capacity_kg = int(float(spare_capacity_kg))
        except (TypeError, ValueError):
            raise ExtraCollectionNotAllowed("Spare capacity must be a number of kg.")
        if spare_capacity_kg <= 0:
            raise ExtraCollectionNotAllowed("Spare capacity must be more than 0 kg.")
    else:
        spare_capacity_kg = None

    point = _valid_point(latitude, longitude)
    request = TripExtraCollectionRequest.objects.create(
        company_id=assignment.company_id,
        project_id=assignment.project_id,
        assignment_id=assignment.unique_id,
        requested_by_id=getattr(requested_by, "staff_unique_id", None),
        spare_capacity_kg=spare_capacity_kg,
        note=(str(note).strip() or None) if note else None,
        latitude=round(point[0], 6) if point else None,
        longitude=round(point[1], 6) if point else None,
        expires_at=timezone.now() + timedelta(minutes=timeout_minutes()),
    )

    capacity = f" ({spare_capacity_kg} kg spare)" if spare_capacity_kg else ""
    vehicle = _vehicle_no(assignment)
    _notify(
        [_supervisor_of(assignment)],
        StaffNotification.TYPE_EXTRA_COLLECTION_REQUESTED,
        "Extra collection requested",
        f"{getattr(requested_by, 'employee_name', None) or 'A driver'}"
        f"{f' ({vehicle})' if vehicle else ''} finished {assignment.unique_id} "
        f"and has space for more{capacity}. Assign nearby stops or send them for weighment.",
        _request_data(request, "extra_collection_requested", spare_capacity_kg=spare_capacity_kg),
    )
    return request


@transaction.atomic
def cancel_pending_for_trip(assignment, *, reason):
    """Close any Pending request on a trip that is ending another way."""
    cancelled = 0
    for request in TripExtraCollectionRequest.objects.select_for_update().filter(
        assignment_id=assignment.unique_id,
        status=TripExtraCollectionRequest.STATUS_PENDING,
        is_deleted=False,
    ):
        request.mark_reviewed(status=TripExtraCollectionRequest.STATUS_CANCELLED, remarks=reason)
        cancelled += 1
    return cancelled


# ── supervisor: what is nearby ────────────────────────────────────────


def reference_point(request, assignment=None):
    """Where "nearby" is measured from: the position sent with the request,
    else the last stop the crew collected on this trip. None if unknown."""
    point = _valid_point(request.latitude, request.longitude)
    if point:
        return point, "request"

    from app.models.core_modules.schedule_setup.collection_point import Collection_point
    from app.models.masters.customer_masters.customercreation import CustomerCreation

    assignment = assignment or request.assignment
    if assignment is None:
        return None, None
    last_bin = (
        DailyTripCollectionPoint.objects.filter(
            trip_assignment_id=assignment.unique_id, is_deleted=False,
            status=DailyTripCollectionPoint.STATUS_COLLECTED,
        ).order_by("-collected_at").first()
    )
    last_house = (
        DailyTripHouseholdCollection.objects.filter(
            trip_assignment_id=assignment.unique_id, is_deleted=False,
            status=DailyTripHouseholdCollection.STATUS_COLLECTED,
        ).order_by("-collected_at").first()
    )
    candidates = []
    if last_bin is not None:
        cp = Collection_point.objects.filter(unique_id=last_bin.collection_point_id).first()
        if cp is not None:
            candidates.append((last_bin.collected_at, _valid_point(cp.latitude, cp.longitude)))
    if last_house is not None:
        customer = CustomerCreation.objects.filter(unique_id=last_house.customer_id).first()
        if customer is not None:
            candidates.append(
                (last_house.collected_at, _valid_point(customer.latitude, customer.longitude))
            )
    candidates = [c for c in candidates if c[1]]
    if not candidates:
        return None, None
    epoch = timezone.make_aware(datetime(1970, 1, 1))
    candidates.sort(key=lambda c: c[0] or epoch, reverse=True)
    return candidates[0][1], "last_collected_stop"


def _candidate_trips(requester):
    return DailyTripAssignment.objects.filter(
        is_deleted=False,
        trip_date=requester.trip_date,
        company_id=requester.company_id,
        project_id=requester.project_id,
        status__in=_OPEN_TRIP_STATUSES,
    ).exclude(unique_id=requester.unique_id)


def _movable_bins(queryset):
    # A bin stop the other crew is in the middle of collecting stays theirs.
    return DailyTripAssignment.pending_stops(queryset).exclude(
        status=DailyTripCollectionPoint.STATUS_IN_PROGRESS
    )


def _movable_households(queryset):
    return DailyTripAssignment.pending_stops(queryset)


def nearby_stops(request, radius_km=None):
    """Pending stops on other open trips today that could move to the
    requester, nearest first.

    Returns {"reference_point", "reference_source", "radius_km", "stops"}.
    Without a known position nothing can be ranked, so every candidate is
    returned (distance None) and the radius is not applied.
    """
    from app.models.core_modules.schedule_setup.collection_point import Collection_point
    from app.models.masters.customer_masters.customercreation import CustomerCreation
    from app.models.masters.waste_masters.bins import Bins
    from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
    from app.models.core_modules.schedule_setup.trip_plan import TripPlan

    requester = request.assignment
    radius = _to_float(radius_km) if radius_km not in (None, "") else None
    radius = min(radius if radius and radius > 0 else default_radius_km(), MAX_RADIUS_KM)
    point, source = reference_point(request, requester)
    result = {
        "reference_point": {"latitude": point[0], "longitude": point[1]} if point else None,
        "reference_source": source,
        "radius_km": radius if point else None,
        "stops": [],
    }
    if requester is None:
        return result

    trips = {trip.unique_id: trip for trip in _candidate_trips(requester)}
    if not trips:
        return result

    bins = list(_movable_bins(
        DailyTripCollectionPoint.objects.filter(trip_assignment_id__in=list(trips))
    ))
    houses = list(_movable_households(
        DailyTripHouseholdCollection.objects.filter(trip_assignment_id__in=list(trips))
    ))

    cps = {
        cp.unique_id: cp
        for cp in Collection_point.objects.filter(
            unique_id__in={s.collection_point_id for s in bins if s.collection_point_id}
        )
    }
    bin_rows = {
        b.unique_id: b
        for b in Bins.objects.filter(unique_id__in={s.bin_id for s in bins if s.bin_id})
    }
    customers = {
        c.unique_id: c
        for c in CustomerCreation.objects.filter(
            unique_id__in={s.customer_id for s in houses if s.customer_id}
        )
    }
    vehicles = {
        v.unique_id: v.vehicle_no
        for v in VehicleCreation.objects.filter(
            unique_id__in={t.vehicle_id for t in trips.values() if t.vehicle_id}
        )
    }
    plans = {
        p.unique_id: p.display_code
        for p in TripPlan.objects.filter(
            unique_id__in={t.trip_plan_id for t in trips.values() if t.trip_plan_id}
        )
    }
    crew_cache = {}

    def crew_names(trip):
        if trip.unique_id not in crew_cache:
            crew_cache[trip.unique_id] = ", ".join(
                filter(None, (getattr(s, "employee_name", None) for s in _crew_of(trip)))
            ) or None
        return crew_cache[trip.unique_id]

    requester_waste_types = set(requester.get_waste_type_ids() or [])

    def describe(stop, stop_type, name, lat_lng, extra):
        trip = trips[stop.trip_assignment_id]
        distance = round(haversine_km(point, lat_lng), 2) if point and lat_lng else None
        return {
            "stop_id": stop.unique_id,
            "stop_type": stop_type,
            "name": name,
            "status": stop.status,
            "latitude": lat_lng[0] if lat_lng else None,
            "longitude": lat_lng[1] if lat_lng else None,
            "distance_km": distance,
            "assignment_id": trip.unique_id,
            "assignment_status": trip.status,
            "trip_plan_code": plans.get(trip.trip_plan_id),
            "vehicle_no": vehicles.get(trip.vehicle_id),
            "crew": crew_names(trip),
            **extra,
        }

    stops = []
    for stop in bins:
        cp = cps.get(stop.collection_point_id)
        bin_row = bin_rows.get(stop.bin_id)
        waste_type = getattr(bin_row, "wastetype_id", None)
        stops.append(describe(
            stop,
            STOP_TYPE_BIN,
            " · ".join(filter(None, (getattr(cp, "cp_name", None), getattr(bin_row, "bin_name", None))))
            or stop.unique_id,
            _valid_point(cp.latitude, cp.longitude) if cp else None,
            {
                "collection_point_id": stop.collection_point_id,
                "bin_id": stop.bin_id,
                # None when either side does not say; the supervisor decides.
                "waste_type_match": (
                    waste_type in requester_waste_types
                    if waste_type and requester_waste_types else None
                ),
            },
        ))
    for stop in houses:
        customer = customers.get(stop.customer_id)
        stops.append(describe(
            stop,
            STOP_TYPE_HOUSEHOLD,
            getattr(customer, "customer_name", None) or stop.unique_id,
            _valid_point(customer.latitude, customer.longitude) if customer else None,
            {
                "customer_id": stop.customer_id,
                "collection_type": stop.collection_type,
                "waste_type_match": None,
            },
        ))

    if point:
        stops = [s for s in stops if s["distance_km"] is not None and s["distance_km"] <= radius]
        stops.sort(key=lambda s: s["distance_km"])
    else:
        stops.sort(key=lambda s: (s["assignment_id"], s["name"] or ""))
    result["stops"] = stops[:MAX_NEARBY_RESULTS]
    return result


# ── supervisor: decide ────────────────────────────────────────────────


EXPIRED_MESSAGE = "This request expired before a decision was made."


def _lock_open_request(request):
    """Re-read the request under a lock; raise unless it can still be decided.

    Never writes: the caller's transaction is about to roll back on the
    raise, which would undo an expiry (and its notifications) made here.
    `_expire_then` records the expiry in its own transaction first.
    """
    request = TripExtraCollectionRequest.objects.select_for_update().get(pk=request.pk)
    if not request.is_pending:
        raise ExtraCollectionUnavailable(f"This request was already {request.status.lower()}.")
    if timezone.now() >= deadline_for(request):
        raise ExtraCollectionUnavailable(EXPIRED_MESSAGE)
    return request


def _raise_if_expired(request):
    """Commit an overdue request's expiry, then refuse the decision."""
    if expire_if_due(request):
        raise ExtraCollectionUnavailable(EXPIRED_MESSAGE)


def _resolve_stops(stop_ids):
    """{stop_id: (stop_type, stop)} for the ids given; unknown ids raise."""
    stop_ids = list(dict.fromkeys(str(s).strip() for s in stop_ids if str(s).strip()))
    if not stop_ids:
        raise ExtraCollectionError("Select at least one stop to assign.")
    found = {}
    for stop in DailyTripCollectionPoint.objects.filter(unique_id__in=stop_ids):
        found[stop.unique_id] = (STOP_TYPE_BIN, stop)
    for stop in DailyTripHouseholdCollection.objects.filter(unique_id__in=stop_ids):
        found[stop.unique_id] = (STOP_TYPE_HOUSEHOLD, stop)
    missing = [s for s in stop_ids if s not in found]
    if missing:
        raise ExtraCollectionError("One of the selected stops no longer exists. Refresh the list.")
    return stop_ids, found


def _next_sequence(assignment):
    top = [
        DailyTripCollectionPoint.objects.filter(trip_assignment_id=assignment.unique_id)
        .aggregate(m=Max("sequence"))["m"],
        DailyTripHouseholdCollection.objects.filter(trip_assignment_id=assignment.unique_id)
        .aggregate(m=Max("sequence"))["m"],
    ]
    return max([t for t in top if t] or [0]) + 1


def _copy_bin(stop, target, sequence):
    clash = DailyTripCollectionPoint.objects.filter(
        trip_assignment_id=target.unique_id,
        collection_point_id=stop.collection_point_id,
        bin_id=stop.bin_id,
    ).exists()
    if clash:
        raise ExtraCollectionError("A selected bin is already on the requesting crew's trip.")
    return DailyTripCollectionPoint.objects.create(
        company_id=target.company_id,
        project_id=target.project_id,
        trip_assignment_id=target.unique_id,
        collection_point_id=stop.collection_point_id,
        zone_id=stop.zone_id,
        ward_id=stop.ward_id,
        panchayat_id=stop.panchayat_id,
        bin_id=stop.bin_id,
        sequence=sequence,
        is_collected=False,
        status=DailyTripCollectionPoint.STATUS_PENDING,
    )


def _copy_household(stop, target, sequence):
    clash = DailyTripHouseholdCollection.objects.filter(
        trip_assignment_id=target.unique_id,
        customer_id=stop.customer_id,
        collection_type=stop.collection_type,
        is_deleted=False,
    ).exists()
    if clash:
        raise ExtraCollectionError("A selected household is already on the requesting crew's trip.")
    return DailyTripHouseholdCollection.objects.create(
        company_id=target.company_id,
        project_id=target.project_id,
        trip_assignment_id=target.unique_id,
        customer_id=stop.customer_id,
        zone_id=stop.zone_id,
        ward_id=stop.ward_id,
        panchayat_id=stop.panchayat_id,
        collection_type=stop.collection_type,
        sequence=sequence,
        is_collected=False,
        status=DailyTripHouseholdCollection.STATUS_PENDING,
        customer_available_at=stop.customer_available_at,
        customer_available_note=stop.customer_available_note,
    )


def _summarize_names(items):
    """"CP-1 (2 bins), Ward 3 Home" — several bins at one point are one
    entry with a count instead of a repeated name."""
    counts = {}
    for item in items:
        key = (item["name"], item["stop_type"])
        counts[key] = counts.get(key, 0) + 1
    parts = []
    for (name, stop_type), count in counts.items():
        if count > 1:
            unit = "bins" if stop_type == STOP_TYPE_BIN else "stops"
            parts.append(f"{name} ({count} {unit})")
        else:
            parts.append(name)
    return ", ".join(parts)


def _stop_name(stop_type, stop):
    if stop_type == STOP_TYPE_BIN:
        cp = stop.collection_point
        return getattr(cp, "cp_name", None) or stop.unique_id
    from app.models.masters.customer_masters.customercreation import CustomerCreation

    customer = CustomerCreation.objects.filter(unique_id=stop.customer_id).first()
    return getattr(customer, "customer_name", None) or stop.unique_id


def assign_stops(request, *, reviewed_by, stop_ids, remarks=None, allow_other_supervisors=False):
    """"Assign": move the chosen stops onto the requester's running trip.

    Each stop must still be pending on another open trip of the same day,
    company and project. The other crew's row stays behind, marked carried
    over to the requester's trip; a new Pending row is created on the
    requester's trip. All-or-nothing: if any stop cannot move, none do.
    Returns the updated request.
    """
    _raise_if_expired(request)
    return _assign_stops(request, reviewed_by=reviewed_by, stop_ids=stop_ids, remarks=remarks, allow_other_supervisors=allow_other_supervisors)


@transaction.atomic
def _assign_stops(request, *, reviewed_by, stop_ids, remarks, allow_other_supervisors=False):
    from app.services import manual_extra_collection as manual
    from app.models.masters.waste_masters.bins import Bins
    from app.models.core_modules.schedule_setup.collection_point import Collection_point
    from types import SimpleNamespace

    selections = list(dict.fromkeys(str(s).strip() for s in stop_ids if str(s).strip()))
    if not selections or len(selections) > 50:
        raise ExtraCollectionError("Select between 1 and 50 stops.")
    manual_ids = [s[4:] for s in selections if s.startswith('bin:')]
    existing_ids = [s for s in selections if not s.startswith('bin:')]
    stop_ids, found = _resolve_stops(existing_ids) if existing_ids else ([], {})
    original_selections = sorted(selections)

    # Lock every trip involved in one fixed order before anything else.
    target_before_lock = request.assignment
    if target_before_lock is None:
        raise ExtraCollectionUnavailable("The receiving trip no longer exists.")
    # Serialize every affected daily trip before locking bins and stop rows.
    # This also covers a manual master bin that acquired an assignment while
    # the selection page was open.
    trip_ids = sorted(set(DailyTripAssignment.objects.filter(
        company_id=target_before_lock.company_id, project_id=target_before_lock.project_id,
        trip_date=target_before_lock.trip_date, is_deleted=False,
    ).values_list('unique_id', flat=True)) | {request.assignment_id, *(s.trip_assignment_id for _, s in found.values())})
    trips = {}
    for trip_id in trip_ids:
        trips[trip_id] = _lock_assignment(trip_id)

    request = TripExtraCollectionRequest.objects.select_for_update().get(pk=request.pk)
    if request.status == TripExtraCollectionRequest.STATUS_ASSIGNED:
        previous = sorted({item.get('selection_id', item.get('source_stop_id')) for item in request.assigned_stops})
        if previous == original_selections:
            return request
    request = _lock_open_request(request)
    target = trips.get(request.assignment_id)
    if target is None or target.status != DailyTripAssignment.STATUS_IN_PROGRESS:
        raise ExtraCollectionUnavailable("The requesting crew's trip is no longer running.")

    reason = manual.target_reason(target)
    if reason:
        raise ExtraCollectionUnavailable(reason)
    bin_ids = sorted(set(manual_ids) | {s.bin_id for kind, s in found.values() if kind == STOP_TYPE_BIN})
    master_bins = {b.unique_id: b for b in Bins.objects.select_for_update().filter(unique_id__in=bin_ids).order_by('unique_id')}
    context_trips, context_stops, events = manual.state_context(target)
    new_bins = []
    selection_for_stop = {sid: sid for sid in stop_ids}
    for bin_id in bin_ids:
        if bin_id in manual_ids and any(s.bin_id == bin_id for kind, s in found.values() if kind == STOP_TYPE_BIN):
            raise ExtraCollectionError("The same bin was selected twice. Select it only once.")
        bin_obj = master_bins.get(bin_id)
        cp = Collection_point.objects.filter(unique_id=getattr(bin_obj, 'collection_point_id', None)).first()
        if bin_obj is None or cp is None or bin_obj.company_id != target.company_id or bin_obj.project_id != target.project_id:
            raise ExtraCollectionError("A selected bin is unavailable in this project.")
        reason, current = manual.bin_state(bin_obj, cp, target, context_trips, context_stops, events, reviewed_by, allow_other_supervisors)
        if reason:
            raise ExtraCollectionError(f"{cp.cp_name} · {bin_obj.bin_name}: {reason}")
        if bin_id in manual_ids:
            if current:
                if current.unique_id not in found:
                    stop_ids.append(current.unique_id)
                    found[current.unique_id] = (STOP_TYPE_BIN, current)
                selection_for_stop[current.unique_id] = 'bin:'+bin_id
            else:
                new_bins.append((bin_obj, cp))
        elif current is None or current.unique_id not in found:
            raise ExtraCollectionError("A selected bin changed assignments. Refresh the list.")

    moved = []
    sequence = _next_sequence(target)
    for bin_obj, cp in new_bins:
        stub = SimpleNamespace(collection_point_id=cp.unique_id, bin_id=bin_obj.unique_id,
                               zone_id=cp.zone_id, ward_id=(cp.get_ward_ids() or [None])[0], panchayat_id=cp.panchayat_id)
        new_stop = _copy_bin(stub, target, sequence)
        sequence += 1
        moved.append(dict(stop_type=STOP_TYPE_BIN, name=cp.cp_name+' · '+bin_obj.bin_name,
                          source_stop_id=None, source_assignment_id=None, source_vehicle_no=None,
                          new_stop_id=new_stop.unique_id, selection_id='bin:'+bin_obj.unique_id,
                          origin='unassigned', assigned_by_id=getattr(reviewed_by, 'staff_unique_id', None),
                          assigned_at=timezone.now().isoformat(), target_vehicle_no=_vehicle_no(target), review_remarks=remarks))
    for stop_id in stop_ids:
        stop_type, _ = found[stop_id]
        model = DailyTripCollectionPoint if stop_type == STOP_TYPE_BIN else DailyTripHouseholdCollection
        stop = model.objects.select_for_update().get(pk=stop_id)
        source = trips.get(stop.trip_assignment_id)

        if source is None or source.unique_id == target.unique_id:
            raise ExtraCollectionError("A selected stop is not on another crew's trip.")
        if (
            source.status not in _OPEN_TRIP_STATUSES
            or source.trip_date != target.trip_date
            or source.company_id != target.company_id
            or source.project_id != target.project_id
        ):
            raise ExtraCollectionError(
                f"{_stop_name(stop_type, stop)} is on a trip that can no longer give it away. Refresh the list."
            )
        movable = _movable_bins if stop_type == STOP_TYPE_BIN else _movable_households
        if not movable(model.objects.filter(pk=stop.pk)).exists():
            raise ExtraCollectionError(
                f"{_stop_name(stop_type, stop)} was collected or moved meanwhile. Refresh the list."
            )

        copy = _copy_bin if stop_type == STOP_TYPE_BIN else _copy_household
        new_stop = copy(stop, target, sequence)
        sequence += 1

        # Off the other crew's trip entirely; the marker and reason stay as
        # the record of where it went.
        now = timezone.now()
        model.objects.filter(pk=stop.pk).update(
            carried_to_assignment=target.unique_id,
            status_reason=(
                f"Reassigned to {target.unique_id} ({_vehicle_no(target) or 'another vehicle'}) "
                f"by extra collection {request.unique_id}."
            ),
            is_deleted=True,
            deleted_at=now,
            deleted_by_id=getattr(reviewed_by, "account_id", None),
            updated_at=now,
        )
        moved.append({
            "stop_type": stop_type,
            "name": _stop_name(stop_type, stop),
            "source_stop_id": stop.unique_id,
            "source_assignment_id": source.unique_id,
            "source_vehicle_no": _vehicle_no(source),
            "new_stop_id": new_stop.unique_id,
            "selection_id": selection_for_stop[stop_id],
            "origin": "transfer",
            "assigned_by_id": getattr(reviewed_by, "staff_unique_id", None),
            "assigned_at": now.isoformat(),
            "previous_status": stop.status,
            "previous_reason": stop.status_reason,
            "target_vehicle_no": _vehicle_no(target),
            "review_remarks": remarks,
        })

    request.mark_reviewed(
        status=TripExtraCollectionRequest.STATUS_ASSIGNED,
        by=reviewed_by,
        remarks=remarks,
        assigned_stops=moved,
    )

    target_vehicle = _vehicle_no(target) or "another vehicle"
    names = _summarize_names(moved)
    _notify(
        _crew_of(target),
        StaffNotification.TYPE_EXTRA_COLLECTION_ASSIGNED,
        "Extra stops assigned",
        f"{len(moved)} stop(s) were added to your trip {target.unique_id}: {names}."
        + (f" {remarks}" if remarks else ""),
        _request_data(
            request, "extra_collection_assigned",
            stop_ids=[m["new_stop_id"] for m in moved],
        ),
    )

    reviewer_id = getattr(reviewed_by, "staff_unique_id", None)
    # Someone on both crews (the same driver running both trips) already got
    # "Extra stops assigned" for these stops; telling them the stops went to
    # "another crew" would be wrong and confusing.
    target_crew_ids = {staff.staff_unique_id for staff in _crew_of(target)}
    by_source = {}
    for item in moved:
        if not item["source_assignment_id"]:
            continue
        by_source.setdefault(item["source_assignment_id"], []).append(item)
    for source_id, items in by_source.items():
        source = trips[source_id]
        source_names = _summarize_names(items)
        data = _request_data(
            request, "stop_reassigned",
            source_assignment_id=source_id,
            target_assignment_id=target.unique_id,
            stop_ids=[i["source_stop_id"] for i in items],
        )
        body = (
            f"{source_names} on your trip {source_id} "
            f"{'was' if len(items) == 1 else 'were'} assigned to another crew "
            f"({target_vehicle}). You do not need to collect "
            f"{'it' if len(items) == 1 else 'them'}."
        )
        _notify(
            [s for s in _crew_of(source) if s.staff_unique_id not in target_crew_ids],
            StaffNotification.TYPE_STOP_REASSIGNED,
            "Collection stop reassigned", body, data,
        )
        supervisor = _supervisor_of(source)
        if (
            supervisor is not None
            and supervisor.staff_unique_id != reviewer_id
            and supervisor.staff_unique_id not in target_crew_ids
        ):
            _notify([supervisor], StaffNotification.TYPE_STOP_REASSIGNED,
                    "Collection stop reassigned", body, data)
    return request


def decline(request, *, reviewed_by, remarks=None):
    """"Not assigned": nothing moves; the crew is sent for weighment."""
    _raise_if_expired(request)
    return _decline(request, reviewed_by=reviewed_by, remarks=remarks)


@transaction.atomic
def _decline(request, *, reviewed_by, remarks):
    _lock_assignment(request.assignment_id)
    request = _lock_open_request(request)
    request.mark_reviewed(
        status=TripExtraCollectionRequest.STATUS_NOT_ASSIGNED,
        by=reviewed_by,
        remarks=remarks,
    )
    _notify(
        _crew_of(request.assignment),
        StaffNotification.TYPE_EXTRA_COLLECTION_NOT_ASSIGNED,
        "No extra collection",
        f"No nearby stops were assigned for {request.assignment_id}. "
        + WEIGHMENT_MESSAGE
        + (f" {remarks}" if remarks else ""),
        _request_data(request, "extra_collection_not_assigned", next_action="weighment"),
    )
    return request

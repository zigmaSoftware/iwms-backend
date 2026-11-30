"""Trip first-collection delay report: how long each crew took from punching
attendance (or from starting the trip) to making the trip's first collection.

One row per daily trip assignment in the date range. The clock for a trip
starts at:

- the crew's first attendance IN punch of the day, when this trip is that
  crew's first trip of the day and a punch exists ("punch"), otherwise
- the trip's actual start time ("trip_start") — later trips of the day, and
  first trips whose crew never punched in.

and stops at the earliest collection recorded against the trip: a bin stop or
household stop marked Collected, or a Collected bin scan.

Nothing is stored: every figure is derived from the attendance punches
(Recognized + AttendanceNew), DailyTripAssignment start times and the stop /
scan records, so the report always agrees with the source data and needs no
backfill.

Master references (staff template, vehicle, plan, ...) are plain CharFields
holding the master's unique_id, so names are resolved with one lookup per
master rather than ORM joins.
"""
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.db.models import Min
from django.utils import timezone
from rest_framework.response import Response

from app.models.core_modules.attendance.attendance import Recognized
from app.models.core_modules.attendance.attendance_new import AttendanceNew
from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import (
    DailyTripCollectionPoint,
)
from app.models.core_modules.daily_operations.daily_trip_household_collection import (
    DailyTripHouseholdCollection,
)
from app.models.core_modules.schedule_setup.alternative_staff_template import (
    AlternativeStaffTemplate,
)
from app.models.core_modules.schedule_setup.staff_template import StaffTemplate
from app.models.core_modules.schedule_setup.trip_plan import TripPlan
from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
from app.models.masters.zone import Zone
from app.models.superadmin.staff_management.staffcreation import StaffcreationOfficeDetails
from app.serializers.core_modules.daily_operations.trip_delay_report_serializer import (
    TripDelayReportSerializer,
)
from app.viewsets.reports.waste_reports.daily_waste_comparison_viewset import _comma_values
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet

DEFAULT_RANGE_DAYS = 7
MAX_RANGE_DAYS = 93
DEFAULT_THRESHOLD_MINUTES = 60
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100

STATUS_DELAYED = "delayed"
STATUS_ON_TIME = "on_time"
STATUS_NO_COLLECTION = "no_collection"
STATUS_FILTERS = (STATUS_DELAYED, STATUS_ON_TIME, STATUS_NO_COLLECTION)

SOURCE_PUNCH = "punch"
SOURCE_TRIP_START = "trip_start"

ROLE_DRIVER = "Driver"
ROLE_OPERATOR = "Operator"


def _parse_date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _positive_int(value, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _local(value):
    return timezone.localtime(value) if value else None


def _minutes(start, end):
    """Whole minutes from start to end, or None when either is missing.
    Negative gaps (a collection stamped before the punch, e.g. clock skew on
    an offline sync) clamp to 0 rather than reporting a nonsense duration."""
    if not start or not end:
        return None
    return max(0, int((end - start).total_seconds() // 60))


def _start_of_day(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def _earlier(current, candidate):
    if candidate is None:
        return current
    return candidate if current is None or candidate < current else current


def _name_map(model, key_field, name_field, ids):
    ids = {value for value in ids if value}
    if not ids:
        return {}
    return dict(
        model.objects.filter(**{f"{key_field}__in": ids}).values_list(key_field, name_field)
    )


class TripFirstCollectionDelayReportViewSet(CompanyScopedViewSet):
    permission_resource = "TripFirstCollectionDelayReport"
    queryset = DailyTripAssignment.objects.filter(is_deleted=False)
    # Only present so schema generation has something to introspect; list()
    # builds its own payload.
    serializer_class = TripDelayReportSerializer
    lookup_field = "unique_id"
    http_method_names = ["get", "head", "options"]

    # ------------------------------------------------------------ params

    def _date_range(self, params):
        today = timezone.localdate()
        to_date = _parse_date(params.get("to_date")) or today
        from_date = _parse_date(params.get("from_date")) or (
            to_date - timedelta(days=DEFAULT_RANGE_DAYS - 1)
        )
        if from_date > to_date:
            from_date, to_date = to_date, from_date
        if (to_date - from_date).days >= MAX_RANGE_DAYS:
            from_date = to_date - timedelta(days=MAX_RANGE_DAYS - 1)
        return from_date, to_date

    # ------------------------------------------------------------ data

    def _trips(self, params, from_date, to_date):
        # Tenant scoping only — the generic list-filter backends would treat
        # report params like from_date/status as literal model fields.
        queryset = self._scope_to_tenant(
            DailyTripAssignment.objects.filter(is_deleted=False)
        ).filter(
            trip_date__gte=from_date,
            trip_date__lte=to_date,
        ).exclude(status=DailyTripAssignment.STATUS_CANCELLED)

        zone_ids = _comma_values(params.get("zone_id"))
        if zone_ids:
            plan_ids = TripPlan.objects.filter(zone_id__in=zone_ids).values("unique_id")
            queryset = queryset.filter(trip_plan_id__in=plan_ids)

        return list(
            queryset.values(
                "unique_id",
                "trip_date",
                "scheduled_time",
                "actual_start_at",
                "actual_end_at",
                "status",
                "trip_plan_id",
                "staff_template_id",
                "alt_staff_template_id",
                "vehicle_id",
                "created_at",
            )
        )

    @staticmethod
    def _crews(trips):
        """trip unique_id -> [(staff_id, role), ...] for the crew that
        actually ran it: the alternative template when one is applied to the
        trip, else the plan's base template (same rule as
        DailyTripAssignmentSerializer.get_effective_staff)."""
        base_ids = {t["staff_template_id"] for t in trips if t["staff_template_id"]}
        alt_ids = {t["alt_staff_template_id"] for t in trips if t["alt_staff_template_id"]}
        base = {
            row["unique_id"]: row
            for row in StaffTemplate.objects.filter(unique_id__in=base_ids).values(
                "unique_id", "driver_id", "operator_id"
            )
        }
        alt = {
            row["unique_id"]: row
            for row in AlternativeStaffTemplate.objects.filter(unique_id__in=alt_ids).values(
                "unique_id", "driver_id", "operator_id"
            )
        }
        crews = {}
        for trip in trips:
            template = alt.get(trip["alt_staff_template_id"]) or base.get(trip["staff_template_id"])
            crew = []
            if template:
                if template["driver_id"]:
                    crew.append((template["driver_id"], ROLE_DRIVER))
                if template["operator_id"] and template["operator_id"] != template["driver_id"]:
                    crew.append((template["operator_id"], ROLE_OPERATOR))
            crews[trip["unique_id"]] = crew
        return crews

    @staticmethod
    def _first_punches(staff_ids, from_date, to_date):
        """(staff_id, date) -> earliest IN punch datetime, from both the
        face-recognition log and the newer punch log (same pairing as
        dashboard_metrics.attendance_summary)."""
        punches = {}
        if not staff_ids:
            return punches
        for staff_id, day, at in Recognized.objects.filter(
            staff_id__in=staff_ids,
            punch_type="IN",
            recognition_date__gte=from_date,
            recognition_date__lte=to_date,
        ).values_list("staff_id", "recognition_date", "records"):
            punches[(staff_id, day)] = _earlier(punches.get((staff_id, day)), at)
        for staff_id, day, at in AttendanceNew.objects.filter(
            is_deleted=False,
            staff_id__in=staff_ids,
            log_type=AttendanceNew.LOG_TYPE_IN,
            punch_date__gte=from_date,
            punch_date__lte=to_date,
        ).values_list("staff_id", "punch_date", "punch_at"):
            punches[(staff_id, day)] = _earlier(punches.get((staff_id, day)), at)
        return punches

    @staticmethod
    def _first_collections(trip_ids):
        """trip unique_id -> earliest collection datetime across bin stops,
        household stops and Collected bin scans."""
        first = {}
        if not trip_ids:
            return first

        for model, collected in (
            (DailyTripCollectionPoint, DailyTripCollectionPoint.STATUS_COLLECTED),
            (DailyTripHouseholdCollection, DailyTripHouseholdCollection.STATUS_COLLECTED),
        ):
            rows = (
                model.objects.filter(
                    is_deleted=False,
                    trip_assignment_id__in=trip_ids,
                    status=collected,
                    collected_at__isnull=False,
                )
                .values("trip_assignment_id")
                .annotate(first_at=Min("collected_at"))
            )
            for row in rows:
                trip_id = row["trip_assignment_id"]
                first[trip_id] = _earlier(first.get(trip_id), row["first_at"])

        # Bin scans keep date and time in separate columns (time stamped in
        # local time when the bin is marked Collected — see
        # BinCollectionEvent.save), so the earliest is picked per trip here.
        scans = (
            BinCollectionEvent.objects.filter(
                is_deleted=False,
                trip_assignment_id__in=trip_ids,
                status=BinCollectionEvent.STATUS_COLLECTED,
                collection_time__isnull=False,
            )
            .values("trip_assignment_id", "collection_date")
            .annotate(first_time=Min("collection_time"))
        )
        for row in scans:
            if not row["collection_date"]:
                continue
            at = timezone.make_aware(datetime.combine(row["collection_date"], row["first_time"]))
            trip_id = row["trip_assignment_id"]
            first[trip_id] = _earlier(first.get(trip_id), at)
        return first

    # ------------------------------------------------------------ list

    def list(self, request):
        params = request.query_params
        now = timezone.now()
        from_date, to_date = self._date_range(params)
        threshold = _positive_int(params.get("threshold_minutes"), DEFAULT_THRESHOLD_MINUTES)

        trips = self._trips(params, from_date, to_date)
        crews = self._crews(trips)
        staff_ids = {staff_id for crew in crews.values() for staff_id, _role in crew}
        punches = self._first_punches(staff_ids, from_date, to_date)
        first_collections = self._first_collections([t["unique_id"] for t in trips])

        plans = {
            row["unique_id"]: row
            for row in TripPlan.objects.filter(
                unique_id__in={t["trip_plan_id"] for t in trips if t["trip_plan_id"]}
            ).values("unique_id", "display_code", "zone_id")
        }
        staff_names = _name_map(
            StaffcreationOfficeDetails, "staff_unique_id", "employee_name", staff_ids
        )
        vehicles = _name_map(
            VehicleCreation, "unique_id", "vehicle_no", [t["vehicle_id"] for t in trips]
        )
        zones = _name_map(
            Zone, "unique_id", "zone_name", [p.get("zone_id") for p in plans.values()]
        )

        # A punch belongs to the crew's FIRST trip of the day only: walk each
        # day's trips in the order they ran and hand the punch to the first
        # trip each crew member appears on. Later trips (second runs, Re-Trip
        # continuations) are measured from their own start.
        def run_order(trip):
            started = trip["actual_start_at"]
            scheduled = timezone.make_aware(
                datetime.combine(trip["trip_date"], trip["scheduled_time"] or time.min)
            )
            return (trip["trip_date"], started or scheduled, trip["created_at"], trip["unique_id"])

        seen = set()
        rows = []
        for trip in sorted(trips, key=run_order):
            trip_id = trip["unique_id"]
            day = trip["trip_date"]
            crew = crews.get(trip_id, [])
            first_trip_members = [(sid, role) for sid, role in crew if (sid, day) not in seen]
            seen.update((sid, day) for sid, _role in crew)
            is_first_trip = bool(first_trip_members) or not crew

            punch_at, punch_by = None, None
            for staff_id, _role in first_trip_members:
                candidate = punches.get((staff_id, day))
                if candidate and (punch_at is None or candidate < punch_at):
                    punch_at, punch_by = candidate, staff_id

            start_at = trip["actual_start_at"]
            first_at = first_collections.get(trip_id)

            # Nothing happened on this trip at all — not a delay to explain,
            # just an unrun schedule. Leave it out of the report.
            if not punch_at and not start_at and not first_at:
                continue

            clock_at = punch_at or start_at
            source = SOURCE_PUNCH if punch_at else SOURCE_TRIP_START if start_at else None

            if first_at:
                delay = _minutes(clock_at, first_at)
                status = STATUS_DELAYED if delay is not None and delay > threshold else STATUS_ON_TIME
                pending_minutes = None
            else:
                delay = None
                status = STATUS_NO_COLLECTION
                # Still running today: how long it has been waiting so far.
                pending_minutes = _minutes(clock_at, now) if day == timezone.localdate() else None

            driver_id = next((sid for sid, role in crew if role == ROLE_DRIVER), None)
            operator_id = next((sid for sid, role in crew if role == ROLE_OPERATOR), None)
            plan = plans.get(trip["trip_plan_id"]) or {}

            rows.append({
                "trip_id": trip_id,
                "trip_date": day,
                "trip_status": trip["status"],
                "trip_plan_name": plan.get("display_code") or "",
                "zone_name": zones.get(plan.get("zone_id")) or "",
                "vehicle_no": vehicles.get(trip["vehicle_id"]) or "",
                "driver_id": driver_id or "",
                "driver_name": staff_names.get(driver_id) or "",
                "operator_id": operator_id or "",
                "operator_name": staff_names.get(operator_id) or "",
                "crew": crew,
                "is_first_trip_of_day": is_first_trip,
                "punch_missing": is_first_trip and bool(crew) and punch_at is None,
                "scheduled_time": trip["scheduled_time"],
                "punch_at": _local(punch_at),
                "punch_by_name": staff_names.get(punch_by) or "",
                "trip_start_at": _local(start_at),
                "first_collection_at": _local(first_at),
                "punch_to_start_minutes": _minutes(punch_at, start_at),
                "start_to_first_collection_minutes": _minutes(start_at, first_at),
                "punch_to_first_collection_minutes": _minutes(punch_at, first_at),
                "delay_minutes": delay,
                "delay_measured_from": source,
                "pending_minutes": pending_minutes,
                "status": status,
            })

        # ---------------- aggregates (over every row, before tab/search) ----
        status_counts = defaultdict(int)
        for row in rows:
            status_counts[row["status"]] += 1

        def avg(values):
            values = [v for v in values if v is not None]
            return round(sum(values) / len(values), 1) if values else None

        delays = [r["delay_minutes"] for r in rows if r["delay_minutes"] is not None]
        worst = max(
            (r for r in rows if r["delay_minutes"] is not None),
            key=lambda r: r["delay_minutes"],
            default=None,
        )

        staff_stats = defaultdict(lambda: {
            "roles": set(), "trips": 0, "delayed": 0, "no_collection": 0,
            "punch_missing": 0, "delays": [], "max_delay": None,
        })
        for row in rows:
            for staff_id, role in row["crew"]:
                stats = staff_stats[staff_id]
                stats["roles"].add(role)
                stats["trips"] += 1
                if row["status"] == STATUS_DELAYED:
                    stats["delayed"] += 1
                elif row["status"] == STATUS_NO_COLLECTION:
                    stats["no_collection"] += 1
                if row["punch_missing"]:
                    stats["punch_missing"] += 1
                if row["delay_minutes"] is not None:
                    stats["delays"].append(row["delay_minutes"])
                    stats["max_delay"] = max(stats["max_delay"] or 0, row["delay_minutes"])

        staff_breakdown = sorted(
            (
                {
                    "staff_id": staff_id,
                    "staff_name": staff_names.get(staff_id) or staff_id,
                    "roles": sorted(stats["roles"]),
                    "trips": stats["trips"],
                    "delayed": stats["delayed"],
                    "no_collection": stats["no_collection"],
                    "punch_missing": stats["punch_missing"],
                    "avg_delay_minutes": avg(stats["delays"]),
                    "max_delay_minutes": stats["max_delay"],
                }
                for staff_id, stats in staff_stats.items()
            ),
            key=lambda item: (-item["delayed"], -(item["avg_delay_minutes"] or 0)),
        )

        # ---------------- register (tab + search narrow rows only) ---------
        register = rows
        status_filter = (params.get("status") or "").strip().lower()
        if status_filter in STATUS_FILTERS:
            register = [r for r in register if r["status"] == status_filter]
        search = (params.get("search") or "").strip().lower()
        if search:
            register = [
                r for r in register
                if any(
                    search in (r[field] or "").lower()
                    for field in ("trip_id", "vehicle_no", "driver_name", "operator_name", "trip_plan_name")
                )
            ]
        # Latest day first; within a day, the longest delays on top.
        register = sorted(
            register,
            key=lambda r: (
                r["trip_date"],
                r["delay_minutes"] if r["delay_minutes"] is not None else (r["pending_minutes"] or -1),
            ),
            reverse=True,
        )

        count = len(register)
        if params.get("export") in ("1", "true", "True"):
            page_rows = register
        else:
            limit = min(_positive_int(params.get("limit"), DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
            page = _positive_int(params.get("page"), 1)
            page_rows = register[(page - 1) * limit: page * limit]

        results = [{k: v for k, v in r.items() if k != "crew"} for r in page_rows]

        return Response({
            "period": {"from_date": from_date.isoformat(), "to_date": to_date.isoformat()},
            "threshold_minutes": threshold,
            "kpis": {
                "trips": len(rows),
                "delayed": status_counts[STATUS_DELAYED],
                "on_time": status_counts[STATUS_ON_TIME],
                "no_collection": status_counts[STATUS_NO_COLLECTION],
                "punch_missing": sum(1 for r in rows if r["punch_missing"]),
                "delayed_percent": (
                    round(status_counts[STATUS_DELAYED] * 100 / len(delays), 1) if delays else 0.0
                ),
                "avg_delay_minutes": avg(delays),
                "avg_punch_to_start_minutes": avg(r["punch_to_start_minutes"] for r in rows),
                "avg_start_to_first_collection_minutes": avg(
                    r["start_to_first_collection_minutes"] for r in rows
                ),
                "max_delay_minutes": worst["delay_minutes"] if worst else None,
                "max_delay_trip_id": worst["trip_id"] if worst else None,
            },
            "status_counts": {
                "all": len(rows),
                **{key: status_counts[key] for key in STATUS_FILTERS},
            },
            "staff_breakdown": staff_breakdown,
            "results": results,
            "count": count,
        })

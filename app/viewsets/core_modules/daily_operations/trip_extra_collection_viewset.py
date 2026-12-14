"""Supervisor review of extra-collection requests.

    GET  /api/v1/schedule-operations/extra-collection-requests/?status=Pending
    GET  /api/v1/schedule-operations/extra-collection-requests/?mine=true
    GET  /api/v1/schedule-operations/extra-collection-requests/{id}/
    GET  /api/v1/schedule-operations/extra-collection-requests/eligible-trips/
    POST /api/v1/schedule-operations/extra-collection-requests/   {assignment_id, spare_capacity_kg?, note?, latitude?, longitude?}
    GET  /api/v1/schedule-operations/extra-collection-requests/{id}/nearby-stops/?radius_km=5
    POST /api/v1/schedule-operations/extra-collection-requests/{id}/assign/   {stop_ids: [...], remarks?}
    POST /api/v1/schedule-operations/extra-collection-requests/{id}/decline/  {remarks?}

Requests are raised from the driver app (`operator-mobile/trip-lifecycle/
{id}/extra-collection/`) or here, from the web form (`create`) — by a
supervisor on a crew's behalf, or by a driver using the web. A user who is
crew on any trip today can only pick (and raise for) their own trips; anyone
else gets every open trip in their company/project. Both paths call the same
`extra_collection_service.request_extra_collection`, so the rules match.
Update/destroy are disabled.

Permission screen: "Extra Collection Requests" (schedule-operations) — view to
list, add to raise, edit to assign/decline. Deciding (and reading one request)
also needs ownership, mirroring `TripRetripRequestViewSet`: the requesting
trip's plan supervisor (even across projects, via `mine=true`), a holder of
the grant inside the request's company/project, or a platform superadmin.
"""

from rest_framework import status as http_status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.trip_extra_collection_request import (
    TripExtraCollectionRequest,
)
from app.models.core_modules.schedule_setup.trip_plan import TripPlan
from app.models.superadmin.staff_management.staffcreation import Staffcreation
from app.serializers.core_modules.daily_operations.trip_extra_collection_serializer import (
    TripExtraCollectionRequestSerializer,
)
from app.services import extra_collection_service as service
from app.viewsets.operator_mobile.helpers import find_assignments_for_operator_today
from app.utils.audit_mixin import ActionAuditMixin
from app.utils.filters import (
    ModelFieldQueryFilter,
    ModelFieldSearchFilter,
    SerializerOrderingFilter,
)
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet

_TRUE = ("1", "true", "yes")
_DETAIL_ACTIONS = ("retrieve", "nearby_stops", "manual_stops", "assign", "decline")
SCREEN = "extra-collection-requests"


class TripExtraCollectionRequestViewSet(ActionAuditMixin, CompanyScopedViewSet):
    queryset = TripExtraCollectionRequest.objects.filter(is_deleted=False).order_by("-created_at")
    serializer_class = TripExtraCollectionRequestSerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    http_method_names = ["get", "post", "head", "options"]
    permission_resource = "TripExtraCollectionRequest"

    @staticmethod
    def permission_action_for_request(request, default_action):
        path = request.path.rstrip("/")
        if path.endswith("/assign") or path.endswith("/decline"):
            return "edit"
        return default_action

    def _mine(self):
        return str(self.request.query_params.get("mine") or "").lower() in _TRUE

    def get_queryset(self):
        qs = super().get_queryset()
        params = self.request.query_params
        if self._mine():
            plan_ids = TripPlan.objects.filter(
                supervisor_id=self.request.user.staff_unique_id,
            ).values("unique_id")
            qs = qs.filter(
                assignment_id__in=DailyTripAssignment.objects.filter(
                    trip_plan_id__in=plan_ids
                ).values_list("unique_id", flat=True)
            )
        elif self.action == "list":
            # A driver using the web sees only their own trips' requests.
            own = self._own_trip_ids()
            if own is not None:
                from django.db.models import Q

                qs = qs.filter(
                    Q(assignment_id__in=own)
                    | Q(requested_by_id=getattr(self.request.user, "staff_unique_id", None))
                )
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        assignment = params.get("assignment_id") or params.get("assignment")
        if assignment:
            qs = qs.filter(assignment_id=assignment)
        return qs

    def filter_queryset(self, queryset):
        # Same reasoning as TripRetripRequestViewSet.filter_queryset: a plan's
        # supervisor may sit in another home project, so `mine=true` lists and
        # detail routes skip the home-project narrowing; detail routes check
        # ownership explicitly in `_get_owned`.
        if self.action in _DETAIL_ACTIONS or self._mine():
            for backend in list(self.filter_backends):
                queryset = backend().filter_queryset(self.request, queryset, self)
            return queryset
        return super().filter_queryset(queryset)

    def _get_owned(self):
        extra = self.get_object()
        if self._is_platform_super_admin():
            return extra
        assignment = extra.assignment
        plan = (
            TripPlan.objects.filter(unique_id=assignment.trip_plan_id).first()
            if assignment and assignment.trip_plan_id else None
        )
        me = str(getattr(self.request.user, "staff_unique_id", "") or "")
        if plan is not None and plan.supervisor_id and str(plan.supervisor_id) == me:
            return extra
        permissions = getattr(self.request, "resolved_permissions", {}) or {}
        granted = permissions.get("schedule-operations", {}).get(SCREEN, [])
        needed = "edit" if self.action in ("assign", "decline") else "view"
        if needed in granted and self._scope_to_tenant(
            TripExtraCollectionRequest.objects.filter(pk=extra.pk)
        ).exists():
            return extra
        raise PermissionDenied("You do not supervise this trip plan.")

    def _reviewer(self):
        return self.request.user if isinstance(self.request.user, Staffcreation) else None

    # ── read ──────────────────────────────────────────────────────────

    def retrieve(self, request, *args, **kwargs):
        extra = self._get_owned()
        if extra.is_pending and service.expire_if_due(extra):
            extra.refresh_from_db()
        return Response(self.get_serializer(extra).data)

    @action(detail=True, methods=["get"], url_path="nearby-stops")
    def nearby_stops(self, request, unique_id=None):
        """Pending stops on other open trips today, nearest first."""
        extra = self._get_owned()
        return Response(service.nearby_stops(extra, radius_km=request.query_params.get("radius_km")))

    def _allow_other_supervisors(self):
        if self._is_platform_super_admin():
            return True
        permissions = getattr(self.request, 'resolved_permissions', {}) or {}
        return 'edit' in permissions.get('schedule-operations', {}).get(SCREEN, [])

    @action(detail=True, methods=['get'], url_path='manual-stops')
    def manual_stops(self, request, unique_id=None):
        from app.services.manual_extra_collection import candidates
        extra = self._get_owned()
        try:
            page = max(1, int(request.query_params.get('page', 1)))
        except (ValueError, TypeError):
            return Response({'detail': 'Invalid page.'}, status=400)
        return Response(candidates(
            extra, reviewer=self._reviewer(), allow_other_supervisors=self._allow_other_supervisors(),
            area=request.query_params.get('area', ''), ward=request.query_params.get('ward', ''),
            query=request.query_params.get('term', '').strip(), page=page,
            show_unavailable=request.query_params.get('show_unavailable') == 'true',
        ))

    # ── decide ────────────────────────────────────────────────────────

    def _decide(self, fn, **kwargs):
        extra = self._get_owned()
        try:
            decided = fn(extra, reviewed_by=self._reviewer(), **kwargs)
        except service.ExtraCollectionUnavailable as exc:
            return Response({"detail": str(exc)}, status=http_status.HTTP_409_CONFLICT)
        except service.ExtraCollectionError as exc:
            return Response({"detail": str(exc)}, status=http_status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(decided).data, status=http_status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="assign")
    def assign(self, request, unique_id=None):
        stop_ids = request.data.get("stop_ids")
        if not isinstance(stop_ids, (list, tuple)) or not stop_ids:
            return Response(
                {"stop_ids": "Select at least one stop to assign."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )
        return self._decide(service.assign_stops, stop_ids=stop_ids, remarks=request.data.get("remarks"), allow_other_supervisors=self._allow_other_supervisors())

    @action(detail=True, methods=["post"], url_path="decline")
    def decline(self, request, unique_id=None):
        return self._decide(service.decline, remarks=request.data.get("remarks"))

    # ── raise (web form) ──────────────────────────────────────────────

    def _own_trip_ids(self):
        """Today's trips the user is crew on, or None if they are not crew
        on any (a supervisor/admin) — then the tenant scope applies."""
        user = self.request.user
        if not isinstance(user, Staffcreation):
            return None
        ids = {trip.unique_id for trip in find_assignments_for_operator_today(user)}
        return ids or None

    def _trip_choices(self):
        from django.utils import timezone

        qs = DailyTripAssignment.objects.filter(
            is_deleted=False,
            trip_date=timezone.localdate(),
            status__in=(DailyTripAssignment.STATUS_SCHEDULED, DailyTripAssignment.STATUS_IN_PROGRESS),
        )
        own = self._own_trip_ids()
        if own is not None:
            return qs.filter(unique_id__in=own)
        qs = self._scope_to_tenant(qs)
        params = self.request.query_params
        if params.get("company_id"):
            qs = qs.filter(company_id=params["company_id"])
        if params.get("project_id"):
            qs = qs.filter(project_id=params["project_id"])
        return qs

    @action(detail=False, methods=["get"], url_path="eligible-trips")
    def eligible_trips(self, request):
        """Today's open trips for the raise form, each with whether a
        request can be raised on it now and, if not, why."""
        trips = list(self._trip_choices().order_by("scheduled_time", "unique_id"))
        pending_requests = set(
            TripExtraCollectionRequest.objects.filter(
                assignment_id__in=[t.unique_id for t in trips],
                status=TripExtraCollectionRequest.STATUS_PENDING,
                is_deleted=False,
            ).values_list("assignment_id", flat=True)
        )
        rows = []
        for trip in trips:
            crew = service._crew_of(trip)
            template = trip.alt_staff_template or trip.staff_template
            driver = template.driver if template else None
            operator = template.operator if template else None
            pending_stops = trip.pending_bin_stops().count() + trip.pending_household_stops().count()
            if trip.status != DailyTripAssignment.STATUS_IN_PROGRESS:
                reason = "Trip has not started yet."
            elif pending_stops:
                reason = f"{pending_stops} stop(s) still to collect on this trip."
            elif trip.unique_id in pending_requests:
                reason = "A request for this trip is already waiting for the supervisor."
            else:
                reason = None
            rows.append({
                "unique_id": trip.unique_id,
                "status": trip.status,
                "scheduled_time": str(trip.scheduled_time)[:5] if trip.scheduled_time else None,
                "vehicle_no": service._vehicle_no(trip),
                "trip_plan_code": getattr(trip.trip_plan, "display_code", None) if trip.trip_plan_id else None,
                "driver_name": getattr(driver, "employee_name", None),
                "operator_name": getattr(operator, "employee_name", None),
                "crew_count": len(crew),
                "pending_stop_count": pending_stops,
                "eligible": reason is None,
                "reason": reason,
            })
        return Response(rows)

    def create(self, request, *args, **kwargs):
        """Web counterpart of the driver app's `trip-lifecycle/{id}/
        extra-collection/` — same service, same rules."""
        assignment_id = str(request.data.get("assignment_id") or "").strip()
        if not assignment_id:
            return Response({"assignment_id": "Select a trip."}, status=http_status.HTTP_400_BAD_REQUEST)
        assignment = self._trip_choices().filter(unique_id=assignment_id).first()
        if assignment is None:
            return Response(
                {"assignment_id": "This trip is not one of today's open trips you can raise a request for."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )
        requester = request.user if isinstance(request.user, Staffcreation) else None
        try:
            extra = service.request_extra_collection(
                assignment,
                requested_by=requester,
                spare_capacity_kg=request.data.get("spare_capacity_kg"),
                note=request.data.get("note"),
                latitude=request.data.get("latitude"),
                longitude=request.data.get("longitude"),
            )
        except service.ExtraCollectionAlreadyPending as exc:
            return Response({"detail": str(exc)}, status=http_status.HTTP_409_CONFLICT)
        except service.ExtraCollectionError as exc:
            return Response({"detail": str(exc)}, status=http_status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(extra).data, status=http_status.HTTP_201_CREATED)

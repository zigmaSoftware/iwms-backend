"""Explicit trip start / end for the driver app.

Ported from the government app's `trip_lifecycle_viewset.py`. Before this, a
trip was started only as a *side effect* of the first bin scan
(`scan_bin_viewset._ensure_assignment_in_progress`), so a household trip was
never started at all — and ended only if every stop happened to resolve,
which a `Skipped` / collect-later stop makes impossible. Nothing auto-closed
trips, so those sat `In Progress` forever.

    POST /api/v1/operator-mobile/trip-lifecycle/{unique_id}/start/
    POST /api/v1/operator-mobile/trip-lifecycle/{unique_id}/end/
    GET  /api/v1/operator-mobile/trip-lifecycle/{unique_id}/extra-collection/
    POST /api/v1/operator-mobile/trip-lifecycle/{unique_id}/extra-collection/

`end` is the interesting one: with stops left it does NOT close the trip. It
raises a `TripRetripRequest` (mandatory reason) for a supervisor to decide,
and the trip stays In Progress until they do — see
`app/services/retrip_service.py`.

`extra-collection` is the other direction: every stop is done but the vehicle
still has room, so the crew asks the supervisor for nearby stops from other
trips (POST), and polls the answer (GET) — Assigned (new stops are on this
trip), Not Assigned / Expired (go to the plant for weighment). See
`app/services/extra_collection_service.py`.
"""

from django.utils import timezone
from rest_framework import status as http_status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.trip_retrip_request import TripRetripRequest
from app.permissions.operator_permission import IsOperatorRole
from app.serializers.operator_mobile.trip_today_serializer import MyTripTodaySerializer
from app.services import extra_collection_service, retrip_service
from app.utils.audit_mixin import ActionAuditMixin
from app.viewsets.operator_mobile.helpers import (
    OperatorFlowError,
    _effective_extra_operator_ids,
    _effective_staff_q,
    resolve_operator_staff,
)


class TripLifecycleViewSet(ActionAuditMixin, viewsets.ViewSet):
    """Driver-initiated start / end for one of *their own* trips today."""

    permission_classes = [IsOperatorRole]
    permission_resource = "DailyTripAssignment"

    @staticmethod
    def permission_action_for_request(request, default_action):
        return "edit"

    # ------------------------------------------------------------------
    def _resolve_own_assignment(self, request, unique_id):
        """The trip must be today's and this crew's own — by id, regardless of
        its current status.

        Deliberately does NOT reuse `find_active_assignment_for_operator`
        (the home-page feed): that helper is about picking the CURRENT trip
        to scan against, but start/end need to resolve a Completed/Cancelled
        trip by id too, in order to return the accurate `ALREADY_ENDED` /
        `TRIP_CANCELLED` 409 below, instead of a generic 404 that reads like
        the trip was never the driver's.
        """
        operator = resolve_operator_staff(request.user)
        today = timezone.localdate()

        try:
            assignment = DailyTripAssignment.objects.get(
                unique_id=unique_id, trip_date=today, is_deleted=False,
            )
        except DailyTripAssignment.DoesNotExist:
            raise OperatorFlowError(
                "TRIP_NOT_YOURS",
                "This trip is not assigned to you today.",
                http_status=404,
            )

        is_effective_crew = DailyTripAssignment.objects.filter(
            unique_id=unique_id,
        ).filter(_effective_staff_q(operator)).exists()
        if not is_effective_crew:
            is_effective_crew = operator.staff_unique_id in (
                _effective_extra_operator_ids(assignment) or []
            )
        if not is_effective_crew:
            raise OperatorFlowError(
                "TRIP_NOT_YOURS",
                "This trip is not assigned to you today.",
                http_status=404,
            )

        return operator, assignment

    def _trip_payload(self, request, assignment):
        assignment.refresh_from_db()
        return MyTripTodaySerializer(assignment, context={"request": request}).data

    # ------------------------------------------------------------------
    @action(detail=True, methods=["post"], url_path="start")
    def start(self, request, pk=None):
        try:
            _, assignment = self._resolve_own_assignment(request, pk)
        except OperatorFlowError as exc:
            return Response({"code": exc.code, "detail": exc.message}, status=exc.http_status)

        if assignment.status == DailyTripAssignment.STATUS_COMPLETED:
            return Response(
                {"code": "ALREADY_ENDED", "detail": "This trip has already been completed."},
                status=http_status.HTTP_409_CONFLICT,
            )
        if assignment.status == DailyTripAssignment.STATUS_CANCELLED:
            return Response(
                {"code": "TRIP_CANCELLED", "detail": "This trip was cancelled."},
                status=http_status.HTTP_409_CONFLICT,
            )
        if assignment.status == DailyTripAssignment.STATUS_EXPIRED:
            return Response(
                {"code": "TRIP_EXPIRED", "detail": "This trip expired at the end of its service day."},
                status=http_status.HTTP_409_CONFLICT,
            )
        if assignment.blocked_by_vehicle_breakdown():
            return Response(
                {
                    "code": "VEHICLE_BREAKDOWN",
                    "detail": "This vehicle is under breakdown. Contact your supervisor.",
                },
                status=http_status.HTTP_409_CONFLICT,
            )
        # Same rule as the web status change: one trip at a time per vehicle
        # and crew, in scheduled order. A trip already running is never blocked.
        blocker = assignment.collection_blocking_assignment()
        if blocker:
            label = getattr(blocker.trip_plan, "display_code", None) or blocker.unique_id
            return Response(
                {
                    "code": "TRIP_BLOCKED",
                    "detail": f"Finish trip {label} first.",
                    "blocking_assignment_id": blocker.unique_id,
                },
                status=http_status.HTTP_409_CONFLICT,
            )

        # Idempotent by design: re-starting an already-running trip is a
        # success, not an error, so a flaky network can't strand the driver.
        started = assignment.mark_started()
        return Response(
            {"started": started, "trip": self._trip_payload(request, assignment)},
            status=http_status.HTTP_200_OK,
        )

    # ------------------------------------------------------------------
    @action(detail=True, methods=["post"], url_path="end")
    def end(self, request, pk=None):
        try:
            operator, assignment = self._resolve_own_assignment(request, pk)
        except OperatorFlowError as exc:
            return Response({"code": exc.code, "detail": exc.message}, status=exc.http_status)

        if assignment.status == DailyTripAssignment.STATUS_COMPLETED:
            return Response(
                {"code": "ALREADY_ENDED", "detail": "This trip has already been completed."},
                status=http_status.HTTP_409_CONFLICT,
            )
        if assignment.status == DailyTripAssignment.STATUS_CANCELLED:
            return Response(
                {"code": "TRIP_CANCELLED", "detail": "This trip was cancelled."},
                status=http_status.HTTP_409_CONFLICT,
            )

        existing = TripRetripRequest.objects.filter(
            assignment_id=assignment.unique_id, status=TripRetripRequest.STATUS_PENDING
        ).first()
        if existing is not None:
            retrip_service.expire_retrip_if_due(existing)
            existing.refresh_from_db()
        if existing is not None and existing.is_pending:
            return Response(
                {
                    "code": "RETRIP_PENDING",
                    "detail": "A Re-Trip request for this trip is already awaiting approval.",
                    "retrip_request": _serialize_request(existing),
                },
                status=http_status.HTTP_409_CONFLICT,
            )

        pending_bins = assignment.pending_bin_stops().count()
        pending_households = assignment.pending_household_stops().count()

        # Clean finish — nothing outstanding, close it here and now.
        if not pending_bins and not pending_households:
            # The crew chose to finish instead of waiting for extra stops.
            extra_collection_service.cancel_pending_for_trip(
                assignment, reason="The driver ended the trip before a decision."
            )
            assignment.mark_ended()
            return Response(
                {"ended": True, "trip": self._trip_payload(request, assignment)},
                status=http_status.HTTP_200_OK,
            )

        # Stops remain → the driver must justify cutting the trip short, and a
        # supervisor decides what happens to the leftovers. Both "no reason
        # yet" and "reason not good enough" answer REASON_REQUIRED, which
        # older app builds already prompt on; `reason_codes` lets newer ones
        # offer the categories.
        def reason_required(detail):
            return Response(
                {
                    "code": "REASON_REQUIRED",
                    "detail": detail,
                    "pending_bin_count": pending_bins,
                    "pending_household_count": pending_households,
                    "reason_codes": retrip_service.reason_code_options(),
                },
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        reason = str(request.data.get("reason") or "").strip()
        reason_code = str(request.data.get("reason_code") or "").strip()
        if not reason and not reason_code:
            return reason_required(
                "Enter a reason to request the next trip for the remaining stops."
            )

        try:
            retrip = retrip_service.request_retrip(
                assignment, requested_by=operator, reason=reason, reason_code=reason_code
            )
        except retrip_service.RetripReasonInvalid as exc:
            return reason_required(str(exc))
        except retrip_service.RetripAlreadyPending as exc:
            # Lost a race with a second tap / a web request raised just now.
            return Response(
                {
                    "code": "RETRIP_PENDING",
                    "detail": str(exc),
                    "retrip_request": _serialize_request(exc.request),
                },
                status=http_status.HTTP_409_CONFLICT,
            )
        except retrip_service.RetripNotAllowed as exc:
            code = (
                "TRIP_NOT_STARTED"
                if assignment.status == DailyTripAssignment.STATUS_SCHEDULED
                else "TRIP_CLOSED"
            )
            return Response(
                {"code": code, "detail": str(exc)},
                status=http_status.HTTP_409_CONFLICT,
            )
        return Response(
            {
                "ended": False,
                "retrip_requested": True,
                "retrip_request": _serialize_request(retrip),
                "trip": self._trip_payload(request, assignment),
            },
            status=http_status.HTTP_201_CREATED,
        )


    # ------------------------------------------------------------------
    @action(detail=True, methods=["get", "post"], url_path="extra-collection")
    def extra_collection(self, request, pk=None):
        """GET: the trip's latest extra-collection request (or null).
        POST {spare_capacity_kg?, note?, latitude?, longitude?}: ask the
        supervisor for nearby stops; every stop on this trip must be done."""
        try:
            operator, assignment = self._resolve_own_assignment(request, pk)
        except OperatorFlowError as exc:
            return Response({"code": exc.code, "detail": exc.message}, status=exc.http_status)

        if request.method == "GET":
            latest = extra_collection_service.latest_request_for(assignment)
            return Response(
                {"extra_collection_request": _serialize_extra(latest) if latest else None},
                status=http_status.HTTP_200_OK,
            )

        if assignment.status == DailyTripAssignment.STATUS_COMPLETED:
            return Response(
                {"code": "ALREADY_ENDED", "detail": "This trip has already been completed."},
                status=http_status.HTTP_409_CONFLICT,
            )
        if assignment.status == DailyTripAssignment.STATUS_CANCELLED:
            return Response(
                {"code": "TRIP_CANCELLED", "detail": "This trip was cancelled."},
                status=http_status.HTTP_409_CONFLICT,
            )

        data = request.data
        try:
            extra = extra_collection_service.request_extra_collection(
                assignment,
                requested_by=operator,
                spare_capacity_kg=data.get("spare_capacity_kg"),
                note=data.get("note"),
                latitude=data.get("latitude"),
                longitude=data.get("longitude"),
            )
        except extra_collection_service.ExtraCollectionAlreadyPending as exc:
            return Response(
                {
                    "code": "EXTRA_COLLECTION_PENDING",
                    "detail": str(exc),
                    "extra_collection_request": _serialize_extra(exc.request),
                },
                status=http_status.HTTP_409_CONFLICT,
            )
        except extra_collection_service.ExtraCollectionNotAllowed as exc:
            if assignment.status == DailyTripAssignment.STATUS_SCHEDULED:
                code = "TRIP_NOT_STARTED"
            elif assignment.has_pending_stops():
                code = "STOPS_PENDING"
            else:
                code = "EXTRA_COLLECTION_NOT_ALLOWED"
            return Response({"code": code, "detail": str(exc)}, status=http_status.HTTP_400_BAD_REQUEST)
        return Response(
            {"extra_collection_request": _serialize_extra(extra)},
            status=http_status.HTTP_201_CREATED,
        )


def _serialize_extra(extra):
    return {
        "unique_id": extra.unique_id,
        "assignment_id": extra.assignment_id,
        "status": extra.status,
        "spare_capacity_kg": extra.spare_capacity_kg,
        "note": extra.note,
        "created_at": extra.created_at.isoformat() if extra.created_at else None,
        "expires_at": extra.expires_at.isoformat() if extra.expires_at else None,
        "reviewed_at": extra.reviewed_at.isoformat() if extra.reviewed_at else None,
        "review_remarks": extra.review_remarks,
        "assigned_stops": extra.assigned_stops or [],
        # What the app should tell the crew to do next.
        "next_action": {
            extra.STATUS_PENDING: "wait",
            extra.STATUS_ASSIGNED: "collect_assigned_stops",
            extra.STATUS_NOT_ASSIGNED: "weighment",
            extra.STATUS_EXPIRED: "weighment",
        }.get(extra.status),
    }


def _serialize_request(retrip):
    return {
        "unique_id": retrip.unique_id,
        "status": retrip.status,
        "reason_code": retrip.reason_code,
        "reason": retrip.reason,
        "pending_bin_count": retrip.pending_bin_count,
        "pending_household_count": retrip.pending_household_count,
        "created_at": retrip.created_at.isoformat() if retrip.created_at else None,
        "expires_at": retrip.expires_at.isoformat() if retrip.expires_at else None,
        "reviewed_at": retrip.reviewed_at.isoformat() if retrip.reviewed_at else None,
        "review_remarks": retrip.review_remarks,
        "new_assignment_id": retrip.new_assignment_id,
    }

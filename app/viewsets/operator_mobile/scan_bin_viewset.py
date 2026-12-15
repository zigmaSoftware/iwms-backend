from decimal import Decimal

from django.db import transaction
from rest_framework import status, viewsets
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import (
    DailyTripCollectionPoint,
)
from app.models.core_modules.daily_operations.daily_trip_log import DailyTripLog
from app.permissions.operator_permission import IsOperatorRole
from app.utils.audit_mixin import ActionAuditMixin
from app.serializers.operator_mobile.scan_serializers import (
    ScanBinRequestSerializer,
)
from app.viewsets.operator_mobile.helpers import (
    OperatorFlowError,
    _staff_owns_assignment,
    build_scan_context,
    lock_stop_for_write,
    progress_payload,
    require_trip_started,
    resolve_operator_staff,
    resolve_bin_from_qr,
    serialize_assignment_brief,
    serialize_bin_brief,
    serialize_cp_brief,
    serialize_trip_cp_brief,
)


class ScanBinViewSet(ActionAuditMixin, viewsets.ViewSet):
    """POST /api/v1/operator-mobile/scan-bin/"""

    permission_classes = [IsOperatorRole]
    permission_resource = "BinCollectionEvent"
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def create(self, request):
        serializer = ScanBinRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data

        try:
            operator = resolve_operator_staff(request.user)
            submission_id = payload.get("client_submission_id")
            if submission_id:
                saved = BinCollectionEvent.objects.filter(
                    client_submission_id=submission_id, is_deleted=False,
                ).first()
                if saved:
                    assignment = DailyTripAssignment.objects.filter(
                        unique_id=saved.trip_assignment_id, is_deleted=False,
                    ).first()
                    if not assignment or not _staff_owns_assignment(assignment, operator):
                        return Response({"code": "TRIP_NOT_YOURS", "detail": "This submission is not on your trip."}, status=403)
                    bin_obj = resolve_bin_from_qr(payload["bin_qr"])
                    if saved.bin_id != bin_obj.unique_id:
                        return Response({"code": "SUBMISSION_ID_REUSED", "detail": "This submission ID belongs to another bin."}, status=409)
                    stop = DailyTripCollectionPoint.objects.filter(
                        unique_id=saved.trip_collection_point_id, is_deleted=False,
                    ).first()
                    if stop is None:
                        return Response({"code": "STOP_NOT_FOUND", "detail": "The saved stop is no longer available."}, status=409)
                    return self._receipt(request, assignment, stop, bin_obj, saved, already_saved=True)
            ctx = build_scan_context(payload["bin_qr"], operator)
        except OperatorFlowError as exc:
            return Response(
                {"code": exc.code, "detail": exc.message},
                status=exc.http_status,
            )

        action = payload["action"]
        weight = payload.get("weight_kg")
        vehicle = ctx.assignment.vehicle
        # `weight is not None` guard is load-bearing: weight_kg is optional on
        # a collect, and Decimal(None) raises TypeError — without this the
        # whole scan 500s the moment a driver collects without a weight.
        if (
            action == ScanBinRequestSerializer.ACTION_COLLECT
            and weight is not None
            and vehicle
            and vehicle.capacity
            and Decimal(weight) > Decimal(vehicle.capacity)
        ):
            return Response(
                {
                    "code": "WEIGHT_EXCEEDS_CAPACITY",
                    "detail": (
                        f"Weight {weight} kg exceeds vehicle capacity "
                        f"{vehicle.capacity} kg."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                # Re-check under row locks: a Re-Trip approval may have
                # carried this stop over since the context was built.
                ctx.trip_cp = lock_stop_for_write(ctx.assignment, ctx.trip_cp)
                # Driver must have pressed "Start Trip" first — see
                # trip_lifecycle_viewset.py. Replaces the old implicit
                # auto-start-on-first-scan behaviour.
                require_trip_started(ctx.assignment)

                if action == ScanBinRequestSerializer.ACTION_COLLECT:
                    ctx.trip_cp.mark_collected(
                        weight_kg=weight,
                        collected_by=operator.staff_unique_id,
                    )
                    event_status = BinCollectionEvent.STATUS_COLLECTED
                    event_weight = weight
                    status_reason = None
                else:
                    if action == ScanBinRequestSerializer.ACTION_COLLECT_LATER:
                        cp_status = DailyTripCollectionPoint.STATUS_SKIPPED
                        event_status = BinCollectionEvent.STATUS_COLLECT_LATER
                    else:
                        cp_status = DailyTripCollectionPoint.STATUS_MISSED
                        event_status = BinCollectionEvent.STATUS_NOT_COLLECTED

                    status_reason = payload["status_reason"]
                    ctx.trip_cp.mark_status(
                        status=cp_status,
                        reason=status_reason,
                        latitude=payload.get("latitude"),
                        longitude=payload.get("longitude"),
                    )
                    event_weight = Decimal("0.00")

                event = self._create_event(
                    ctx=ctx,
                    action=action,
                    event_status=event_status,
                    weight=event_weight,
                    latitude=payload.get("latitude"),
                    longitude=payload.get("longitude"),
                    notes=payload.get("notes"),
                    status_reason=status_reason,
                    evidence_image=payload.get("evidence_image"),
                    after_image=payload.get("after_image"),
                    client_submission_id=submission_id,
                )

                ctx.assignment.refresh_from_db()
                progress = progress_payload(ctx.assignment)
                if progress["completed"]:
                    self._upsert_trip_log(ctx.assignment, operator)
        except OperatorFlowError as exc:
            return Response(
                {"code": exc.code, "detail": exc.message},
                status=exc.http_status,
            )

        ctx.trip_cp.refresh_from_db()

        return self._receipt(request, ctx.assignment, ctx.trip_cp, ctx.bin, event)

    def _receipt(self, request, assignment, stop, bin_obj, event, already_saved=False):
        return Response({
            "bin": serialize_bin_brief(bin_obj, request=request),
            "collection_point": serialize_cp_brief(bin_obj.collection_point_id),
            "trip_collection_point": serialize_trip_cp_brief(stop),
            "assignment": serialize_assignment_brief(assignment),
            "trip_progress": progress_payload(assignment),
            "already_saved": already_saved,
            "event": {
                "unique_id": event.unique_id,
                "event_at": event.created_at.isoformat(),
                "event_type": event.status,
                "collection_time": event.collection_time.isoformat() if event.collection_time else None,
                "collected_weight_kg": str(event.collected_weight_kg) if event.collected_weight_kg is not None else None,
                "status_reason": event.status_reason,
                "evidence_image_url": request.build_absolute_uri(event.status_evidence_image.url) if event.status_evidence_image else None,
                "after_image_url": request.build_absolute_uri(event.after_image.url) if event.after_image else None,
            },
        }, status=status.HTTP_200_OK if already_saved else status.HTTP_201_CREATED)

    def _create_event(
        self,
        *,
        ctx,
        action,
        event_status,
        weight,
        latitude,
        longitude,
        notes,
        status_reason,
        evidence_image,
        after_image=None,
        client_submission_id=None,
    ):
        event_notes = notes
        if action != ScanBinRequestSerializer.ACTION_COLLECT and not event_notes:
            event_notes = status_reason

        ward = ctx.assignment.wards.first()
        return BinCollectionEvent.objects.create(
            company_id=ctx.assignment.company_id,
            project_id=ctx.assignment.project_id,
            trip_assignment_id=ctx.assignment.unique_id,
            trip_collection_point_id=ctx.trip_cp.unique_id,
            collection_point_id=ctx.bin.collection_point_id,
            bin_id=ctx.bin.unique_id,
            # Nullable: zone/ward-scoped trips carry no panchayat.
            panchayat_id=ctx.assignment.panchayat_id,
            ward_id=getattr(ward, "unique_id", None),
            zone_id=getattr(ward, "zone_id", None),
            waste_type_id=ctx.bin.wastetype_id,
            vehicle_id=ctx.assignment.vehicle_id,
            status=event_status,
            status_reason=status_reason,
            collected_weight_kg=weight,
            driver_latitude=latitude,
            driver_longitude=longitude,
            notes=event_notes,
            status_evidence_image=evidence_image,
            after_image=after_image,
            client_submission_id=client_submission_id,
        )

    def _upsert_trip_log(self, assignment: DailyTripAssignment, operator):
        children = assignment.trip_collection_points.filter(is_deleted=False)
        total_weight = sum(
            (c.collected_weight_kg or Decimal("0")) for c in children
        )

        existing = DailyTripLog.objects.filter(
            trip_assignment_id=assignment.unique_id
        ).first()
        # Collection completion creates an unverified log. Approval is a
        # separate supervisor step, including when weighing happens later.
        log_status = DailyTripLog.LOG_STATUS_UNVERIFIED
        remarks = (
            "Auto-generated from operator-mobile completion."
            if total_weight > 0
            else "Auto-generated from operator-mobile completion; no collected bin weight."
        )
        if existing:
            # A verified log is read-only; don't fail the scan trying to update it.
            if existing.log_status == DailyTripLog.LOG_STATUS_VERIFIED:
                return
            existing.collected_weight_kg = total_weight
            existing.log_status = log_status
            existing.remarks = existing.remarks or remarks
            existing.save()
            return

        DailyTripLog.objects.create(
            trip_assignment_id=assignment.unique_id,
            collected_weight_kg=total_weight,
            log_status=log_status,
            remarks=remarks,
        )

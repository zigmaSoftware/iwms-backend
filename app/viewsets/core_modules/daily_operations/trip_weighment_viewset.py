import re
from datetime import timedelta

from rest_framework import status
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.trip_weighment import TripWeighment
from app.serializers.core_modules.daily_operations.trip_weighment_serializer import (
    TripWeighmentCreateSerializer,
    TripWeighmentSerializer,
)
from app.services import trip_weighment_service, weighbridge_ocr_service
from app.utils.audit_mixin import ActionAuditMixin
from app.utils.filters import (
    ModelFieldQueryFilter,
    ModelFieldSearchFilter,
    SerializerOrderingFilter,
)
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


def _plate(vehicle_no):
    """'TN 38 AB-1234' -> 'TN38AB1234' for comparing number plates."""
    return re.sub(r"[^A-Z0-9]", "", str(vehicle_no).upper())


class TripWeighmentViewSet(ActionAuditMixin, CompanyScopedViewSet):
    """Weighbridge weighments of a trip's secondary bins.

    - GET  trip-state/?trip_assignment_id=…  what the form shows: previous
      weighment, bins still to weigh.
    - POST read-slip/                        read a slip photo with Gemini (OCR)
                                             to prefill the form; saves nothing.
    - POST /                                 record a weighment and split it.
    - PATCH /{id}/                           edit (latest: everything, re-split;
                                             earlier: slip details only).
    - DELETE /{id}/                          undo the trip's latest weighment.

    trip-state also takes exclude_weighment_id=…: the state as if that
    weighment did not exist, which is what its edit form starts from.
    """

    serializer_class = TripWeighmentSerializer
    lookup_field = "unique_id"
    permission_resource = "TripWeighment"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    # read-slip only reads a photo; it changes no data, so it is not audited.
    AUDIT_SKIP_ACTIONS = ActionAuditMixin.AUDIT_SKIP_ACTIONS | {"read_slip"}

    @staticmethod
    def permission_action_for_request(request, default_action):
        # read-slip is a POST but saves nothing: from the edit form
        # (?weighment_id=…) it needs "edit", from the new entry form "add".
        if request.method == "POST" and request.path.rstrip("/").endswith("/read-slip"):
            return "edit" if request.GET.get("weighment_id") else "add"
        return default_action
    # Multipart so the weighbridge slip photo can be uploaded with the entry.
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["weighed_at", "trip_date", "net_weight_kg", "created_at"]
    search_fields = ["unique_id", "trip_assignment_id", "ticket_no", "weighbridge_name"]

    def get_queryset(self):
        queryset = TripWeighment.objects.filter(is_deleted=False).prefetch_related("allocations")
        params = self.request.query_params
        if params.get("trip_assignment_id"):
            queryset = queryset.filter(trip_assignment_id=params["trip_assignment_id"])
        if params.get("weighment_type"):
            queryset = queryset.filter(weighment_type=params["weighment_type"])
        if params.get("trip_date"):
            queryset = queryset.filter(trip_date=params["trip_date"])
        if params.get("date_from"):
            queryset = queryset.filter(trip_date__gte=params["date_from"])
        if params.get("date_to"):
            queryset = queryset.filter(trip_date__lte=params["date_to"])
        return queryset

    # ------------------------------------------------------------------

    def _tenant_ids(self):
        """(company_id, project_id) the caller is limited to; (None, None)
        for a platform super admin, who may weigh any trip."""
        if self._is_platform_super_admin():
            return None, None
        company = self._company()
        project = self._project()
        return (
            getattr(company, "unique_id", company),
            getattr(project, "unique_id", project) if project else None,
        )

    def _scoped_assignment(self, trip_assignment_id):
        if not trip_assignment_id:
            raise ValidationError({"trip_assignment_id": "This field is required."})
        assignments = self._scope_to_tenant(DailyTripAssignment.objects.filter(is_deleted=False))
        assignment = assignments.filter(unique_id=trip_assignment_id).first()
        if not assignment:
            raise ValidationError({"trip_assignment_id": "Trip not found."})
        return assignment

    @action(detail=False, methods=["post"], url_path="read-slip")
    def read_slip(self, request):
        """Read a weighbridge slip photo with Gemini and return the values to
        prefill the form. Saves nothing; the photo is uploaded again with
        the entry. Optional trip_assignment_id: also flags a slip whose
        vehicle number is not the trip's vehicle."""
        image = request.FILES.get("slip_image")
        if not image:
            raise ValidationError({"slip_image": "Upload a photo of the weighbridge slip."})
        try:
            result = weighbridge_ocr_service.read_weighbridge_slip(image.read(), image.content_type)
        except weighbridge_ocr_service.WeighbridgeOcrError as exc:
            raise ValidationError({"detail": str(exc)})

        trip_id = request.data.get("trip_assignment_id")
        if trip_id:
            assignment = self._scoped_assignment(trip_id)
            slip_vehicle = result["data"].get("vehicle_no")
            trip_vehicle = getattr(getattr(assignment, "vehicle", None), "vehicle_no", None)
            if slip_vehicle and trip_vehicle and _plate(trip_vehicle) != _plate(slip_vehicle):
                result["warnings"].append(
                    f"Slip vehicle {slip_vehicle} does not match this trip's vehicle {trip_vehicle}."
                )
            # A weighment is on the trip day, or just after midnight for a late trip.
            slip_date = str(result["data"].get("weighed_at") or "")[:10]
            trip_date = assignment.trip_date
            if slip_date and trip_date:
                allowed = {trip_date.isoformat(), (trip_date + timedelta(days=1)).isoformat()}
                if slip_date not in allowed:
                    result["warnings"].append(
                        f"Slip date {slip_date} is not the trip date {trip_date.isoformat()}. "
                        "Check 'Weighed At' before saving."
                    )
        return Response(result)

    @action(detail=False, methods=["get"], url_path="trip-state")
    def trip_state(self, request):
        assignment = self._scoped_assignment(request.query_params.get("trip_assignment_id"))
        exclude = request.query_params.get("exclude_weighment_id")
        if exclude and not TripWeighment.objects.filter(
            pk=exclude, trip_assignment_id=assignment.unique_id, is_deleted=False,
        ).exists():
            raise ValidationError({"exclude_weighment_id": "Not a weighment of this trip."})
        return Response(trip_weighment_service.weighing_state(assignment, exclude=exclude or None))

    def create(self, request, *args, **kwargs):
        payload = TripWeighmentCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data

        assignment = self._scoped_assignment(data["trip_assignment_id"])
        company_id, project_id = self._tenant_ids()
        account = self._get_account()
        weighment = trip_weighment_service.create_weighment(
            trip_assignment_id=assignment.unique_id,
            data=data,
            company_id=company_id,
            project_id=project_id,
            created_by_id=getattr(account, "account_id", None),
        )
        return Response(
            TripWeighmentSerializer(weighment, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()  # tenant-scoped lookup
        payload = TripWeighmentCreateSerializer(data=request.data, partial=True)
        payload.is_valid(raise_exception=True)
        data = dict(payload.validated_data)
        data.pop("trip_assignment_id", None)  # a weighment cannot move to another trip
        account = self._get_account()
        weighment = trip_weighment_service.update_weighment(
            instance, data, updated_by_id=getattr(account, "account_id", None),
        )
        weighment.refresh_from_db()
        return Response(TripWeighmentSerializer(weighment, context=self.get_serializer_context()).data)

    def perform_destroy(self, instance):
        trip_weighment_service.delete_weighment(instance, deleted_by=self._get_account())

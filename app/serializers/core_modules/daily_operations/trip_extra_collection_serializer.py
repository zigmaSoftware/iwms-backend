from django.utils import timezone
from rest_framework import serializers

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.trip_extra_collection_request import (
    TripExtraCollectionRequest,
)
from app.models.core_modules.schedule_setup.trip_plan import TripPlan
from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
from app.models.superadmin.staff_management.staffcreation import Staffcreation
from app.services.extra_collection_service import deadline_for
from app.utils.related_prefetch import cached_related, prefetch_related_rows, related

REQUEST_LOOKUPS = {
    "assignment": (DailyTripAssignment, "assignment_id"),
    "requested_by": (Staffcreation, "requested_by_id", "staff_unique_id"),
    "reviewed_by": (Staffcreation, "reviewed_by_id", "staff_unique_id"),
}
ASSIGNMENT_LOOKUPS = {
    "trip_plan": (TripPlan, "trip_plan_id"),
    "vehicle": (VehicleCreation, "vehicle_id"),
}


class TripExtraCollectionListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        instances = list(data.all() if hasattr(data, "all") else data)
        rows = prefetch_related_rows(instances, REQUEST_LOOKUPS)
        prefetch_related_rows(list(rows["assignment"].values()), ASSIGNMENT_LOOKUPS)
        return super().to_representation(instances)


class TripExtraCollectionRequestSerializer(serializers.ModelSerializer):
    assignment_unique_id = serializers.CharField(source="assignment_id", read_only=True)
    trip_date = serializers.DateField(source="_assignment_row.trip_date", read_only=True, default=None)
    assignment_status = serializers.CharField(source="_assignment_row.status", read_only=True, default=None)
    vehicle_no = serializers.SerializerMethodField()
    trip_plan_code = serializers.SerializerMethodField()
    requested_by_name = serializers.CharField(
        source="_requested_by_row.employee_name", read_only=True, default=None
    )
    reviewed_by_name = serializers.CharField(
        source="_reviewed_by_row.employee_name", read_only=True, default=None
    )
    time_remaining_seconds = serializers.SerializerMethodField()

    class Meta:
        model = TripExtraCollectionRequest
        fields = "__all__"
        read_only_fields = ["unique_id", "created_at", "updated_at"]
        list_serializer_class = TripExtraCollectionListSerializer

    def to_representation(self, instance):
        instance._assignment_row = cached_related(instance, "assignment")
        instance._requested_by_row = cached_related(instance, "requested_by")
        instance._reviewed_by_row = cached_related(instance, "reviewed_by")
        return super().to_representation(instance)

    def get_vehicle_no(self, obj):
        assignment = cached_related(obj, "assignment")
        if assignment is None or not assignment.vehicle_id:
            return None
        return getattr(related(assignment, "vehicle", VehicleCreation, "vehicle_id"), "vehicle_no", None)

    def get_trip_plan_code(self, obj):
        assignment = cached_related(obj, "assignment")
        if assignment is None or not assignment.trip_plan_id:
            return None
        return getattr(related(assignment, "trip_plan", TripPlan, "trip_plan_id"), "display_code", None)

    def get_time_remaining_seconds(self, obj):
        if not obj.is_pending:
            return 0
        return max(0, int((deadline_for(obj) - timezone.now()).total_seconds()))

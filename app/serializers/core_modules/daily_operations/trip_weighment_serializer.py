from rest_framework import serializers

from app.serializers.company_projects.tenancy import TenancyReadSerializerMixin
from app.serializers.evidence_image import EvidenceImageField, absolute_image_url

from app.models.core_modules.daily_operations.trip_weighment import (
    TripWeighment,
    TripWeighmentAllocation,
)


class TripWeighmentAllocationSerializer(serializers.ModelSerializer):
    collection_point_name = serializers.SerializerMethodField()
    bin_name = serializers.SerializerMethodField()
    waste_type_name = serializers.SerializerMethodField()

    class Meta:
        model = TripWeighmentAllocation
        fields = [
            "trip_collection_point_id",
            "collection_point_id",
            "collection_point_name",
            "bin_id",
            "bin_name",
            "waste_type_name",
            "allocated_weight_kg",
            "previous_weight_kg",
            "kept_existing_weight",
        ]

    def get_collection_point_name(self, obj):
        from app.models.core_modules.schedule_setup.collection_point import Collection_point
        cp = Collection_point.objects.filter(unique_id=obj.collection_point_id).only("cp_name").first()
        return cp.cp_name if cp else None

    def _bin(self, obj):
        from app.models.masters.waste_masters.bins import Bins
        if not hasattr(obj, "_bin_cache"):
            obj._bin_cache = Bins.objects.filter(unique_id=obj.bin_id).only("bin_name", "wastetype_id").first()
        return obj._bin_cache

    def get_bin_name(self, obj):
        b = self._bin(obj)
        return b.bin_name if b else None

    def get_waste_type_name(self, obj):
        from app.services.trip_weighment_service import waste_type_name
        b = self._bin(obj)
        return waste_type_name(b.wastetype_id) if b else None


class TripWeighmentSerializer(TenancyReadSerializerMixin, serializers.ModelSerializer):
    """Read shape for the list/detail. Writes go through
    TripWeighmentCreateSerializer + trip_weighment_service."""

    weighment_type_display = serializers.CharField(source="get_weighment_type_display", read_only=True)
    vehicle_no = serializers.SerializerMethodField()
    allocations = TripWeighmentAllocationSerializer(many=True, read_only=True)
    slip_image_url = serializers.SerializerMethodField()
    waste_types = serializers.SerializerMethodField()
    # Only the trip's latest weighment can have its weight/bins edited or be deleted.
    is_latest = serializers.SerializerMethodField()
    created_by = serializers.CharField(source="created_by_id", read_only=True)

    class Meta:
        model = TripWeighment
        fields = [
            "unique_id",
            "company_id",
            "company_name",
            "project_id",
            "project_name",
            "trip_assignment_id",
            "trip_date",
            "vehicle_id",
            "vehicle_no",
            "weighment_type",
            "weighment_type_display",
            "weighbridge_name",
            "ticket_no",
            "slip_image_url",
            "waste_types",
            "is_latest",
            "weighed_at",
            "gross_weight_kg",
            "tare_weight_kg",
            "net_weight_kg",
            "is_cumulative",
            "previous_net_weight_kg",
            "existing_weight_kg",
            "allocated_weight_kg",
            "bin_count",
            "per_bin_weight_kg",
            "remarks",
            "allocations",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    def get_is_latest(self, obj):
        latest = (
            TripWeighment.objects.filter(trip_assignment_id=obj.trip_assignment_id, is_deleted=False)
            .order_by("-weighed_at", "-created_at")
            .values_list("pk", flat=True)
            .first()
        )
        return latest == obj.pk

    def get_slip_image_url(self, obj):
        return absolute_image_url(self, obj.slip_image)

    def get_waste_types(self, obj):
        """Waste types of the bins this weighment covered."""
        from app.models.masters.waste_masters.bins import Bins
        from app.services.trip_weighment_service import waste_type_name
        bin_ids = [a.bin_id for a in obj.allocations.all() if a.bin_id]
        type_ids = set(Bins.objects.filter(unique_id__in=bin_ids).values_list("wastetype_id", flat=True))
        return sorted(n for n in (waste_type_name(t) for t in type_ids) if n)

    def get_vehicle_no(self, obj):
        vehicle = obj.vehicle
        return getattr(vehicle, "vehicle_no", None)


class TripWeighmentCreateSerializer(serializers.Serializer):
    trip_assignment_id = serializers.CharField(max_length=50)
    weighment_type = serializers.ChoiceField(
        choices=TripWeighment.TYPE_CHOICES, default=TripWeighment.TYPE_INTERMEDIATE,
    )
    weighbridge_name = serializers.CharField(max_length=150, required=False, allow_blank=True, allow_null=True)
    ticket_no = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True)
    weighed_at = serializers.DateTimeField(required=False, allow_null=True)
    gross_weight_kg = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, min_value=0)
    tare_weight_kg = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, min_value=0)
    net_weight_kg = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, min_value=0)
    is_cumulative = serializers.BooleanField(default=True)
    trip_collection_point_ids = serializers.ListField(
        child=serializers.CharField(max_length=30), required=False, default=list,
    )
    remarks = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    slip_image = EvidenceImageField(required=False, allow_null=True)
    # Edit of an earlier (not latest) weighment: change slip details only.
    details_only = serializers.BooleanField(required=False, default=False)

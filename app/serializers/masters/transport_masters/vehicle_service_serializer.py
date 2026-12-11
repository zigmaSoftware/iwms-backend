from django.utils import timezone
from rest_framework import serializers

from app.models.masters.transport_masters.spare_category import SpareCategory
from app.utils.upload_validation import validate_document_upload

from app.models.masters.transport_masters.vehicle_service import VehicleService
from app.models.masters.transport_masters.spare_item import SpareItem


class VehicleServiceSerializer(serializers.ModelSerializer):
    company_id_input = serializers.CharField(write_only=True, required=True)
    project_id_input = serializers.CharField(write_only=True, required=True)
    vehicle_id_input = serializers.CharField(write_only=True, required=True)
    item_id_input = serializers.CharField(write_only=True, required=False, allow_blank=True)
    item_name = serializers.SerializerMethodField()
    item_code = serializers.SerializerMethodField()
    vehicle_no = serializers.SerializerMethodField()

    class Meta:
        model = VehicleService
        fields = [
            "unique_id", "company_id", "company_id_input", "project_id",
            "project_id_input", "vehicle_id", "vehicle_id_input",
            "item_type", "item_id", "item_id_input", "item_name", "item_code", "vehicle_no", "service_date", "service_cost", "document",
            "remarks", "is_active", "created_at", "updated_at",
        ]
        read_only_fields = [
            "unique_id", "company_id", "project_id", "vehicle_id", "item_id",
            "created_at", "updated_at",
        ]

    def get_item_name(self, obj):
        item = SpareItem.objects.filter(unique_id=obj.item_id).first()
        return item.item_name if item else ""

    def get_item_code(self, obj):
        item = SpareItem.objects.filter(unique_id=obj.item_id).first()
        return item.item_code if item else ""

    def get_vehicle_no(self, obj):
        from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
        vehicle = VehicleCreation.objects.filter(unique_id=obj.vehicle_id, is_deleted=False).first()
        return vehicle.vehicle_no if vehicle else ""

    def validate_document(self, value):
        return validate_document_upload(value)

    def validate(self, attrs):
        from app.models.masters.transport_masters.vehicleCreation import VehicleCreation

        company_id = attrs.get("company_id_input") or getattr(self.instance, "company_id", None)
        project_id = attrs.get("project_id_input") or getattr(self.instance, "project_id", None)

        def scoped(queryset):
            if company_id:
                queryset = queryset.filter(company_id=company_id)
            if project_id:
                queryset = queryset.filter(project_id=project_id)
            return queryset

        # The vehicle must belong to the same company/project as the record.
        vehicle_id = attrs.get("vehicle_id_input") or attrs.get("vehicle_id") or getattr(self.instance, "vehicle_id", None)
        if not vehicle_id:
            raise serializers.ValidationError({"vehicle_id": "Vehicle is required."})
        if not scoped(VehicleCreation.objects.filter(unique_id=vehicle_id, is_deleted=False)).exists():
            raise serializers.ValidationError({"vehicle_id": "Select a vehicle for the selected company and project."})
        attrs["vehicle_id"] = vehicle_id

        item_type = attrs.get("item_type") or getattr(self.instance, "item_type", None) or VehicleService.ItemTypeChoices.TYRE
        item_id = attrs.get("item_id_input") if "item_id_input" in attrs else getattr(self.instance, "item_id", None)
        item_id = item_id or None
        if item_type not in (VehicleService.ItemTypeChoices.TYRE, VehicleService.ItemTypeChoices.BATTERY):
            # Repair / general service records do not reference a spare item.
            item_id = None
        if item_id:
            item = scoped(SpareItem.objects.filter(unique_id=item_id, is_deleted=False)).first()
            if not item:
                raise serializers.ValidationError({"item_id": "Select an item for the selected company and project."})
            category = SpareCategory.objects.filter(unique_id=item.category_id, is_deleted=False).first()
            if not category or category.category_name.strip().upper() != item_type:
                raise serializers.ValidationError({"item_id": f"Select a {item_type.lower()} item for a {item_type.lower()} service."})
        attrs["item_id"] = item_id

        service_cost = attrs.get("service_cost")
        if service_cost is not None and service_cost < 0:
            raise serializers.ValidationError({"service_cost": "Cost cannot be negative."})

        service_date = attrs.get("service_date")
        if service_date and service_date > timezone.localdate():
            raise serializers.ValidationError({"service_date": "Service date cannot be in the future."})

        attrs.pop("company_id_input", None)
        attrs.pop("project_id_input", None)
        attrs.pop("vehicle_id_input", None)
        attrs.pop("item_id_input", None)
        return attrs

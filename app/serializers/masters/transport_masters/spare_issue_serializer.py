from django.utils import timezone
from rest_framework import serializers

from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.spare_issue import SpareIssue


class SpareIssueSerializer(serializers.ModelSerializer):
    company_id_input = serializers.CharField(write_only=True, required=True)
    project_id_input = serializers.CharField(write_only=True, required=True)
    vehicle_id_input = serializers.CharField(write_only=True, required=True)
    item_id_input = serializers.CharField(write_only=True, required=True)
    item_name = serializers.SerializerMethodField()
    item_code = serializers.SerializerMethodField()
    vehicle_no = serializers.SerializerMethodField()

    class Meta:
        model = SpareIssue
        fields = [
            "unique_id", "company_id", "company_id_input", "project_id",
            "project_id_input", "vehicle_id", "vehicle_id_input",
            "item_id", "item_id_input", "transaction_date", "transaction_type",
            "item_name", "item_code", "vehicle_no",
            "quantity", "remarks", "is_active",
            "created_at", "updated_at",
        ]
        read_only_fields = [
            "unique_id", "company_id", "project_id", "vehicle_id", "item_id",
            "created_at", "updated_at",
        ]

    def get_item_name(self, obj):
        item = SpareItem.objects.filter(unique_id=obj.item_id, is_deleted=False).first()
        return item.item_name if item else ""

    def get_item_code(self, obj):
        item = SpareItem.objects.filter(unique_id=obj.item_id, is_deleted=False).first()
        return item.item_code if item else ""

    def get_vehicle_no(self, obj):
        from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
        vehicle = VehicleCreation.objects.filter(unique_id=obj.vehicle_id, is_deleted=False).first()
        return vehicle.vehicle_no if vehicle else ""

    def validate(self, attrs):
        # Validate item_id references an existing spare item
        item_id = attrs.get("item_id_input") or attrs.get("item_id") or getattr(self.instance, "item_id", None)
        company_id = attrs.get("company_id_input") or getattr(self.instance, "company_id", None)
        project_id = attrs.get("project_id_input") or getattr(self.instance, "project_id", None)
        items = SpareItem.objects.filter(unique_id=item_id, is_deleted=False)
        if company_id: items = items.filter(company_id=company_id)
        if project_id: items = items.filter(project_id=project_id)
        item = items.first()
        if not item:
            raise serializers.ValidationError({"item_id": "Select an item for the selected company and project."})
        is_new_item = self.instance is None or self.instance.item_id != item_id
        transaction_type = attrs.get("transaction_type", getattr(self.instance, "transaction_type", SpareIssue.TransactionTypeChoices.ISSUE))
        if not item.is_active and is_new_item and transaction_type == SpareIssue.TransactionTypeChoices.ISSUE:
            raise serializers.ValidationError({"item_id": "This item is inactive and cannot be issued."})
        attrs["item_id"] = item_id

        # Validate vehicle_id references an existing vehicle
        vehicle_id = attrs.get("vehicle_id_input") or attrs.get("vehicle_id") or getattr(self.instance, "vehicle_id", None)
        if vehicle_id:
            from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
            vehicles = VehicleCreation.objects.filter(unique_id=vehicle_id, is_deleted=False)
            if company_id: vehicles = vehicles.filter(company_id=company_id)
            if project_id: vehicles = vehicles.filter(project_id=project_id)
            if not vehicles.exists(): raise serializers.ValidationError({"vehicle_id": "Select a vehicle for the selected company and project."})
        attrs["vehicle_id"] = vehicle_id

        if not vehicle_id:
            raise serializers.ValidationError({"vehicle_id": "Vehicle is required."})

        quantity = attrs.get("quantity", getattr(self.instance, "quantity", None))
        if quantity is not None and quantity < 1:
            raise serializers.ValidationError({"quantity": "Quantity must be at least 1."})

        transaction_date = attrs.get("transaction_date")
        if transaction_date and transaction_date > timezone.localdate():
            raise serializers.ValidationError({"transaction_date": "Transaction date cannot be in the future."})

        attrs.pop("company_id_input", None)
        attrs.pop("project_id_input", None)
        attrs.pop("vehicle_id_input", None)
        attrs.pop("item_id_input", None)
        return attrs

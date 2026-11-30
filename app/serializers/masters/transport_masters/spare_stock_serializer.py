from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers

from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.spare_stock import SpareStock
from app.utils.upload_validation import validate_document_upload


class SpareStockSerializer(serializers.ModelSerializer):
    company_id_input = serializers.CharField(write_only=True, required=True)
    project_id_input = serializers.CharField(write_only=True, required=True)
    item_id_input = serializers.CharField(write_only=True, required=True)
    item_name = serializers.SerializerMethodField()
    item_code = serializers.SerializerMethodField()

    class Meta:
        model = SpareStock
        fields = [
            "unique_id", "company_id", "company_id_input", "project_id",
            "project_id_input", "item_id", "item_id_input",
            "item_name", "item_code",
            "received_date", "received_quantity", "unit_price", "total_amount",
            "supplier", "remarks", "document", "is_active",
            "created_at", "updated_at",
        ]
        read_only_fields = [
            "unique_id", "company_id", "project_id", "item_id",
            "created_at", "updated_at",
        ]

    def _item(self, obj):
        return SpareItem.objects.filter(unique_id=obj.item_id, is_deleted=False).first()

    def get_item_name(self, obj):
        item = self._item(obj)
        return item.item_name if item else ""

    def get_item_code(self, obj):
        item = self._item(obj)
        return item.item_code if item else ""

    def validate_document(self, value):
        return validate_document_upload(value)

    def validate(self, attrs):
        # Validate item_id references an existing spare item
        item_id = attrs.get("item_id_input") or attrs.get("item_id") or getattr(self.instance, "item_id", None)
        company_id = attrs.get("company_id_input") or getattr(self.instance, "company_id", None)
        project_id = attrs.get("project_id_input") or getattr(self.instance, "project_id", None)
        item_query = SpareItem.objects.filter(unique_id=item_id, is_deleted=False)
        if company_id:
            item_query = item_query.filter(company_id=company_id)
        if project_id:
            item_query = item_query.filter(project_id=project_id)
        item = item_query.first()
        if not item:
            raise serializers.ValidationError({"item_id": "Select an item for the selected company and project."})
        if not item.is_active and (self.instance is None or self.instance.item_id != item_id):
            raise serializers.ValidationError({"item_id": "This item is inactive. Activate it before recording a purchase."})
        attrs["item_id"] = item_id

        received_quantity = attrs.get("received_quantity", getattr(self.instance, "received_quantity", None))
        if received_quantity is not None and received_quantity < 1:
            raise serializers.ValidationError({"received_quantity": "Received quantity must be at least 1."})
        unit_price = attrs.get("unit_price", getattr(self.instance, "unit_price", None))
        if unit_price is not None and unit_price < 0:
            raise serializers.ValidationError({"unit_price": "Unit price cannot be negative."})

        received_date = attrs.get("received_date")
        if received_date and received_date > timezone.localdate():
            raise serializers.ValidationError({"received_date": "Received date cannot be in the future."})

        quantity = attrs.get("received_quantity", getattr(self.instance, "received_quantity", 0)) or 0
        unit_price = attrs.get("unit_price", getattr(self.instance, "unit_price", 0)) or 0
        attrs["total_amount"] = Decimal(str(quantity)) * Decimal(str(unit_price))

        attrs.pop("company_id_input", None)
        attrs.pop("project_id_input", None)
        attrs.pop("item_id_input", None)
        return attrs

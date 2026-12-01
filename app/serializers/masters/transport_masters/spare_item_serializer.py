from rest_framework import serializers

from app.models.masters.transport_masters.spare_category import SpareCategory
from app.models.masters.transport_masters.spare_item import SpareItem


class SpareItemSerializer(serializers.ModelSerializer):
    company_id_input = serializers.CharField(write_only=True, required=True)
    project_id_input = serializers.CharField(write_only=True, required=True)
    category_id_input = serializers.CharField(write_only=True, required=True)
    category_name = serializers.SerializerMethodField()
    unit = serializers.SerializerMethodField()

    class Meta:
        model = SpareItem
        fields = [
            "unique_id", "company_id", "company_id_input", "project_id",
            "project_id_input", "category_id", "category_id_input",
            "category_name", "unit", "item_name", "item_code", "reorder_level",
            "is_active", "created_at", "updated_at",
        ]
        read_only_fields = [
            "unique_id", "company_id", "project_id", "category_id",
            "created_at", "updated_at",
        ]

    def get_category_name(self, obj):
        category = SpareCategory.objects.filter(unique_id=obj.category_id).first()
        return category.category_name if category else ""

    def get_unit(self, obj):
        category = SpareCategory.objects.filter(unique_id=obj.category_id).first()
        return category.unit if category else ""

    def validate(self, attrs):
        category_id = attrs.get("category_id_input") or attrs.get(
            "category_id", getattr(self.instance, "category_id", None)
        )
        if not category_id:
            raise serializers.ValidationError({"category_id": "Category is required."})
        company_id = attrs.get("company_id_input") or getattr(self.instance, "company_id", None)
        project_id = attrs.get("project_id_input") or getattr(self.instance, "project_id", None)
        category_query = SpareCategory.objects.filter(unique_id=category_id, is_deleted=False)
        if company_id:
            category_query = category_query.filter(company_id=company_id)
        if project_id:
            category_query = category_query.filter(project_id=project_id)
        if not category_query.exists():
            raise serializers.ValidationError({"category_id": "Select a category for the selected company and project."})
        attrs["category_id"] = category_id

        # Moving an item with stock to a category with another unit would
        # change what its recorded quantities mean.
        if self.instance and category_id != self.instance.category_id:
            from app.services.spare_inventory import items_with_transactions
            if items_with_transactions([self.instance.unique_id]):
                old_category = SpareCategory.objects.filter(unique_id=self.instance.category_id).first()
                new_category = category_query.first()
                old_unit = (old_category.unit if old_category else "").strip().lower()
                new_unit = (new_category.unit if new_category else "").strip().lower()
                if old_unit != new_unit:
                    raise serializers.ValidationError({"category_id": "This item already has stock records; it can only move to a category with the same unit."})

        item_code = attrs.get("item_code", getattr(self.instance, "item_code", "")).strip()
        if not item_code:
            raise serializers.ValidationError({"item_code": "Item code is required."})
        attrs["item_code"] = item_code
        duplicate = SpareItem.objects.filter(company_id=company_id, project_id=project_id, item_code__iexact=item_code)
        if self.instance:
            duplicate = duplicate.exclude(pk=self.instance.pk)
        duplicate = duplicate.first()
        if duplicate:
            raise serializers.ValidationError({"item_code": (
                "A deleted item with this code exists. Use a different code."
                if duplicate.is_deleted else "An item with this code already exists."
            )})

        item_name = attrs.get(
            "item_name", getattr(self.instance, "item_name", "")
        ).strip()
        if not item_name:
            raise serializers.ValidationError({"item_name": "Item name is required."})
        attrs["item_name"] = item_name

        reorder_level = attrs.get("reorder_level", getattr(self.instance, "reorder_level", 0))
        if reorder_level is not None and reorder_level < 0:
            raise serializers.ValidationError({"reorder_level": "Reorder level cannot be negative."})

        attrs.pop("company_id_input", None)
        attrs.pop("project_id_input", None)
        attrs.pop("category_id_input", None)
        return attrs

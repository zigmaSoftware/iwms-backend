from rest_framework import serializers

from app.models.masters.transport_masters.spare_category import SpareCategory


class SpareCategorySerializer(serializers.ModelSerializer):
    company_id_input = serializers.CharField(write_only=True, required=True)
    project_id_input = serializers.CharField(write_only=True, required=True)

    class Meta:
        model = SpareCategory
        fields = [
            "unique_id", "company_id", "company_id_input", "project_id",
            "project_id_input", "category_name", "unit", "is_active",
            "created_at", "updated_at",
        ]
        read_only_fields = ["unique_id", "company_id", "project_id", "created_at", "updated_at"]

    def validate(self, attrs):
        from app.models.masters.transport_masters.spare_item import SpareItem
        from app.services.spare_inventory import items_with_transactions

        company_id = attrs.pop("company_id_input", None) or getattr(self.instance, "company_id", None)
        project_id = attrs.pop("project_id_input", None) or getattr(self.instance, "project_id", None)
        category_name = attrs.get("category_name", getattr(self.instance, "category_name", "")).strip()
        if not category_name:
            raise serializers.ValidationError({"category_name": "Category name is required."})
        attrs["category_name"] = category_name

        # The DB constraint also covers deleted rows; catch it here as a 400, not a 500.
        duplicate = SpareCategory.objects.filter(
            company_id=company_id, project_id=project_id, category_name__iexact=category_name
        )
        if self.instance:
            duplicate = duplicate.exclude(pk=self.instance.pk)
        duplicate = duplicate.first()
        if duplicate:
            raise serializers.ValidationError({"category_name": (
                "A deleted category with this name exists. Use a different name."
                if duplicate.is_deleted else "A category with this name already exists."
            )})

        unit = attrs.get("unit")
        if unit is not None:
            unit = unit.strip()
            if not unit:
                raise serializers.ValidationError({"unit": "Unit is required."})
            attrs["unit"] = unit
            # Changing the unit would change the meaning of every quantity already recorded.
            if self.instance and unit.lower() != (self.instance.unit or "").strip().lower():
                item_ids = SpareItem.objects.filter(
                    category_id=self.instance.unique_id, is_deleted=False
                ).values_list("unique_id", flat=True)
                if items_with_transactions(list(item_ids)):
                    raise serializers.ValidationError({"unit": "Unit cannot be changed: items in this category already have stock records."})
        return attrs

from rest_framework.exceptions import ValidationError

from app.models.masters.transport_masters.spare_category import SpareCategory
from app.models.masters.transport_masters.spare_item import SpareItem
from app.serializers.masters.transport_masters.spare_category_serializer import SpareCategorySerializer
from app.utils.audit_mixin import AuditViewSetMixin
from app.utils.filters import ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


class SpareCategoryViewSet(AuditViewSetMixin, CompanyScopedViewSet):
    queryset = SpareCategory.objects.filter(is_deleted=False)
    serializer_class = SpareCategorySerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    search_fields = ["category_name", "unit"]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["category_name", "unit", "is_active"]
    AUDIT_MODULE = "transport-masters"
    AUDIT_ENDPOINT = "spare-categories"

    def perform_destroy(self, instance):
        # Deleting a category would leave its items without a category or unit.
        item_count = SpareItem.objects.filter(category_id=instance.unique_id, is_deleted=False).count()
        if item_count:
            raise ValidationError({"detail": f"This category has {item_count} item(s). Delete or move them first, or mark the category inactive."})
        super().perform_destroy(instance)

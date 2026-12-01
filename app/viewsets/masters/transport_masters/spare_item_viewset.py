from rest_framework.exceptions import ValidationError

from app.models.masters.transport_masters.spare_item import SpareItem
from app.serializers.masters.transport_masters.spare_item_serializer import SpareItemSerializer
from app.services.spare_inventory import items_with_transactions
from app.utils.audit_mixin import AuditViewSetMixin
from app.utils.filters import ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


class SpareItemViewSet(AuditViewSetMixin, CompanyScopedViewSet):
    queryset = SpareItem.objects.filter(is_deleted=False)
    serializer_class = SpareItemSerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["item_name", "item_code", "reorder_level", "is_active"]
    AUDIT_MODULE = "transport-masters"
    AUDIT_ENDPOINT = "spare-items"

    def perform_destroy(self, instance):
        # Deleting an item with purchase or issue/return records would hide
        # that stock from the summary while the records still point at it.
        if items_with_transactions([instance.unique_id]):
            raise ValidationError({"detail": "This item has purchase or issue/return records. Mark it inactive instead of deleting it."})
        super().perform_destroy(instance)

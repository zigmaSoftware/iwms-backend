from app.models.masters.transport_masters.spare_category import SpareCategory
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from app.models.masters.transport_masters.spare_item import SpareItem
from app.serializers.masters.transport_masters.spare_item_serializer import SpareItemSerializer
from app.services.spare_inventory import items_with_transactions
from app.utils.audit_mixin import AuditViewSetMixin
from app.utils.filters import ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter, ids_matching
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


class SpareItemViewSet(AuditViewSetMixin, CompanyScopedViewSet):
    queryset = SpareItem.objects.filter(is_deleted=False)
    serializer_class = SpareItemSerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    search_fields = ["item_name", "item_code"]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["item_name", "item_code", "reorder_level", "is_active"]
    AUDIT_MODULE = "transport-masters"
    AUDIT_ENDPOINT = "spare-items"

    def related_search_q(self, term):
        # Category name shown in the list lives on the category table.
        return Q(category_id__in=ids_matching(SpareCategory, term, "category_name"))

    def perform_destroy(self, instance):
        # Deleting an item with purchase or issue/return records would hide
        # that stock from the summary while the records still point at it.
        if items_with_transactions([instance.unique_id]):
            raise ValidationError({"detail": "This item has purchase or issue/return records. Mark it inactive instead of deleting it."})
        super().perform_destroy(instance)

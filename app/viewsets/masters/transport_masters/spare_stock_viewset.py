from django.db.models import Q
from rest_framework.decorators import action
from rest_framework.response import Response

from app.models.masters.transport_masters.spare_category import SpareCategory
from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.spare_stock import SpareStock
from app.serializers.masters.transport_masters.spare_stock_serializer import SpareStockSerializer
from app.services.spare_inventory import (
    SpareInventoryGuardMixin,
    item_movements,
    purchase_effect,
    stock_status,
)
from app.utils.audit_mixin import AuditViewSetMixin
from app.utils.filters import ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter, ids_matching
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


class SpareStockViewSet(SpareInventoryGuardMixin, AuditViewSetMixin, CompanyScopedViewSet):
    queryset = SpareStock.objects.filter(is_deleted=False)
    serializer_class = SpareStockSerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    search_fields = ["supplier", "remarks"]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["received_date", "received_quantity", "unit_price", "is_active"]
    AUDIT_MODULE = "transport-masters"
    AUDIT_ENDPOINT = "spare-stocks"

    def related_search_q(self, term):
        # Spare item name/code shown in the list live on the item table.
        return Q(item_id__in=ids_matching(SpareItem, term, "item_name", "item_code"))

    # Purchases add stock; reducing or removing one must not leave issued
    # quantities uncovered (see app/services/spare_inventory.py).
    stock_error_field = "received_quantity"
    stock_fields = ("item_id", "received_quantity", "is_active", "is_deleted")

    def _stock_effect(self, values):
        return purchase_effect(
            values.get("item_id"),
            values.get("received_quantity"),
            values.get("is_active", True),
            values.get("is_deleted", False),
        )

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """Current stock per item: purchased, issued, returned and balance.

        Uses the same company/project scoping (and the same "spare-stocks"
        view permission) as the purchase list.
        """
        items = self._scope_to_tenant(SpareItem.objects.filter(is_deleted=False))

        params = request.query_params
        if params.get("category_id"):
            items = items.filter(category_id=params["category_id"])
        if params.get("item_id"):
            items = items.filter(unique_id=params["item_id"])
        if params.get("is_active") in ("true", "false"):
            items = items.filter(is_active=params["is_active"] == "true")
        search = (params.get("search") or "").strip()
        if search:
            items = items.filter(Q(item_name__icontains=search) | Q(item_code__icontains=search))

        items = list(items.order_by("item_name"))
        movements = item_movements([item.unique_id for item in items])
        categories = {
            category.unique_id: category
            for category in SpareCategory.objects.filter(
                unique_id__in={item.category_id for item in items}
            )
        }

        status_filter = params.get("stock_status")
        rows = []
        for item in items:
            move = movements[item.unique_id]
            category = categories.get(item.category_id)
            status = stock_status(move["current_stock"], item.reorder_level)
            if status_filter and status != status_filter:
                continue
            rows.append({
                "item_id": item.unique_id,
                "item_name": item.item_name,
                "item_code": item.item_code,
                "category_id": item.category_id,
                "category_name": category.category_name if category else "",
                "unit": category.unit if category else "",
                "reorder_level": item.reorder_level,
                "purchased": move["purchased"],
                "issued": move["issued"],
                "returned": move["returned"],
                "current_stock": move["current_stock"],
                "stock_status": status,
                "is_active": item.is_active,
            })
        return Response(rows)

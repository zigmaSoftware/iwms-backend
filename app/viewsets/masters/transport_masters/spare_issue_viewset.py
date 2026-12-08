from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
from django.db.models import Q
from app.models.masters.transport_masters.spare_issue import SpareIssue
from app.serializers.masters.transport_masters.spare_issue_serializer import SpareIssueSerializer
from app.services.spare_inventory import SpareInventoryGuardMixin, guard_vehicle_returns, issue_effect
from app.utils.audit_mixin import AuditViewSetMixin
from app.utils.filters import ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter, ids_matching
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


class SpareIssueViewSet(SpareInventoryGuardMixin, AuditViewSetMixin, CompanyScopedViewSet):
    queryset = SpareIssue.objects.filter(is_deleted=False)
    serializer_class = SpareIssueSerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    search_fields = ["transaction_type", "remarks"]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["transaction_date", "transaction_type", "item_id", "quantity", "is_active"]
    AUDIT_MODULE = "transport-masters"
    AUDIT_ENDPOINT = "spare-issues"

    def related_search_q(self, term):
        # Vehicle no. and spare item name/code shown in the list live on other tables.
        return Q(vehicle_id__in=ids_matching(VehicleCreation, term, "vehicle_no")) | Q(
            item_id__in=ids_matching(SpareItem, term, "item_name", "item_code")
        )

    # Issues take stock out, returns put it back (see app/services/spare_inventory.py).
    stock_error_field = "quantity"
    stock_fields = ("item_id", "vehicle_id", "quantity", "transaction_type", "is_active", "is_deleted")

    def _stock_effect(self, values):
        return issue_effect(
            values.get("item_id"),
            values.get("quantity"),
            values.get("transaction_type") or SpareIssue.TransactionTypeChoices.ISSUE,
            values.get("is_active", True),
            values.get("is_deleted", False),
        )

    def _extra_guard(self, old_values, new_values):
        guard_vehicle_returns(old_values, new_values)

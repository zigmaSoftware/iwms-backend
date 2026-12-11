from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
from django.db.models import Q
from app.models.masters.transport_masters.vehicle_service import VehicleService
from app.serializers.masters.transport_masters.vehicle_service_serializer import VehicleServiceSerializer
from app.utils.audit_mixin import AuditViewSetMixin
from app.utils.filters import ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter, ids_matching
from app.utils.pagination import LimitOffsetWithPage
from app.viewsets.superadmin_masters.company_scoped_viewset import CompanyScopedViewSet


class VehicleServiceViewSet(AuditViewSetMixin, CompanyScopedViewSet):
    queryset = VehicleService.objects.filter(is_deleted=False)
    serializer_class = VehicleServiceSerializer
    lookup_field = "unique_id"
    filter_backends = [ModelFieldQueryFilter, ModelFieldSearchFilter, SerializerOrderingFilter]
    search_fields = ["item_type", "brand", "serial_number", "remarks"]
    pagination_class = LimitOffsetWithPage
    ordering_fields = ["service_date", "item_type", "is_active"]
    AUDIT_MODULE = "transport-masters"
    AUDIT_ENDPOINT = "vehicle-services"

    def related_search_q(self, term):
        # Vehicle no. and spare item name/code shown in the list live on other tables.
        return Q(vehicle_id__in=ids_matching(VehicleCreation, term, "vehicle_no")) | Q(
            item_id__in=ids_matching(SpareItem, term, "item_name", "item_code")
        )

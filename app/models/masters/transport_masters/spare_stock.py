from django.db import models

from app.models.masters.transport_masters.spare_item import SpareItem
from app.utils.base_models import BaseMaster
from app.utils.comfun import generate_unique_id


def generate_spare_stock_id():
    return f"SPSTK-{generate_unique_id()}"


def spare_stock_document_upload_path(instance, filename):
    return f"uploads/spare_stocks/{instance.unique_id}_{filename}"


class SpareStock(BaseMaster):
    """Company/project-specific stock received records for spare items."""

    unique_id = models.CharField(
        max_length=40, primary_key=True, default=generate_spare_stock_id, editable=False
    )
    company_id = models.CharField(max_length=30, db_index=True)
    project_id = models.CharField(max_length=30, db_index=True)
    item_id = models.CharField(max_length=40, db_index=True)
    received_date = models.DateField()
    received_quantity = models.IntegerField(default=1)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    supplier = models.CharField(max_length=150, blank=True, null=True)
    remarks = models.CharField(max_length=500, blank=True, null=True)
    document = models.FileField(upload_to=spare_stock_document_upload_path, blank=True, null=True)

    class Meta:
        ordering = ["-received_date"]

    def __str__(self):
        return f"{self.item_id} - {self.received_date}"

    def delete(self, *args, **kwargs):
        self.is_deleted = True
        self.is_active = False
        self.save(update_fields=["is_deleted", "is_active"])

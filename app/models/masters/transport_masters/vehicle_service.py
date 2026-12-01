from django.db import models

from app.models.masters.transport_masters.spare_item import SpareItem
from app.utils.base_models import BaseMaster
from app.utils.comfun import generate_unique_id


def generate_tyre_battery_id():
    return f"TYBAT-{generate_unique_id()}"


def service_document_upload_path(instance, filename):
    return f"uploads/vehicle_services/{instance.unique_id}_{filename}"


class VehicleService(BaseMaster):
    """Company/project-specific vehicle service records."""

    class ItemTypeChoices(models.TextChoices):
        TYRE = "TYRE", "Tyre"
        BATTERY = "BATTERY", "Battery"
        REPAIR = "REPAIR", "Repair"
        GENERAL = "GENERAL", "General Service"

    unique_id = models.CharField(
        max_length=40, primary_key=True, default=generate_tyre_battery_id, editable=False
    )
    company_id = models.CharField(max_length=30, db_index=True)
    project_id = models.CharField(max_length=30, db_index=True)
    vehicle_id = models.CharField(max_length=40, db_index=True)
    item_type = models.CharField(
        max_length=10, choices=ItemTypeChoices.choices, default=ItemTypeChoices.TYRE
    )
    item_id = models.CharField(max_length=40, blank=True, null=True, db_index=True)
    brand = models.CharField(max_length=100, blank=True, null=True)
    serial_number = models.CharField(max_length=100, blank=True, null=True, unique=True)
    service_date = models.DateField()
    service_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    document = models.FileField(upload_to=service_document_upload_path, blank=True, null=True)
    remarks = models.CharField(max_length=500, blank=True, null=True)

    class Meta:
        # Preserve the existing Tyre/Battery data table while the business
        # feature is renamed to Vehicle Service in code and the UI.
        db_table = "app_tyrebattery"
        ordering = ["-service_date"]
        constraints = [
            models.UniqueConstraint(
            fields=["company_id", "project_id", "serial_number"],
                name="unique_tyre_battery_serial_per_project",
            ),
        ]

    def __str__(self):
        return f"{self.item_type} - {self.service_date}"

    def delete(self, *args, **kwargs):
        self.is_deleted = True
        self.is_active = False
        self.save(update_fields=["is_deleted", "is_active"])

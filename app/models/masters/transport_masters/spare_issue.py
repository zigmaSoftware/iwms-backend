from django.db import models

from app.models.masters.transport_masters.spare_item import SpareItem
from app.utils.base_models import BaseMaster
from app.utils.comfun import generate_unique_id


def generate_spare_issue_id():
    return f"SPISS-{generate_unique_id()}"


class SpareIssue(BaseMaster):
    """Company/project-specific spare issue/return records."""

    class TransactionTypeChoices(models.TextChoices):
        ISSUE = "ISSUE", "Issue"
        RETURN = "RETURN", "Return"

    unique_id = models.CharField(
        max_length=40, primary_key=True, default=generate_spare_issue_id, editable=False
    )
    company_id = models.CharField(max_length=30, db_index=True)
    project_id = models.CharField(max_length=30, db_index=True)
    vehicle_id = models.CharField(max_length=40, db_index=True)
    transaction_date = models.DateField()
    transaction_type = models.CharField(
        max_length=10, choices=TransactionTypeChoices.choices, default=TransactionTypeChoices.ISSUE
    )
    item_id = models.CharField(max_length=40, db_index=True)
    quantity = models.IntegerField()
    remarks = models.CharField(max_length=500, blank=True, null=True)

    class Meta:
        ordering = ["-transaction_date"]

    def __str__(self):
        return f"{self.transaction_type} - {self.item_id} - {self.transaction_date}"

    def delete(self, *args, **kwargs):
        self.is_deleted = True
        self.is_active = False
        self.save(update_fields=["is_deleted", "is_active"])
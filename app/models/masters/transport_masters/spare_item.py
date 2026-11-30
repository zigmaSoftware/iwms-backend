from django.db import models

from app.utils.base_models import BaseMaster
from app.utils.comfun import generate_unique_id


def generate_spare_item_id():
    return f"SPITEM-{generate_unique_id()}"


class SpareItem(BaseMaster):
    """Company/project-specific spare part item under a category."""

    unique_id = models.CharField(
        max_length=40, primary_key=True, default=generate_spare_item_id, editable=False
    )
    company_id = models.CharField(max_length=30, db_index=True)
    project_id = models.CharField(max_length=30, db_index=True)
    category_id = models.CharField(max_length=40, db_index=True)
    item_name = models.CharField(max_length=150)
    item_code = models.CharField(max_length=60)
    reorder_level = models.IntegerField(default=0)

    class Meta:
        ordering = ["item_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company_id", "project_id", "item_code"],
                name="unique_spare_item_code_per_project",
            ),
        ]

    def __str__(self):
        return self.item_name

    def delete(self, *args, **kwargs):
        self.is_deleted = True
        self.is_active = False
        self.save(update_fields=["is_deleted", "is_active"])

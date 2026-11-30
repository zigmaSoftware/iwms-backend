from django.db import models

from app.utils.base_models import BaseMaster
from app.utils.comfun import generate_unique_id


def generate_spare_category_id():
    return f"SPCAT-{generate_unique_id()}"


class SpareCategory(BaseMaster):
    """Company/project-specific category and its stock unit."""

    unique_id = models.CharField(
        max_length=40, primary_key=True, default=generate_spare_category_id, editable=False
    )
    company_id = models.CharField(max_length=30, db_index=True)
    project_id = models.CharField(max_length=30, db_index=True)
    category_name = models.CharField(max_length=100)
    unit = models.CharField(max_length=30)

    class Meta:
        ordering = ["category_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company_id", "project_id", "category_name"],
                name="unique_spare_category_per_project",
            ),
        ]

    def __str__(self):
        return self.category_name

    def delete(self, *args, **kwargs):
        self.is_deleted = True
        self.is_active = False
        self.save(update_fields=["is_deleted", "is_active"])

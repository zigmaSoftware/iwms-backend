"""A crew with spare room asks the supervisor for nearby work.

The driver finishes every stop on a running trip but the vehicle still has
space. Instead of heading straight to the plant, they raise this request:

    trip In Progress, nothing pending
      -> TripExtraCollectionRequest(Pending); trip STAYS In Progress
      -> supervisor looks at pending stops on OTHER trips near the vehicle
           * Assign      -> chosen stops move onto the requester's trip and
                            leave the other crew's trip (marked carried
                            over to the requester's trip); both crews told
           * Not assigned -> requester told to go to the plant for weighment
      -> undecided by `expires_at` -> Expired (requester told to go for
         weighment); driver ends the trip first -> Cancelled

All the moving and locking lives in
`app/services/extra_collection_service.py`; nothing else should write these
rows.
"""

from django.db import models
from django.utils import timezone

from app.utils.base_models import BaseMaster
from app.utils.comfun import generate_unique_id


def generate_extra_collection_request_id():
    return f"XCOL-{generate_unique_id()}"


class TripExtraCollectionRequest(BaseMaster):
    STATUS_PENDING = "Pending"
    STATUS_ASSIGNED = "Assigned"
    STATUS_NOT_ASSIGNED = "Not Assigned"
    STATUS_EXPIRED = "Expired"
    STATUS_CANCELLED = "Cancelled"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_ASSIGNED, "Assigned"),
        (STATUS_NOT_ASSIGNED, "Not Assigned"),
        (STATUS_EXPIRED, "Expired"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    unique_id = models.CharField(
        max_length=30,
        primary_key=True,
        default=generate_extra_collection_request_id,
        editable=False,
    )

    company_id = models.CharField(max_length=30, null=True, blank=True, db_index=True)
    project_id = models.CharField(max_length=30, null=True, blank=True, db_index=True)

    # The requesting crew's running trip — extra stops land here.
    assignment_id = models.CharField(max_length=30, db_index=True)
    requested_by_id = models.CharField(max_length=30, null=True, blank=True)

    spare_capacity_kg = models.PositiveIntegerField(null=True, blank=True)
    note = models.TextField(null=True, blank=True)

    # Where the vehicle was when asking; "nearby" is measured from here.
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )

    reviewed_by_id = models.CharField(max_length=30, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_remarks = models.TextField(null=True, blank=True)

    # Audit of what moved on Assign: one entry per stop, with the trip it
    # came from and the new row created on the requester's trip.
    assigned_stops = models.JSONField(default=list, blank=True)

    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Extra Collection Request"
        verbose_name_plural = "Extra Collection Requests"
        indexes = [
            models.Index(fields=["status", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.unique_id} ({self.assignment_id} · {self.status})"

    @property
    def is_pending(self):
        return self.status == self.STATUS_PENDING

    def mark_reviewed(self, *, status, by=None, remarks=None, assigned_stops=None):
        self.status = status
        self.reviewed_by_id = getattr(by, "staff_unique_id", None)
        self.reviewed_at = timezone.now()
        self.review_remarks = remarks
        update_fields = ["status", "reviewed_by_id", "reviewed_at", "review_remarks", "updated_at"]
        if assigned_stops is not None:
            self.assigned_stops = assigned_stops
            update_fields.append("assigned_stops")
        self.save(update_fields=update_fields)

    @property
    def assignment(self):
        from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
        if self.assignment_id:
            return DailyTripAssignment.objects.filter(unique_id=self.assignment_id).first()
        return None

    @property
    def requested_by(self):
        from app.models.superadmin.staff_management.staffcreation import Staffcreation
        if self.requested_by_id:
            return Staffcreation.objects.filter(staff_unique_id=self.requested_by_id).first()
        return None

    @property
    def reviewed_by(self):
        from app.models.superadmin.staff_management.staffcreation import Staffcreation
        if self.reviewed_by_id:
            return Staffcreation.objects.filter(staff_unique_id=self.reviewed_by_id).first()
        return None

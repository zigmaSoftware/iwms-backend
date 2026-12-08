"""Weighbridge weighments recorded against a daily trip.

Secondary-bin weights are usually not known when the bin is scanned: the
crew collects a few collection points, drives to a nearby weighbridge (or
only to the plant's weighbridge at the end of the trip), and reads one weight
for the whole load. This records that reading and spreads it across the bins
it covers.

How a weighment's weight is worked out
--------------------------------------
- Net load = gross − tare (or the net weight from the ticket, if entered).
- A nearby weighbridge does not unload the vehicle, so within one trip the
  readings are cumulative. The weight for THIS weighment is
  ``net − previous weighment's net`` (``is_cumulative``). Untick it when the
  vehicle was emptied after the previous weighment.
- That weight is split equally over the bins selected for this weighment:
  collected secondary bins of the trip that have NO weight yet and that no
  earlier weighment covered.
- Collected bins that already carry a weight (entered on the bin event) are
  never shown or re-split, but they are in the vehicle, so their weight is
  subtracted from the reading (``existing_weight_kg``). Each is recorded as
  a ``kept_existing_weight`` allocation of the first weighment it was in
  the vehicle for (collected at/before ``weighed_at``; every one for a
  PLANT weighment), so later weighments do not subtract it again.
- A PLANT weighment closes the trip's weighing: it takes every bin still
  unweighed, and nothing can be weighed on the trip after it. A trip weighed
  only at the plant therefore gets ``net ÷ number of bins collected``.

Each bin's share is written to DailyTripCollectionPoint.collected_weight_kg
and to its BinCollectionEvent, then the trip log total is re-synced — the
service lives in app/services/trip_weighment_service.py.
"""

from django.db import models, transaction
from django.utils import timezone

from app.utils.base_models import BaseMaster


def _generate_trip_weighment_id():
    """`TWM-YYYY-MM-NNN`, sequential within the month (same pattern as
    TripDelayReport so two concurrent entries cannot mint the same id)."""
    today = timezone.localdate()
    prefix = f"TWM-{today.year}-{today.month:02d}"
    with transaction.atomic():
        existing = (
            TripWeighment.objects.select_for_update()
            .filter(unique_id__startswith=f"{prefix}-")
            .values_list("unique_id", flat=True)
        )
        max_seq = 0
        for uid in existing:
            try:
                max_seq = max(max_seq, int(uid.rsplit("-", 1)[-1]))
            except (ValueError, IndexError):
                pass
        return f"{prefix}-{max_seq + 1:03d}"


class TripWeighment(BaseMaster):

    TYPE_INTERMEDIATE = "INTERMEDIATE"
    TYPE_PLANT = "PLANT"

    TYPE_CHOICES = [
        (TYPE_INTERMEDIATE, "Nearby Weighbridge"),
        (TYPE_PLANT, "Plant Weighbridge"),
    ]

    unique_id = models.CharField(
        max_length=30,
        primary_key=True,
        default=_generate_trip_weighment_id,
        editable=False,
    )

    company_id = models.CharField(max_length=30, null=True, blank=True, db_index=True)
    project_id = models.CharField(max_length=30, null=True, blank=True, db_index=True)

    trip_assignment_id = models.CharField(max_length=50, db_index=True)
    vehicle_id = models.CharField(max_length=30, null=True, blank=True)
    trip_date = models.DateField(null=True, blank=True, db_index=True)

    weighment_type = models.CharField(
        max_length=20, choices=TYPE_CHOICES, default=TYPE_INTERMEDIATE, db_index=True,
    )
    weighbridge_name = models.CharField(max_length=150, null=True, blank=True)
    ticket_no = models.CharField(max_length=50, null=True, blank=True)
    # Photo of the weighbridge slip/ticket.
    slip_image = models.ImageField(upload_to="weighbridge_slips/%Y/%m/%d/", null=True, blank=True)
    weighed_at = models.DateTimeField(default=timezone.now)

    gross_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    tare_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    net_weight_kg = models.DecimalField(max_digits=10, decimal_places=2)

    is_cumulative = models.BooleanField(
        default=True,
        help_text=(
            "The vehicle still carries the load weighed at the previous "
            "weighment of this trip, so that weight is subtracted."
        ),
    )
    previous_net_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    existing_weight_kg = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text="Weight of bins in the vehicle that already had a weight; subtracted, not split.",
    )
    allocated_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    bin_count = models.PositiveIntegerField(default=0)
    per_bin_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    remarks = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    CASCADE_SOFT_DELETE = ()
    CACHE_SCOPES = ("trip_weighment_list", "trip_weighment_detail")

    class Meta:
        ordering = ["-weighed_at", "-created_at"]
        indexes = [
            models.Index(fields=["trip_assignment_id", "weighed_at"]),
        ]

    def __str__(self):
        return self.unique_id

    @property
    def trip_assignment(self):
        from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
        return DailyTripAssignment.objects.filter(unique_id=self.trip_assignment_id).first()

    @property
    def vehicle(self):
        from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
        if self.vehicle_id:
            return VehicleCreation.objects.filter(unique_id=self.vehicle_id).first()
        return None

    @property
    def company(self):
        from app.models.superadmin_masters.company import Company
        if self.company_id:
            return Company.objects.filter(unique_id=self.company_id).first()
        return None

    @property
    def project(self):
        from app.models.superadmin_masters.project import Project
        if self.project_id:
            return Project.objects.filter(unique_id=self.project_id).first()
        return None


class TripWeighmentAllocation(models.Model):
    """One bin's share of a weighment.

    `previous_weight_kg` keeps the bin's weight from before the weighment
    (usually the driver's estimate, or empty) so deleting the weighment can
    put it back.
    """

    weighment = models.ForeignKey(
        TripWeighment, on_delete=models.CASCADE, related_name="allocations",
    )
    trip_collection_point_id = models.CharField(max_length=30, db_index=True)
    collection_point_id = models.CharField(max_length=30, null=True, blank=True)
    bin_id = models.CharField(max_length=30, null=True, blank=True)
    allocated_weight_kg = models.DecimalField(max_digits=10, decimal_places=2)
    previous_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # True: the bin already had its own weight; it was only subtracted from
    # the reading, its weight was not changed.
    kept_existing_weight = models.BooleanField(default=False)

    class Meta:
        ordering = ["weighment_id", "id"]

    def __str__(self):
        return f"{self.weighment_id}:{self.trip_collection_point_id}"

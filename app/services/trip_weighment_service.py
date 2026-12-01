"""Record weighbridge weighments against a trip and spread them over its bins.

See app/models/core_modules/daily_operations/trip_weighment.py for the rules.
Views call `weighing_state`, `create_weighment`, `update_weighment` and
`delete_weighment`; all
writes happen inside one transaction with the trip row locked, so two people
weighing the same trip at once cannot both take the same bins.
"""

from decimal import ROUND_DOWN, Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.daily_trip_log import DailyTripLog
from app.models.core_modules.daily_operations.trip_weighment import (
    TripWeighment,
    TripWeighmentAllocation,
)

CENT = Decimal("0.01")


# `exclude` (a TripWeighment pk) answers "what would the trip look like
# without this weighment?" — used to edit a weighment by re-running it.

def _active_weighments(trip_assignment_id, exclude=None):
    qs = TripWeighment.objects.filter(
        trip_assignment_id=trip_assignment_id, is_deleted=False,
    ).order_by("-weighed_at", "-created_at")
    return qs.exclude(pk=exclude) if exclude else qs


def _weighed_tcp_ids(trip_assignment_id, exclude=None):
    qs = TripWeighmentAllocation.objects.filter(
        weighment__trip_assignment_id=trip_assignment_id,
        weighment__is_deleted=False,
    )
    if exclude:
        qs = qs.exclude(weighment_id=exclude)
    return set(qs.values_list("trip_collection_point_id", flat=True))


def _points_without(trip_assignment_id, exclude=None):
    """Collected points, with the bins `exclude` split given back the weight
    they had before it (in memory only)."""
    points = list(_collected_points(trip_assignment_id))
    if exclude:
        before = dict(
            TripWeighmentAllocation.objects.filter(
                weighment_id=exclude, kept_existing_weight=False,
            ).values_list("trip_collection_point_id", "previous_weight_kg")
        )
        for p in points:
            if p.unique_id in before:
                p.collected_weight_kg = before[p.unique_id]
    return points


def _collected_points(trip_assignment_id):
    return DailyTripCollectionPoint.objects.filter(
        trip_assignment_id=trip_assignment_id,
        is_deleted=False,
        status=DailyTripCollectionPoint.STATUS_COLLECTED,
    ).order_by("sequence")


def _has_weight(tcp):
    # 0 counts as "no weight": older bin events stored 0 for a blank weight.
    return tcp.collected_weight_kg is not None and tcp.collected_weight_kg > 0


def _split_unaccounted(points, weighed_ids):
    """Collected bins no weighment covered yet, split into
    (without weight -> to be weighed, with weight -> to be subtracted)."""
    open_points = [p for p in points if p.unique_id not in weighed_ids]
    return (
        [p for p in open_points if not _has_weight(p)],
        [p for p in open_points if _has_weight(p)],
    )


def _in_vehicle_at(tcp, weighed_at, weighment_type):
    if weighment_type == TripWeighment.TYPE_PLANT or tcp.collected_at is None:
        return True
    return tcp.collected_at <= weighed_at


def waste_type_name(waste_type_id):
    if not waste_type_id:
        return None
    from app.models.waste_collection_bluetooth.waste_collection_bluetooth import WasteType
    return (
        WasteType.objects.filter(unique_id=waste_type_id)
        .values_list("waste_type_name", flat=True)
        .first()
    )


def trip_waste_type_names(assignment):
    ids = assignment.waste_type_ids or [
        x for x in (assignment.waste_type_ids_csv or "").split(",") if x.strip()
    ]
    return [name for name in (waste_type_name(i) for i in ids) if name]


def _describe_point(tcp, allocated_weight=None):
    collection_point = tcp.collection_point
    bin_obj = tcp.bin
    return {
        "trip_collection_point_id": tcp.unique_id,
        "sequence": tcp.sequence,
        "collection_point_id": tcp.collection_point_id,
        "collection_point_name": getattr(collection_point, "cp_name", None),
        "bin_id": tcp.bin_id,
        "bin_name": getattr(bin_obj, "bin_name", None),
        "waste_type_name": waste_type_name(getattr(bin_obj, "wastetype_id", None)),
        "collected_at": tcp.collected_at,
        "current_weight_kg": tcp.collected_weight_kg,
        "allocated_weight_kg": allocated_weight,
    }


def default_tare(vehicle_id):
    """Tare to prefill for a vehicle: the vehicle master's value, else the
    tare entered at that vehicle's last weighment. Returns (kg, source)."""
    if not vehicle_id:
        return None, None
    from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
    master = (
        VehicleCreation.objects.filter(unique_id=vehicle_id)
        .values_list("tare_weight_kg", flat=True)
        .first()
    )
    if master:
        return master, "vehicle"
    last = (
        TripWeighment.objects.filter(
            vehicle_id=vehicle_id, is_deleted=False, tare_weight_kg__isnull=False,
        )
        .order_by("-weighed_at", "-created_at")
        .values_list("tare_weight_kg", flat=True)
        .first()
    )
    if last:
        return last, "last_weighment"
    return None, None


def weighing_state(assignment, exclude=None):
    """What the weighment form needs to show for one trip. When editing,
    `exclude` is the weighment being edited: the state is as if it did not
    exist, so its bins are offered again and its predecessor is "previous"."""
    weighments = list(_active_weighments(assignment.unique_id, exclude))
    latest = weighments[0] if weighments else None
    weighed_ids = _weighed_tcp_ids(assignment.unique_id, exclude)
    points = _points_without(assignment.unique_id, exclude)
    vehicle = assignment.vehicle if hasattr(assignment, "vehicle") else None

    tare, tare_source = default_tare(assignment.vehicle_id)
    pending, with_weight = _split_unaccounted(points, weighed_ids)

    return {
        "trip_assignment_id": assignment.unique_id,
        "trip_date": assignment.trip_date,
        "trip_status": assignment.status,
        "vehicle_id": assignment.vehicle_id,
        "vehicle_no": getattr(vehicle, "vehicle_no", None),
        "waste_types": trip_waste_type_names(assignment),
        "tare_weight_kg": tare,
        "tare_source": tare_source,
        "weighment_count": len(weighments),
        "previous_net_weight_kg": latest.net_weight_kg if latest else Decimal("0"),
        "previous_weighed_at": latest.weighed_at if latest else None,
        "has_plant_weighment": any(
            w.weighment_type == TripWeighment.TYPE_PLANT for w in weighments
        ),
        "weighed_weight_kg": sum((w.allocated_weight_kg for w in weighments), Decimal("0")),
        "pending_bins": [_describe_point(p) for p in pending],
        # Hidden from the selection; their weight is subtracted when they
        # were in the vehicle at the weighment (see the model docstring).
        "bins_with_weight": [_describe_point(p) for p in with_weight],
        "weighed_bin_count": sum(1 for p in points if p.unique_id in weighed_ids),
    }


def split_equally(total, count):
    """Split `total` into `count` 2-decimal shares that add up exactly; the
    rounding remainder goes on the last share."""
    share = (total / count).quantize(CENT, rounding=ROUND_DOWN)
    shares = [share] * count
    shares[-1] = total - share * (count - 1)
    return shares


def _to_decimal(value, field):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(CENT)
    except Exception:
        raise ValidationError({field: "Enter a valid number."})


def _write_bin_weight(tcp, weight):
    DailyTripCollectionPoint.objects.filter(pk=tcp.pk).update(
        collected_weight_kg=weight, updated_at=timezone.now(),
    )
    BinCollectionEvent.objects.filter(
        trip_collection_point_id=tcp.unique_id,
        is_deleted=False,
        status=BinCollectionEvent.STATUS_COLLECTED,
    ).update(collected_weight_kg=weight, updated_at=timezone.now())


def _resync_trip_log(trip_assignment_id):
    log = DailyTripLog.objects.filter(
        trip_assignment_id=trip_assignment_id, is_deleted=False,
    ).first()
    if log:
        log.sync_from_bin_collection_events()


def _lock_trip(trip_assignment_id, company_id=None, project_id=None):
    assignment = (
        DailyTripAssignment.objects.select_for_update()
        .filter(unique_id=trip_assignment_id, is_deleted=False)
        .first()
    )
    if not assignment:
        raise ValidationError({"trip_assignment_id": "Trip not found."})
    if company_id and assignment.company_id and assignment.company_id != company_id:
        raise ValidationError({"trip_assignment_id": "Trip belongs to another company."})
    if project_id and assignment.project_id and assignment.project_id != project_id:
        raise ValidationError({"trip_assignment_id": "Trip belongs to another project."})
    if assignment.status == DailyTripAssignment.STATUS_CANCELLED:
        raise ValidationError({"trip_assignment_id": "Cannot weigh a cancelled trip."})
    return assignment


@transaction.atomic
def create_weighment(*, trip_assignment_id, data, company_id, project_id, created_by_id=None):
    """Validate and save a weighment, then write each bin's share.

    `data` keys: weighment_type, gross_weight_kg, tare_weight_kg,
    net_weight_kg, is_cumulative, trip_collection_point_ids, weighbridge_name,
    ticket_no, slip_image, weighed_at, remarks.
    """
    assignment = _lock_trip(trip_assignment_id, company_id, project_id)
    return _apply(assignment, data, company_id=company_id, project_id=project_id, created_by_id=created_by_id)


def _apply(assignment, data, *, instance=None, company_id=None, project_id=None, created_by_id=None, updated_by_id=None):
    """Validate `data`, then create (or, with `instance`, rewrite) the
    weighment and write each bin's share. With `instance`, it must already
    have been undone (see update_weighment)."""
    exclude = instance.pk if instance else None

    weighment_type = data.get("weighment_type") or TripWeighment.TYPE_INTERMEDIATE
    if weighment_type not in dict(TripWeighment.TYPE_CHOICES):
        raise ValidationError({"weighment_type": "Choose Nearby Weighbridge or Plant Weighbridge."})

    # ---- weight ----
    gross = _to_decimal(data.get("gross_weight_kg"), "gross_weight_kg")
    tare = _to_decimal(data.get("tare_weight_kg"), "tare_weight_kg")
    net = _to_decimal(data.get("net_weight_kg"), "net_weight_kg")
    if gross is not None and tare is not None:
        if gross <= tare:
            raise ValidationError({"gross_weight_kg": "Gross weight must be more than the tare weight."})
        net = gross - tare
    if net is None:
        raise ValidationError({"net_weight_kg": "Enter gross and tare weight, or the net weight."})
    if net <= 0:
        raise ValidationError({"net_weight_kg": "Net weight must be more than 0."})

    weighed_at = data.get("weighed_at") or timezone.now()

    # ---- position in the trip's weighing sequence ----
    weighments = list(_active_weighments(assignment.unique_id, exclude))
    latest = weighments[0] if weighments else None
    if any(w.weighment_type == TripWeighment.TYPE_PLANT for w in weighments):
        raise ValidationError(
            {"weighment_type": "This trip already has a plant weighment; nothing more can be weighed on it."}
        )
    if latest and weighed_at < latest.weighed_at:
        raise ValidationError(
            {"weighed_at": f"Must be after the previous weighment of this trip ({timezone.localtime(latest.weighed_at):%d-%m-%Y %H:%M})."}
        )

    is_cumulative = data.get("is_cumulative", True)
    if isinstance(is_cumulative, str):
        is_cumulative = is_cumulative.strip().lower() not in ("false", "0", "no", "")
    previous_net = latest.net_weight_kg if (latest and is_cumulative) else Decimal("0")

    # ---- bins covered ----
    weighed_ids = _weighed_tcp_ids(assignment.unique_id, exclude)
    pending, with_weight = _split_unaccounted(_points_without(assignment.unique_id, exclude), weighed_ids)
    if weighment_type == TripWeighment.TYPE_PLANT:
        selected = pending
    else:
        requested = data.get("trip_collection_point_ids") or []
        if isinstance(requested, str):
            requested = [x for x in requested.split(",") if x.strip()]
        requested = {str(x).strip() for x in requested}
        selected = [p for p in pending if p.unique_id in requested]
        unknown = requested - {p.unique_id for p in selected}
        if unknown:
            raise ValidationError({
                "trip_collection_point_ids": (
                    "These bins are not collected on this trip, already have a weight, "
                    "or were already weighed: " + ", ".join(sorted(unknown))
                )
            })
    if not selected:
        raise ValidationError({
            "trip_collection_point_ids": "No collected secondary bins without weight left to weigh on this trip."
        })

    # Bins that already have a weight and were in the vehicle: subtract.
    kept = [p for p in with_weight if _in_vehicle_at(p, weighed_at, weighment_type)]
    existing = sum((p.collected_weight_kg for p in kept), Decimal("0"))

    allocated = net - previous_net - existing
    if allocated <= 0:
        parts = [f"the previous weighment's {previous_net} kg"] if previous_net else []
        if existing:
            parts.append(f"{existing} kg of bins that already have a weight")
        raise ValidationError({
            "net_weight_kg": (
                f"Net weight {net} kg leaves nothing for the bins after subtracting "
                + " and ".join(parts) + ". "
                + ("If the vehicle was unloaded after the previous weighment, untick "
                   "'Vehicle still carries the previous load'." if previous_net else "")
            ).strip()
        })

    shares = split_equally(allocated, len(selected))

    fields = dict(
        weighment_type=weighment_type,
        weighbridge_name=(data.get("weighbridge_name") or "").strip() or None,
        ticket_no=(data.get("ticket_no") or "").strip() or None,
        weighed_at=weighed_at,
        gross_weight_kg=gross,
        tare_weight_kg=tare,
        net_weight_kg=net,
        is_cumulative=bool(is_cumulative),
        previous_net_weight_kg=previous_net,
        existing_weight_kg=existing,
        allocated_weight_kg=allocated,
        bin_count=len(selected),
        per_bin_weight_kg=shares[0],
        remarks=(data.get("remarks") or "").strip() or None,
    )
    if instance is None:
        weighment = TripWeighment.objects.create(
            company_id=assignment.company_id or company_id,
            project_id=assignment.project_id or project_id,
            trip_assignment_id=assignment.unique_id,
            vehicle_id=assignment.vehicle_id,
            trip_date=assignment.trip_date,
            slip_image=data.get("slip_image") or None,
            created_by_id=created_by_id,
            **fields,
        )
    else:
        weighment = instance
        for key, value in fields.items():
            setattr(weighment, key, value)
        if data.get("slip_image"):
            weighment.slip_image = data["slip_image"]
        weighment.updated_by_id = updated_by_id
        weighment.save()
    TripWeighmentAllocation.objects.bulk_create([
        TripWeighmentAllocation(
            weighment=weighment,
            trip_collection_point_id=tcp.unique_id,
            collection_point_id=tcp.collection_point_id,
            bin_id=tcp.bin_id,
            allocated_weight_kg=share,
            previous_weight_kg=tcp.collected_weight_kg,
        )
        for tcp, share in zip(selected, shares)
    ] + [
        TripWeighmentAllocation(
            weighment=weighment,
            trip_collection_point_id=tcp.unique_id,
            collection_point_id=tcp.collection_point_id,
            bin_id=tcp.bin_id,
            allocated_weight_kg=tcp.collected_weight_kg,
            previous_weight_kg=tcp.collected_weight_kg,
            kept_existing_weight=True,
        )
        for tcp in kept
    ])
    for tcp, share in zip(selected, shares):
        _write_bin_weight(tcp, share)

    transaction.on_commit(lambda: _resync_trip_log(assignment.unique_id))
    return weighment


def _restore_bin_weights(weighment):
    """Give each bin this weighment split the weight it had before it."""
    points = {
        p.unique_id: p
        for p in DailyTripCollectionPoint.objects.filter(
            unique_id__in=weighment.allocations.values_list("trip_collection_point_id", flat=True)
        )
    }
    for allocation in weighment.allocations.filter(kept_existing_weight=False):
        tcp = points.get(allocation.trip_collection_point_id)
        if tcp:
            _write_bin_weight(tcp, allocation.previous_weight_kg)


# Fields that only describe the slip; they feed no arithmetic, so they can be
# corrected on any weighment, not just the trip's latest.
DETAIL_FIELDS = ("weighbridge_name", "ticket_no", "remarks")


@transaction.atomic
def update_weighment(weighment, data, updated_by_id=None):
    """Edit a weighment.

    The trip's latest weighment can be fully changed: it is undone (bins get
    their earlier weight back) and applied again with the new values, in one
    transaction — a validation error leaves everything as it was.

    An earlier weighment can only have its slip details changed
    (DETAIL_FIELDS, slip_image): later weighments subtracted its weight.
    """
    assignment = _lock_trip(weighment.trip_assignment_id)
    weighment = TripWeighment.objects.select_for_update().get(pk=weighment.pk)
    latest = _active_weighments(weighment.trip_assignment_id).first()

    if latest and latest.pk != weighment.pk:
        if not data.get("details_only"):
            raise ValidationError({
                "detail": (
                    f"Only the trip's latest weighment ({latest.unique_id}) can have its weight, "
                    "bins or time changed. On this one you can change the weighbridge name, "
                    "ticket no., remarks and slip photo."
                )
            })
        for key in DETAIL_FIELDS:
            if key in data:
                setattr(weighment, key, (data.get(key) or "").strip() or None)
        if data.get("slip_image"):
            weighment.slip_image = data["slip_image"]
        weighment.updated_by_id = updated_by_id
        weighment.save()
        return weighment

    _restore_bin_weights(weighment)
    weighment.allocations.all().delete()
    return _apply(assignment, data, instance=weighment, updated_by_id=updated_by_id)


@transaction.atomic
def delete_weighment(weighment, deleted_by=None):
    """Undo a weighment: put each bin's previous weight back.

    Only the trip's latest weighment can go — later ones were worked out by
    subtracting it, so removing one in the middle would leave them wrong.
    """
    DailyTripAssignment.objects.select_for_update().filter(
        unique_id=weighment.trip_assignment_id,
    ).first()
    latest = _active_weighments(weighment.trip_assignment_id).first()
    if latest and latest.pk != weighment.pk:
        raise ValidationError(
            {"detail": f"Delete the trip's latest weighment ({latest.unique_id}) first."}
        )

    _restore_bin_weights(weighment)
    weighment.delete(updated_by=deleted_by)
    transaction.on_commit(lambda: _resync_trip_log(weighment.trip_assignment_id))

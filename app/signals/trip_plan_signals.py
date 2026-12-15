from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import (
    DailyTripCollectionPoint,
)
from app.models.core_modules.schedule_setup.trip_plan_collection_point import (
    TripPlanCollectionPoint,
)

# Most specific level first: a stop/trip plan scoped to a single Panchayat
# should only match customers in that exact Panchayat. Mirrors TN_Iwms'
# _GEO_MATCH_FIELDS, adapted to IWMS's flat geo field names (zone/ward/
# panchayat rather than TN's full district/corporation/municipality tree).
_GEO_MATCH_FIELDS = (
    "panchayat",
    "zone",
    "ward",
)


def _raw_fk_value(obj, field):
    """Return the raw FK value for IWMS's mixed FK naming styles.

    Some models use `zone = ForeignKey(...)` (raw value at `zone_id`), while
    others use `zone_id = ForeignKey(...)` (raw value at `zone_id_id`).
    """
    for attr in (f"{field}_id_id", f"{field}_id", field):
        if not hasattr(obj, attr):
            continue
        value = getattr(obj, attr, None)
        if value:
            return getattr(value, "pk", value)
    return None


def _geo_filter_for(obj):
    """The exact (field, value) filter matching CustomerCreation rows scoped
    to precisely `obj`'s most specific populated geo field (e.g. a stop
    scoped to a Panchayat only matches customers whose `panchayat` FK equals
    that panchayat). Returns None if `obj` has no geo field populated."""
    if not obj:
        return None
    for field in _GEO_MATCH_FIELDS:
        value = _raw_fk_value(obj, field)
        if value:
            # CustomerCreation exposes "zone"/"ward" as plain FK fields, so
            # the matching lookup on the queryset is "<field>_id".
            return f"{field}_id", value
    return None


def _apply_plan_qr_scope(trip_plan, queryset):
    """Household plans only: keep With QR / Without QR customers according
    to the plan's checkboxes. Other plans/modes are returned unchanged."""
    if trip_plan is None:
        return queryset
    return trip_plan.apply_qr_scope(queryset)


def _customers_for_household_stop(stop, wards=None):
    from app.models.masters.customer_masters.customercreation import CustomerCreation

    is_bulk_stop = stop.collection_type == TripPlanCollectionPoint.COLLECTION_TYPE_BULK

    if stop.customer_id:
        return CustomerCreation.objects.filter(
            unique_id=stop.customer_id,
            is_deleted=False,
            is_bulkwaste_generator=is_bulk_stop,
        )

    trip_plan = None
    if stop.trip_plan_id:
        from app.models.core_modules.schedule_setup.trip_plan import TripPlan
        trip_plan = TripPlan.objects.filter(unique_id=stop.trip_plan_id).first()
    geo_filter = _geo_filter_for(stop) or _geo_filter_for(trip_plan)
    if not geo_filter:
        ward_ids = list(wards or [])
        if ward_ids:
            queryset = CustomerCreation.objects.filter(
                is_deleted=False,
                is_active=True,
                is_bulkwaste_generator=is_bulk_stop,
                ward_id__in=ward_ids,
            )
            return _apply_plan_qr_scope(trip_plan, queryset) if not is_bulk_stop else queryset
        return CustomerCreation.objects.none()

    field, value = geo_filter
    queryset = CustomerCreation.objects.filter(
        is_deleted=False,
        is_active=True,
        is_bulkwaste_generator=is_bulk_stop,
        **{field: value},
    )
    ward_ids = list(wards or [])
    if ward_ids:
        queryset = queryset.filter(ward_id__in=ward_ids)
    return _apply_plan_qr_scope(trip_plan, queryset) if not is_bulk_stop else queryset


def _create_daily_household_collections(assignment, stop, start_sequence=None):
    """Expand one household/bulk plan stop into per-customer daily rows.

    Customers are numbered from `start_sequence` (the running route position
    across all stop types) so they don't clash with the stops that follow.
    Returns (rows_created, customers_in_stop)."""
    from app.models.core_modules.daily_operations.daily_trip_household_collection import (
        DailyTripHouseholdCollection,
    )

    collection_type = (
        DailyTripHouseholdCollection.COLLECTION_TYPE_BULK
        if stop.collection_type == TripPlanCollectionPoint.COLLECTION_TYPE_BULK
        else DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD
    )
    created_count = 0
    ward_ids = [ward_id for ward_id in (assignment.ward_ids or "").split(",") if ward_id]
    first_sequence = stop.sequence if start_sequence is None else start_sequence
    customers = list(_customers_for_household_stop(stop, wards=ward_ids).order_by("pk"))
    for offset, customer in enumerate(customers, start=0):
        _, created = DailyTripHouseholdCollection.objects.get_or_create(
            trip_assignment_id=assignment.unique_id,
            customer_id=customer.unique_id,
            collection_type=collection_type,
            defaults={
                "sequence": first_sequence + offset,
                "is_collected": False,
                "status": DailyTripHouseholdCollection.STATUS_PENDING,
            },
        )
        if created:
            created_count += 1
    return created_count, len(customers)


def sync_daily_assignment_stops_from_plan(assignment):
    """Clone the assignment's Trip Plan stops into its daily child tables.

    Uses get_or_create throughout, so it is safe to call repeatedly: it adds
    stops that aren't cloned yet (e.g. stops added to the plan after the
    assignment was first created) and only removes pending household rows that
    fall outside the selected wards or the plan's With QR / Without QR choice.
    Collected data is never overwritten. Returns the number of new rows.

    This is the single authoritative "clone stops" code path for IWMS —
    invoked both by the post_save signal below (fires the moment a
    DailyTripAssignment is created) and by `run_for_date`
    (management command / manual API run / nightly scheduler, see
    app/management/commands/generate_daily_trips.py) as a safety net. Both
    callers use get_or_create, so nothing is ever duplicated no matter which
    path wins the race — mirrors TN_Iwms' design exactly.
    """
    if not assignment.trip_plan_id:
        return 0

    from app.models.core_modules.schedule_setup.trip_plan import TripPlan
    plan = TripPlan.objects.filter(unique_id=assignment.trip_plan_id).first()
    if not plan:
        return 0
    # Stop rows, rather than the legacy plan-level collection_type, determine
    # the work cloned into a daily trip.  This preserves mixed collection
    # plans (secondary/bin + household + bulk in one route).
    plan_stops = TripPlanCollectionPoint.objects.filter(
        trip_plan_id=plan.unique_id, is_active=True, is_deleted=False,
    ).order_by("sequence")

    from app.models.core_modules.daily_operations.daily_trip_household_collection import (
        DailyTripHouseholdCollection,
    )

    selected_ward_ids = [ward_id for ward_id in (assignment.ward_ids or "").split(",") if ward_id]
    if selected_ward_ids:
        from app.models.masters.customer_masters.customercreation import CustomerCreation

        stale_customer_ids = CustomerCreation.objects.exclude(
            ward_id__in=selected_ward_ids
        ).values_list("unique_id", flat=True)
        DailyTripHouseholdCollection.objects.filter(
            trip_assignment_id=assignment.unique_id,
            customer_id__in=stale_customer_ids,
            is_collected=False,
            is_deleted=False,
        ).delete()

    # Household plans: drop still-pending rows for customers the plan's
    # With QR / Without QR choice no longer includes (e.g. the plan was
    # edited from "both" to "With QR only").
    if (
        not (plan.include_with_qr and plan.include_without_qr)
    ):
        from app.models.masters.customer_masters.customercreation import CustomerCreation

        pending_household_rows = DailyTripHouseholdCollection.objects.filter(
            trip_assignment_id=assignment.unique_id,
            collection_type=DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD,
            is_collected=False,
            is_deleted=False,
        )
        if not plan.include_with_qr and not plan.include_without_qr:
            pending_household_rows.delete()
        else:
            # With QR only  -> drop Without QR customers (is_without_qr=True)
            # Without QR only -> drop With QR customers (is_without_qr=False)
            excluded_customer_ids = CustomerCreation.objects.filter(
                is_without_qr=plan.include_with_qr
            ).values_list("unique_id", flat=True)
            pending_household_rows.filter(customer_id__in=excluded_customer_ids).delete()

    added = 0
    # Number daily stops continuously in route order across all collection
    # types: a household/bulk plan stop expands into one row per customer,
    # so later stops shift down instead of reusing the same numbers.
    # Bins at the same collection point are one physical stop, so they share
    # that collection point's number.
    next_sequence = 1
    collection_point_sequence = {}
    for stop in plan_stops:
        if stop.collection_type == TripPlanCollectionPoint.COLLECTION_TYPE_BIN:
            if not stop.collection_point_id or not stop.bin_id:
                continue
            if stop.collection_point_id not in collection_point_sequence:
                collection_point_sequence[stop.collection_point_id] = next_sequence
                next_sequence += 1
            bin_sequence = collection_point_sequence[stop.collection_point_id]
            _, created = DailyTripCollectionPoint.objects.get_or_create(
                trip_assignment_id=assignment.unique_id,
                collection_point_id=stop.collection_point_id,
                bin_id=stop.bin_id,
                defaults={
                    "sequence": bin_sequence,
                    "is_collected": False,
                    "status": DailyTripCollectionPoint.STATUS_PENDING,
                    "created_by_id": getattr(assignment, "created_by_id", None),
                },
            )
            if created:
                added += 1

        elif stop.collection_type in {
            TripPlanCollectionPoint.COLLECTION_TYPE_HOUSEHOLD,
            TripPlanCollectionPoint.COLLECTION_TYPE_BULK,
        }:
            created_rows, customer_count = _create_daily_household_collections(
                assignment, stop, start_sequence=next_sequence,
            )
            added += created_rows
            next_sequence += customer_count

    return added


@receiver(post_save, sender=DailyTripAssignment)
def copy_trip_plan_stops_to_daily_assignment(sender, instance, created, **kwargs):
    if not created:
        return
    sync_daily_assignment_stops_from_plan(instance)
    if instance.trip_plan_id:
        # The trip keeps this copy of the plan's saved static route even if
        # the plan's route is changed after the trip starts.
        from app.services.static_route import copy_plan_route_to_assignment
        copy_plan_route_to_assignment(instance)


def _describe_waste_collection(instance):
    """Compact, customer-facing summary naming waste type(s) and weight."""
    breakdown = [
        (label, value)
        for label, value in (
            ("wet", instance.wet_waste),
            ("dry", instance.dry_waste),
            ("mixed", instance.mixed_waste),
            ("sanitary", instance.sanitary_waste),
        )
        if value
    ]
    if not breakdown:
        return "Your waste was just collected. Thank you!"
    if len(breakdown) == 1:
        label, value = breakdown[0]
        return f"{value:g} kg of {label} waste collected. Thank you!"
    parts = ", ".join(f"{value:g} kg {label}" for label, value in breakdown)
    return f"{instance.total_quantity:g} kg collected ({parts}). Thank you!"


@receiver(pre_save, sender="app.WasteCollection")
def remember_previous_waste_collection_status(sender, instance, **kwargs):
    """Remember the old status so a later edit cannot resend the same push."""
    if not instance.pk:
        instance._previous_collection_status = None
        return
    instance._previous_collection_status = sender.objects.filter(
        pk=instance.pk
    ).values_list("status", flat=True).first()


@receiver(post_save, sender="app.WasteCollection")
def sync_household_collection_on_waste_save(sender, instance, **kwargs):
    """When a WasteCollection is saved with a trip_assignment_id:
    1. Find or create the DailyTripHouseholdCollection entry for that customer + trip.
    2. Mark it collected with the recorded weight.
    3. Find or create the DailyTripLog for the trip.
    4. Sync household_collected_weight_kg on the log.
    5. Auto-complete the trip assignment once every household stop is
       resolved (Collected or Not Available) — see
       `DailyTripAssignment.mark_completed_if_all_household_stops_collected`.
       This step was documented here but never implemented: a household trip
       could show every stop Collected on the driver's list while the
       assignment itself stayed "In Progress" forever, because the only
       completion check that existed (`mark_completed_if_all_cps_collected`)
       looks at bin stops, which a household trip has none of.
    """
    if not instance.trip_assignment_id or instance.is_deleted:
        return

    from app.models.core_modules.daily_operations.daily_trip_household_collection import (
        DailyTripHouseholdCollection,
    )
    from app.models.core_modules.daily_operations.daily_trip_log import DailyTripLog
    from app.models.core_modules.daily_operations.wastecollection import WasteCollection

    collection_type = (
        DailyTripHouseholdCollection.COLLECTION_TYPE_BULK
        if getattr(instance.customer, "is_bulkwaste_generator", False)
        else DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD
    )

    # 1. Update / create the household collection entry
    dthc, _ = DailyTripHouseholdCollection.objects.get_or_create(
        trip_assignment_id=instance.trip_assignment_id,
        customer_id=instance.customer_id,
        collection_type=collection_type,
        defaults={"status": DailyTripHouseholdCollection.STATUS_PENDING},
    )

    # The admin's "Waste Collected Data" form lets a WasteCollection be saved
    # with status Not Available / Collect Later (no actual collection took
    # place), so only stamp the stop Collected when that's really what
    # happened — otherwise carry the chosen status through via mark_status,
    # same as the mobile app's not-collected path.
    if instance.status == WasteCollection.STATUS_COLLECTED:
        dthc.mark_collected(instance)

        was_collected = (
            getattr(instance, "_previous_collection_status", None)
            == WasteCollection.STATUS_COLLECTED
        )
        if not was_collected:
            # Notify only on the transition to Collected. Saving remarks or
            # correcting a weight later must not send the customer duplicates.
            from app.services.push_notification_service import send_push_to_customer
            customer = instance.customer
            message = _describe_waste_collection(instance)
            payload = {
                "event": "household_collected",
                "trip_assignment_id": str(instance.trip_assignment_id),
                "wet_waste": instance.wet_waste,
                "dry_waste": instance.dry_waste,
                "mixed_waste": instance.mixed_waste,
                "sanitary_waste": instance.sanitary_waste,
                "total_quantity": instance.total_quantity,
            }
            if getattr(instance, "_defer_customer_push", False):
                from django.db import transaction
                transaction.on_commit(
                    lambda: send_push_to_customer(customer, "Waste collected", message, data=payload),
                    robust=True,
                )
            else:
                send_push_to_customer(customer, "Waste collected", message, data=payload)
    elif instance.status in (
        WasteCollection.STATUS_NOT_AVAILABLE,
        WasteCollection.STATUS_COLLECT_LATER,
    ):
        dthc.mark_status(instance.status)
    else:
        return

    # 2. Find or auto-create the trip log
    log = DailyTripLog.objects.filter(
        trip_assignment_id=instance.trip_assignment_id,
        is_deleted=False,
    ).first()

    if log is None:
        try:
            log = DailyTripLog(
                trip_assignment_id=instance.trip_assignment_id,
                remarks="Auto-generated from household waste collections.",
            )
            # autofill_from_assignment() is called inside save()
            log.save()
        except Exception:
            # If assignment is missing required fields (no staff template,
            # vehicle, etc.) skip log creation gracefully.
            return

    # 3. Sync household weight onto the log
    log.sync_from_household_collections()

    # 4. Driver app write path — ending the trip is now a driver-confirmed
    # action (see TripCompletionNudge on the app side) rather than an
    # automatic side effect of the last WasteCollection save.
    instance.trip_assignment.mark_completed_if_all_household_stops_collected(
        auto_end=False
    )


@receiver(post_save, sender="app.BinCollectionEvent")
def sync_bin_collection_on_event_save(sender, instance, **kwargs):
    """Mirrors sync_household_collection_on_waste_save for the bin-collection
    side: when a BinCollectionEvent (secondary/bin scan) is saved, find or
    create the trip's DailyTripLog and sync collected_weight_kg from all
    BinCollectionEvent rows on that trip.

    Without this, bin-collection trips never produced a DailyTripLog through
    normal app usage — only household collections had an equivalent signal —
    so panchayat-based reports (Daily/Monthly Waste Comparison) never saw bin
    data unless something else (e.g. a seeder) manually created the log.
    """
    if not instance.trip_assignment_id or instance.is_deleted:
        return

    from app.models.core_modules.daily_operations.daily_trip_log import DailyTripLog

    log = DailyTripLog.objects.filter(
        trip_assignment_id=instance.trip_assignment_id,
        is_deleted=False,
    ).first()

    if log is None:
        try:
            log = DailyTripLog(
                trip_assignment_id=instance.trip_assignment_id,
                remarks="Auto-generated from bin collection events.",
            )
            # autofill_from_assignment() and sync_from_bin_collection_events()
            # are both called inside save().
            log.save()
            return
        except Exception:
            # If assignment is missing required fields (no staff template,
            # vehicle, etc.) skip log creation gracefully.
            return

    log.sync_from_bin_collection_events()

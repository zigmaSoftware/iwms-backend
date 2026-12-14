"""Mobile trip payload and start rules for trip plans that mix stop types
(bins, households, bulk generators) and for the one-trip-at-a-time rule."""

from datetime import time, timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from app.models.core_modules.daily_operations.daily_trip_assignment import (
    DailyTripAssignment,
)
from app.models.core_modules.daily_operations.daily_trip_collection_point import (
    DailyTripCollectionPoint,
)
from app.models.core_modules.daily_operations.daily_trip_household_collection import (
    DailyTripHouseholdCollection,
)
from app.models.core_modules.schedule_setup.collection_point import Collection_point
from app.models.core_modules.schedule_setup.trip_plan import TripPlan
from app.models.masters.customer_masters.customercreation import CustomerCreation
from app.models.masters.waste_masters.bins import Bins
from app.serializers.operator_mobile.trip_today_serializer import MyTripTodaySerializer
from app.viewsets.operator_mobile.helpers import _assignment_holds_stop_type
from app.viewsets.operator_mobile.trip_lifecycle_viewset import TripLifecycleViewSet

pytestmark = pytest.mark.django_db


class _Request:
    resolved_permissions = {
        "schedule-operations": {
            "daily-trip-collection-points": ["view"],
            "daily-trip-household-collections": ["view"],
        }
    }

    def build_absolute_uri(self, path):
        return path


def _trip(plan, *, at=time(11, 0), days=0, status=DailyTripAssignment.STATUS_SCHEDULED):
    return DailyTripAssignment.objects.create(
        company_id=plan.company_id,
        project_id=plan.project_id,
        trip_plan_id=plan.unique_id,
        staff_template_id=plan.staff_template_id,
        vehicle_id=plan.vehicle_id,
        panchayat_id=plan.panchayat_id,
        waste_type_ids=plan.waste_type_ids,
        trip_date=timezone.localdate() + timedelta(days=days),
        scheduled_time=at,
        status=status,
        approval_status=DailyTripAssignment.APPROVAL_APPROVED,
    )


def _customer(plan, name, **extra):
    return CustomerCreation.objects.create(
        customer_name=name,
        contact_no="9876500001",
        pincode="600001",
        latitude="13.0827",
        longitude="80.2707",
        id_proof_type="Aadhar",
        id_no=f"ID-{name}",
        company_id=plan.company_id,
        project_id=plan.project_id,
        **extra,
    )


@pytest.fixture
def mixed_trip(bin_plan, waste_type_obj):
    """A trip holding one bin stop, one household and one bulk generator,
    on a plan whose default type is household."""
    TripPlan.objects.filter(pk=bin_plan.pk).update(
        collection_type=TripPlan.COLLECTION_TYPE_HOUSEHOLD
    )
    bin_plan.refresh_from_db()
    trip = _trip(bin_plan)
    cp = Collection_point.objects.create(
        cp_name="Mixed CP",
        company_id=bin_plan.company_id,
        project_id=bin_plan.project_id,
        panchayat_id=bin_plan.panchayat_id,
        latitude="13.0827",
        longitude="80.2707",
    )
    bin_obj = Bins.objects.create(
        company_id=bin_plan.company_id,
        project_id=bin_plan.project_id,
        collection_point_id=cp.unique_id,
        wastetype_id=waste_type_obj.unique_id,
        bin_capacity=100,
        bin_type="small",
        bin_name="Mixed Bin",
        bin_image="",
        bin_qr="",
    )
    DailyTripCollectionPoint.objects.create(
        trip_assignment_id=trip.unique_id,
        collection_point_id=cp.unique_id,
        bin_id=bin_obj.unique_id,
        sequence=1,
        company_id=bin_plan.company_id,
        project_id=bin_plan.project_id,
    )
    house = _customer(bin_plan, "House One", is_without_qr=True)
    bulk = _customer(bin_plan, "Hotel One", is_bulkwaste_generator=True)
    DailyTripHouseholdCollection.objects.create(
        trip_assignment_id=trip.unique_id,
        customer_id=house.unique_id,
        sequence=2,
        is_collected=True,
        company_id=bin_plan.company_id,
        project_id=bin_plan.project_id,
    )
    DailyTripHouseholdCollection.objects.create(
        trip_assignment_id=trip.unique_id,
        customer_id=bulk.unique_id,
        sequence=3,
        collection_type=DailyTripHouseholdCollection.COLLECTION_TYPE_BULK,
        company_id=bin_plan.company_id,
        project_id=bin_plan.project_id,
    )
    return trip


def test_mixed_trip_reports_every_stop_type_and_per_type_progress(mixed_trip):
    data = MyTripTodaySerializer(mixed_trip, context={"request": _Request()}).data

    assert data["collection_types"] == {"has_bin": True, "has_household": True, "has_bulk": True}
    progress = data["progress"]
    assert progress["total"] == 3
    assert progress["bins"] == {"total": 1, "collected": 0, "resolved": 0}
    assert progress["households"] == {"total": 2, "collected": 1, "resolved": 1}
    assert progress["bulk_total"] == 1

    by_name = {h["customer"]["name"]: h for h in data["household_collections"]}
    assert by_name["Hotel One"]["collection_type"] == DailyTripHouseholdCollection.COLLECTION_TYPE_BULK
    assert by_name["Hotel One"]["customer"]["is_bulkwaste_generator"] is True
    assert by_name["House One"]["customer"]["is_without_qr"] is True


def test_bin_scan_lookup_uses_the_stops_not_the_plan_default(mixed_trip):
    # The plan's default type is household, but the trip holds a bin stop:
    # a bin scan must still be able to land on it.
    assert _assignment_holds_stop_type(mixed_trip, TripPlan.COLLECTION_TYPE_BIN)
    assert _assignment_holds_stop_type(mixed_trip, TripPlan.COLLECTION_TYPE_BULK)


def _start(trip, monkeypatch):
    monkeypatch.setattr(TripLifecycleViewSet, "permission_classes", [])
    monkeypatch.setattr(
        TripLifecycleViewSet, "_resolve_own_assignment", lambda self, request, pk: (None, trip),
    )
    request = APIRequestFactory().post(f"/trip-lifecycle/{trip.unique_id}/start/")
    return TripLifecycleViewSet.as_view({"post": "start"})(request, pk=trip.unique_id)


def test_later_trip_cannot_start_while_an_earlier_one_is_unfinished(bin_plan, monkeypatch):
    first = _trip(bin_plan, at=time(7, 0))
    second = _trip(bin_plan, at=time(11, 0))

    response = _start(second, monkeypatch)

    assert response.status_code == 409
    assert response.data["code"] == "TRIP_BLOCKED"
    assert response.data["blocking_assignment_id"] == first.unique_id
    second.refresh_from_db()
    assert second.status == DailyTripAssignment.STATUS_SCHEDULED


def test_running_trip_can_be_started_again(bin_plan, monkeypatch):
    _trip(bin_plan, at=time(7, 0))
    running = _trip(bin_plan, at=time(11, 0), status=DailyTripAssignment.STATUS_IN_PROGRESS)

    assert _start(running, monkeypatch).status_code == 200


def test_expired_trip_cannot_start(bin_plan, monkeypatch):
    expired = _trip(bin_plan, days=-1, status=DailyTripAssignment.STATUS_EXPIRED)

    response = _start(expired, monkeypatch)

    assert response.status_code == 409
    assert response.data["code"] == "TRIP_EXPIRED"

"""Extra collection: a crew with spare room takes nearby stops from another crew."""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.daily_trip_household_collection import (
    DailyTripHouseholdCollection,
)
from app.models.core_modules.daily_operations.trip_extra_collection_request import (
    TripExtraCollectionRequest,
)
from app.models.core_modules.notifications.staff_notification import StaffNotification
from app.models.core_modules.schedule_setup.collection_point import Collection_point
from app.models.core_modules.schedule_setup.staff_template import StaffTemplate
from app.models.masters.transport_masters.vehicleCreation import VehicleCreation
from app.models.masters.waste_masters.bins import Bins
from app.models.superadmin.staff_management.staffcreation import Staffcreation
from app.services import extra_collection_service as service
from app.viewsets.core_modules.daily_operations.trip_extra_collection_viewset import (
    TripExtraCollectionRequestViewSet,
)
from app.models.core_modules.schedule_setup.trip_plan_collection_point import TripPlanCollectionPoint
from app.services.daily_trip_generation import ensure_assignment_collection_points
from app.viewsets.operator_mobile.helpers import (
    OperatorFlowError,
    raise_if_stop_unwritable,
    validate_bin_against_assignment,
)

from .conftest import _make_plan

pytestmark = pytest.mark.django_db

# Requester's last stop sits at the fixture collection point (13.0827, 80.2707).
NEAR = ("13.091700", "80.270700")   # ~1 km north
FAR = ("13.300000", "80.270700")    # ~24 km north


def _trip(plan, status=DailyTripAssignment.STATUS_IN_PROGRESS):
    return DailyTripAssignment.objects.create(
        trip_plan_id=plan.unique_id, staff_template_id=plan.staff_template_id,
        vehicle_id=plan.vehicle_id, company_id=plan.company_id, project_id=plan.project_id,
        trip_date=timezone.localdate(), scheduled_time=plan.scheduled_time,
        status=status, approval_status=DailyTripAssignment.APPROVAL_APPROVED,
        waste_type_ids=plan.waste_type_ids,
    )


def _cp(company, project, state, district, city, panchayat, name, lat_lng):
    return Collection_point.objects.create(
        cp_name=name, company_id=company.unique_id, project_id=project.unique_id,
        state_id=state.unique_id, city_id=city.unique_id, district_id=district.unique_id,
        panchayat_id=panchayat.unique_id, latitude=lat_lng[0], longitude=lat_lng[1],
    )


def _bin(company, project, district, city, cp, waste_type_obj, name):
    return Bins.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        district_id=district.unique_id, city_id=city.unique_id,
        collection_point_id=cp.unique_id, wastetype_id=waste_type_obj.unique_id,
        bin_capacity=100, bin_type="small", bin_name=name, bin_image="", bin_qr="",
    )


def _stop(trip, cp, bin_obj, sequence=1, status=DailyTripCollectionPoint.STATUS_PENDING):
    return DailyTripCollectionPoint.objects.create(
        trip_assignment_id=trip.unique_id, collection_point_id=cp.unique_id,
        bin_id=bin_obj.unique_id, sequence=sequence, status=status,
        is_collected=status == DailyTripCollectionPoint.STATUS_COLLECTED,
        collected_at=timezone.now() if status == DailyTripCollectionPoint.STATUS_COLLECTED else None,
        company_id=trip.company_id, project_id=trip.project_id,
    )


@pytest.fixture
def world(company, project, state, district, city, panchayat, staff_template, vehicle,
          supervisor, waste_type_obj, collection_point, bin_obj):
    """Crew 1 (requester) has collected its only stop; crew 2 has a near and a
    far stop still pending, each on its own vehicle and trip."""
    plan1 = _make_plan(company, project, district, city, panchayat, staff_template, vehicle,
                       supervisor, waste_type_obj)
    trip1 = _trip(plan1)
    _stop(trip1, collection_point, bin_obj, status=DailyTripCollectionPoint.STATUS_COLLECTED)

    driver2 = Staffcreation.objects.create(
        employee_name="Driver Two", company_id=company.unique_id, project_id=project.unique_id)
    operator2 = Staffcreation.objects.create(
        employee_name="Operator Two", company_id=company.unique_id, project_id=project.unique_id)
    template2 = StaffTemplate.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        driver_id=driver2.staff_unique_id, operator_id=operator2.staff_unique_id)
    vehicle2 = VehicleCreation.objects.create(
        company_id=company.unique_id, project_id=project.unique_id, vehicle_no="TN02CD5678")
    plan2 = _make_plan(company, project, district, city, panchayat, template2, vehicle2,
                       supervisor, waste_type_obj)
    trip2 = _trip(plan2)
    near_cp = _cp(company, project, state, district, city, panchayat, "Near CP", NEAR)
    far_cp = _cp(company, project, state, district, city, panchayat, "Far CP", FAR)
    near = _stop(trip2, near_cp, _bin(company, project, district, city, near_cp, waste_type_obj, "Near Bin"), 1)
    far = _stop(trip2, far_cp, _bin(company, project, district, city, far_cp, waste_type_obj, "Far Bin"), 2)

    return {
        "trip1": trip1, "trip2": trip2, "near": near, "far": far,
        "driver1": staff_template.driver, "driver2": driver2, "operator2": operator2,
        "supervisor": supervisor,
    }


def _notes(staff, notification_type):
    return StaffNotification.objects.filter(
        recipient_staff_id=staff.staff_unique_id, notification_type=notification_type,
    )


def _raise(world, **kwargs):
    return service.request_extra_collection(world["trip1"], requested_by=world["driver1"], **kwargs)


# ── raising ───────────────────────────────────────────────────────────


def test_request_is_pending_trip_stays_running_and_supervisor_is_told(world):
    request = _raise(world, spare_capacity_kg=400)
    assert request.status == TripExtraCollectionRequest.STATUS_PENDING
    assert request.spare_capacity_kg == 400
    assert request.expires_at is not None
    world["trip1"].refresh_from_db()
    assert world["trip1"].status == DailyTripAssignment.STATUS_IN_PROGRESS
    assert _notes(world["supervisor"], StaffNotification.TYPE_EXTRA_COLLECTION_REQUESTED).count() == 1


def test_request_refused_while_own_stops_are_pending(world, collection_point, bin_obj):
    DailyTripCollectionPoint.objects.filter(trip_assignment_id=world["trip1"].unique_id).update(
        status=DailyTripCollectionPoint.STATUS_PENDING, is_collected=False)
    with pytest.raises(service.ExtraCollectionNotAllowed):
        _raise(world)


def test_request_refused_before_trip_starts(world):
    DailyTripAssignment.objects.filter(pk=world["trip1"].pk).update(
        status=DailyTripAssignment.STATUS_SCHEDULED)
    with pytest.raises(service.ExtraCollectionNotAllowed):
        _raise(world)


def test_only_one_pending_request_per_trip(world):
    first = _raise(world)
    with pytest.raises(service.ExtraCollectionAlreadyPending) as exc:
        _raise(world)
    assert exc.value.request.pk == first.pk


# ── nearby ────────────────────────────────────────────────────────────


def test_nearby_lists_other_crews_pending_stops_within_radius_nearest_first(world):
    request = _raise(world)
    result = service.nearby_stops(request, radius_km=5)
    assert result["reference_source"] == "last_collected_stop"
    ids = [s["stop_id"] for s in result["stops"]]
    assert ids == [world["near"].unique_id]
    near = result["stops"][0]
    assert 0.5 < near["distance_km"] < 1.5
    assert near["vehicle_no"] == "TN02CD5678"
    assert near["assignment_id"] == world["trip2"].unique_id
    assert "Driver Two" in near["crew"]

    wide = service.nearby_stops(request, radius_km=50)
    assert [s["stop_id"] for s in wide["stops"]] == [world["near"].unique_id, world["far"].unique_id]


def test_nearby_uses_position_sent_with_request(world):
    request = _raise(world, latitude=FAR[0], longitude=FAR[1])
    result = service.nearby_stops(request, radius_km=1)
    assert result["reference_source"] == "request"
    assert [s["stop_id"] for s in result["stops"]] == [world["far"].unique_id]


def test_nearby_skips_collected_carried_and_in_progress_stops(world):
    DailyTripCollectionPoint.objects.filter(pk=world["near"].pk).update(
        status=DailyTripCollectionPoint.STATUS_IN_PROGRESS)
    DailyTripCollectionPoint.objects.filter(pk=world["far"].pk).update(
        status=DailyTripCollectionPoint.STATUS_COLLECTED, is_collected=True)
    request = _raise(world)
    assert service.nearby_stops(request, radius_km=50)["stops"] == []


# ── assign ────────────────────────────────────────────────────────────


def test_assign_moves_stop_to_requester_and_off_the_other_crew(world):
    request = _raise(world)
    decided = service.assign_stops(
        request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])

    assert decided.status == TripExtraCollectionRequest.STATUS_ASSIGNED
    assert decided.reviewed_by_id == world["supervisor"].staff_unique_id
    [moved] = decided.assigned_stops
    assert moved["source_assignment_id"] == world["trip2"].unique_id

    new_stop = DailyTripCollectionPoint.objects.get(pk=moved["new_stop_id"])
    assert new_stop.trip_assignment_id == world["trip1"].unique_id
    assert new_stop.status == DailyTripCollectionPoint.STATUS_PENDING
    assert new_stop.sequence == 2
    assert world["trip1"].pending_bin_stops().count() == 1

    world["near"].refresh_from_db()
    assert world["near"].carried_to_assignment == world["trip1"].unique_id
    # Gone from crew 2's trip (soft-deleted), with the reason kept as audit.
    assert world["near"].is_deleted
    assert world["trip1"].unique_id in world["near"].status_reason
    assert list(
        DailyTripCollectionPoint.objects.filter(
            trip_assignment_id=world["trip2"].unique_id, is_deleted=False,
        ).values_list("pk", flat=True)
    ) == [world["far"].pk]
    # Crew 2 keeps only its far stop.
    assert list(world["trip2"].pending_bin_stops().values_list("pk", flat=True)) == [world["far"].pk]

    assert _notes(world["driver1"], StaffNotification.TYPE_EXTRA_COLLECTION_ASSIGNED).count() == 1
    assert _notes(world["driver2"], StaffNotification.TYPE_STOP_REASSIGNED).count() == 1
    assert _notes(world["operator2"], StaffNotification.TYPE_STOP_REASSIGNED).count() == 1


def test_same_crew_on_both_trips_gets_only_the_added_notice(world, staff_template):
    """Driver runs both trips: taking stops from their own later trip must
    not tell them the stops went to "another crew"."""
    DailyTripAssignment.objects.filter(pk=world["trip2"].pk).update(
        staff_template_id=staff_template.unique_id)
    second = DailyTripCollectionPoint.objects.create(
        trip_assignment_id=world["trip2"].unique_id,
        collection_point_id=world["near"].collection_point_id,
        bin_id=world["far"].bin_id, sequence=3,
        status=DailyTripCollectionPoint.STATUS_PENDING,
        company_id=world["trip2"].company_id, project_id=world["trip2"].project_id,
    )
    DailyTripCollectionPoint.objects.filter(pk=world["far"].pk).update(is_deleted=True)
    request = _raise(world)
    service.assign_stops(
        request, reviewed_by=world["supervisor"],
        stop_ids=[world["near"].unique_id, second.unique_id])

    [added] = _notes(world["driver1"], StaffNotification.TYPE_EXTRA_COLLECTION_ASSIGNED)
    assert "Near CP (2 bins)" in added.message
    assert not _notes(world["driver1"], StaffNotification.TYPE_STOP_REASSIGNED).exists()
    assert not _notes(world["driver2"], StaffNotification.TYPE_STOP_REASSIGNED).exists()


def test_assign_is_all_or_nothing_when_a_stop_was_collected_meanwhile(world):
    request = _raise(world)
    DailyTripCollectionPoint.objects.filter(pk=world["far"].pk).update(
        status=DailyTripCollectionPoint.STATUS_COLLECTED, is_collected=True)
    with pytest.raises(service.ExtraCollectionError):
        service.assign_stops(
            request, reviewed_by=world["supervisor"],
            stop_ids=[world["near"].unique_id, world["far"].unique_id])
    request.refresh_from_db()
    assert request.status == TripExtraCollectionRequest.STATUS_PENDING
    world["near"].refresh_from_db()
    assert not world["near"].carried_to_assignment
    assert world["trip1"].pending_bin_stops().count() == 0


def test_assign_refused_once_requester_trip_has_ended(world):
    request = _raise(world)
    world["trip1"].mark_ended()
    with pytest.raises(service.ExtraCollectionUnavailable):
        service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])


def test_other_crew_can_finish_after_losing_its_last_stop(world):
    DailyTripCollectionPoint.objects.filter(pk=world["far"].pk).update(
        status=DailyTripCollectionPoint.STATUS_COLLECTED, is_collected=True)
    request = _raise(world)
    service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])
    trip2 = DailyTripAssignment.objects.get(pk=world["trip2"].pk)
    assert not trip2.has_pending_stops()
    assert trip2.mark_completed_if_all_cps_collected(auto_end=False) is True


def test_other_crew_scanning_moved_stop_is_told_it_went_to_another_crew(world):
    request = _raise(world)
    service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])
    world["near"].refresh_from_db()
    with pytest.raises(OperatorFlowError) as exc:
        raise_if_stop_unwritable(world["trip2"], world["near"])
    assert exc.value.code == "STOP_CARRIED_OVER"
    assert "another crew" in exc.value.message


def test_other_crew_scanning_moved_bin_gets_another_crew_not_not_on_trip(world):
    request = _raise(world)
    service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])
    bin_obj = Bins.objects.get(unique_id=world["near"].bin_id)
    with pytest.raises(OperatorFlowError) as exc:
        validate_bin_against_assignment(bin_obj, world["trip2"])
    assert exc.value.code == "STOP_CARRIED_OVER"


def test_moved_stop_is_not_recreated_on_the_giving_trip(world):
    TripPlanCollectionPoint.objects.create(
        trip_plan_id=world["trip2"].trip_plan_id,
        collection_type=TripPlanCollectionPoint.COLLECTION_TYPE_BIN,
        collection_point_id=world["near"].collection_point_id,
        bin_id=world["near"].bin_id, sequence=1, is_active=True,
    )
    request = _raise(world)
    service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])
    ensure_assignment_collection_points(world["trip2"])
    assert not DailyTripCollectionPoint.objects.filter(
        trip_assignment_id=world["trip2"].unique_id,
        bin_id=world["near"].bin_id, is_deleted=False,
    ).exists()


def test_household_stop_can_be_assigned(world, household_customer):
    house = DailyTripHouseholdCollection.objects.create(
        trip_assignment_id=world["trip2"].unique_id, customer_id=household_customer.unique_id,
        collection_type=DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD, sequence=3,
        status=DailyTripHouseholdCollection.STATUS_PENDING,
        company_id=world["trip2"].company_id, project_id=world["trip2"].project_id,
    )
    request = _raise(world)
    assert house.unique_id in [s["stop_id"] for s in service.nearby_stops(request, 5)["stops"]]
    service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[house.unique_id])
    assert world["trip1"].pending_household_stops().filter(customer_id=household_customer.unique_id).exists()
    assert not world["trip2"].pending_household_stops().exists()


# ── not assigned / expiry / cancel ────────────────────────────────────


def test_decline_sends_crew_for_weighment(world):
    request = _raise(world)
    decided = service.decline(request, reviewed_by=world["supervisor"], remarks="Nothing close by")
    assert decided.status == TripExtraCollectionRequest.STATUS_NOT_ASSIGNED
    [note] = _notes(world["driver1"], StaffNotification.TYPE_EXTRA_COLLECTION_NOT_ASSIGNED)
    assert "weighment" in note.message
    assert note.data["next_action"] == "weighment"
    world["near"].refresh_from_db()
    assert not world["near"].carried_to_assignment


def test_expired_request_cannot_be_decided_and_expiry_is_kept(world):
    request = _raise(world)
    TripExtraCollectionRequest.objects.filter(pk=request.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1))
    request.refresh_from_db()
    with pytest.raises(service.ExtraCollectionUnavailable):
        service.assign_stops(request, reviewed_by=world["supervisor"], stop_ids=[world["near"].unique_id])
    request.refresh_from_db()
    assert request.status == TripExtraCollectionRequest.STATUS_EXPIRED
    assert _notes(world["driver1"], StaffNotification.TYPE_EXTRA_COLLECTION_EXPIRED).count() == 1


def test_timeout_processor_expires_overdue_requests_once(world):
    request = _raise(world)
    TripExtraCollectionRequest.objects.filter(pk=request.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1))
    assert service.process_timeouts() == {"expired": 1}
    assert service.process_timeouts() == {"expired": 0}


def test_cancel_pending_when_trip_ends(world):
    request = _raise(world)
    assert service.cancel_pending_for_trip(world["trip1"], reason="ended") == 1
    request.refresh_from_db()
    assert request.status == TripExtraCollectionRequest.STATUS_CANCELLED


# ── supervisor API ────────────────────────────────────────────────────


def _call(user, method, action, unique_id, data=None, query=None):
    factory = APIRequestFactory()
    path = f"/extra-collection-requests/{unique_id}/{action}/"
    request = factory.post(path, data or {}, format="json") if method == "post" else factory.get(path, query or {})
    force_authenticate(request, user=user)
    view = TripExtraCollectionRequestViewSet.as_view({method: action.replace("-", "_")})
    return view(request, unique_id=unique_id)


def test_api_nearby_then_assign_by_plan_supervisor(world):
    request = _raise(world)
    nearby = _call(world["supervisor"], "get", "nearby-stops", request.unique_id, query={"radius_km": 5})
    assert nearby.status_code == 200, nearby.data
    assert [s["stop_id"] for s in nearby.data["stops"]] == [world["near"].unique_id]

    response = _call(world["supervisor"], "post", "assign", request.unique_id,
                     {"stop_ids": [world["near"].unique_id]})
    assert response.status_code == 200, response.data
    assert response.data["status"] == "Assigned"

    again = _call(world["supervisor"], "post", "decline", request.unique_id)
    assert again.status_code == 409


def test_api_assign_requires_stop_ids(world):
    request = _raise(world)
    response = _call(world["supervisor"], "post", "assign", request.unique_id, {"stop_ids": []})
    assert response.status_code == 400


def test_api_refuses_staff_who_do_not_supervise_the_plan(world, company, project):
    request = _raise(world)
    stranger = Staffcreation.objects.create(
        employee_name="Someone Else", company_id=company.unique_id, project_id=project.unique_id)
    response = _call(stranger, "post", "decline", request.unique_id)
    assert response.status_code == 403


# ── web raise form ────────────────────────────────────────────────────


def _list_call(user, action, query=None, data=None):
    factory = APIRequestFactory()
    if data is not None:
        request = factory.post("/extra-collection-requests/", data, format="json")
        method = {"post": "create"}
    else:
        request = factory.get(f"/extra-collection-requests/{action}/", query or {})
        method = {"get": action.replace("-", "_")}
    force_authenticate(request, user=user)
    return TripExtraCollectionRequestViewSet.as_view(method)(request)


def test_eligible_trips_marks_which_trips_can_raise(world):
    response = _list_call(world["supervisor"], "eligible-trips")
    assert response.status_code == 200, response.data
    by_id = {row["unique_id"]: row for row in response.data}
    assert by_id[world["trip1"].unique_id]["eligible"] is True
    assert by_id[world["trip2"].unique_id]["eligible"] is False
    assert "still to collect" in by_id[world["trip2"].unique_id]["reason"]


def test_supervisor_raises_from_web_on_crews_behalf(world):
    response = _list_call(world["supervisor"], None, data={
        "assignment_id": world["trip1"].unique_id, "spare_capacity_kg": 300, "note": "Phoned in"})
    assert response.status_code == 201, response.data
    assert response.data["status"] == "Pending"
    assert response.data["requested_by_id"] == world["supervisor"].staff_unique_id
    again = _list_call(world["supervisor"], None, data={"assignment_id": world["trip1"].unique_id})
    assert again.status_code == 409


def test_web_raise_refused_for_trip_with_stops_left(world):
    response = _list_call(world["supervisor"], None, data={"assignment_id": world["trip2"].unique_id})
    assert response.status_code == 400, response.data
    assert not TripExtraCollectionRequest.objects.exists()


def test_driver_on_web_only_sees_and_raises_for_own_trip(world):
    rows = _list_call(world["driver1"], "eligible-trips").data
    assert [row["unique_id"] for row in rows] == [world["trip1"].unique_id]
    other = _list_call(world["driver1"], None, data={"assignment_id": world["trip2"].unique_id})
    assert other.status_code == 400
    own = _list_call(world["driver1"], None, data={"assignment_id": world["trip1"].unique_id})
    assert own.status_code == 201, own.data

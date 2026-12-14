from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.trip_weighment import TripWeighment
from app.services.trip_weighment_service import (
    create_weighment,
    delete_weighment,
    split_equally,
    update_weighment,
    weighing_state,
)

COLLECTED = DailyTripCollectionPoint.STATUS_COLLECTED


def _trip(company, project, status="In Progress"):
    return DailyTripAssignment.objects.create(
        trip_date=timezone.localdate(),
        status=status,
        scheduled_time="07:00",
        company_id=company.unique_id,
        project_id=project.unique_id,
    )


def _bin(trip, seq, status=COLLECTED, weight=None):
    tcp = DailyTripCollectionPoint.objects.create(
        trip_assignment_id=trip.unique_id,
        sequence=seq,
        bin_id=f"BIN-{seq}",
        status=status,
        collected_weight_kg=weight,
        company_id=trip.company_id,
        project_id=trip.project_id,
    )
    if status == COLLECTED:
        BinCollectionEvent.objects.create(
            trip_assignment_id=trip.unique_id,
            trip_collection_point_id=tcp.unique_id,
            bin_id=tcp.bin_id,
            collected_weight_kg=weight,
            status=BinCollectionEvent.STATUS_COLLECTED,
        )
    return tcp


def _weigh(trip, at=None, **data):
    data.setdefault("weighed_at", at or timezone.now())
    return create_weighment(
        trip_assignment_id=trip.unique_id,
        data=data,
        company_id=trip.company_id,
        project_id=trip.project_id,
    )


def _weights(*tcps):
    out = []
    for tcp in tcps:
        tcp.refresh_from_db()
        out.append(tcp.collected_weight_kg)
    return out


def test_split_equally_adds_up_exactly():
    shares = split_equally(Decimal("100.00"), 3)
    assert shares == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]
    assert sum(shares) == Decimal("100.00")


@pytest.mark.django_db
def test_allocated_weights_reach_today_history_and_revert_on_delete(company, project):
    from app.serializers.operator_mobile.trip_today_serializer import MyTripTodaySerializer, TripCollectionPointSerializer
    from app.viewsets.operator_mobile.trip_history_viewset import _serialize_event, _serialize_summary

    trip = _trip(company, project)
    points = [_bin(trip, seq) for seq in range(1, 26)]
    today = MyTripTodaySerializer(context={})
    point_serializer = TripCollectionPointSerializer(context={})
    assert Decimal(today.get_total_collected_weight_kg(trip)) == Decimal('0')

    weighment = _weigh(trip, weighment_type='PLANT', net_weight_kg='100')
    points[24].refresh_from_db()
    assert Decimal(today.get_total_collected_weight_kg(trip)) == Decimal('100')
    assert today.get_weighment_revision(trip)
    assert point_serializer.get_weight_source(points[24]) == 'weighbridge_allocated'
    assert Decimal(_serialize_summary(trip)['total_weight_kg']) == Decimal('100')
    event = BinCollectionEvent.objects.get(trip_collection_point_id=points[24].unique_id)
    assert _serialize_event(event, {points[24].unique_id})['collected_weight_kg'] == '4.00'

    weighment = update_weighment(weighment, {
        'weighment_type': 'PLANT', 'net_weight_kg': '125',
    })
    points[24].refresh_from_db()
    assert Decimal(today.get_total_collected_weight_kg(trip)) == Decimal('125')
    assert points[24].collected_weight_kg == Decimal('5.00')

    delete_weighment(weighment)
    points[24].refresh_from_db()
    event.refresh_from_db()
    assert Decimal(today.get_total_collected_weight_kg(trip)) == Decimal('0')
    assert today.get_weighment_revision(trip) is None
    assert TripCollectionPointSerializer(context={}).get_weight_source(points[24]) is None
    assert _serialize_event(event)['collected_weight_kg'] is None


@pytest.mark.django_db
def test_plant_only_weighment_divides_net_by_collected_bins(company, project):
    trip = _trip(company, project)
    a, b, c = _bin(trip, 1), _bin(trip, 2), _bin(trip, 3)
    _bin(trip, 4, status=DailyTripCollectionPoint.STATUS_MISSED)

    w = _weigh(trip, weighment_type="PLANT", gross_weight_kg="9200", tare_weight_kg="8000")

    assert w.net_weight_kg == Decimal("1200.00")
    assert w.bin_count == 3
    assert _weights(a, b, c) == [Decimal("400.00")] * 3
    events = BinCollectionEvent.objects.filter(trip_assignment_id=trip.unique_id)
    assert {e.collected_weight_kg for e in events} == {Decimal("400.00")}


@pytest.mark.django_db
def test_nearby_then_plant_is_cumulative(company, project):
    trip = _trip(company, project)
    a, b = _bin(trip, 1), _bin(trip, 2)
    t0 = timezone.now()

    first = _weigh(trip, at=t0, net_weight_kg="800", trip_collection_point_ids=[a.unique_id, b.unique_id])
    assert first.allocated_weight_kg == Decimal("800.00")

    c = _bin(trip, 3)
    state = weighing_state(trip)
    assert [p["trip_collection_point_id"] for p in state["pending_bins"]] == [c.unique_id]
    assert state["previous_net_weight_kg"] == Decimal("800.00")

    plant = _weigh(trip, at=t0 + timedelta(hours=1), weighment_type="PLANT", net_weight_kg="1250")
    assert plant.previous_net_weight_kg == Decimal("800.00")
    assert plant.allocated_weight_kg == Decimal("450.00")
    assert _weights(a, b, c) == [Decimal("400.00"), Decimal("400.00"), Decimal("450.00")]


@pytest.mark.django_db
def test_two_nearby_weighments_deduct_previous_load(company, project):
    """10-stop trip: nearby weighbridge after stops 1–2, again after 3–5.
    The 2nd reading includes stops 1–2 (vehicle not unloaded), so their
    weight is deducted and only the rest is split over stops 3–5."""
    trip = _trip(company, project)
    t0 = timezone.now()
    s1, s2 = _bin(trip, 1), _bin(trip, 2)
    first = _weigh(trip, at=t0, net_weight_kg="400", trip_collection_point_ids=[s1.unique_id, s2.unique_id])
    assert first.allocated_weight_kg == Decimal("400.00")

    s3, s4, s5 = _bin(trip, 3), _bin(trip, 4), _bin(trip, 5)
    state = weighing_state(trip)
    # Stops 1–2 are not offered again; 6–10 are not collected yet.
    assert [p["trip_collection_point_id"] for p in state["pending_bins"]] == [s3.unique_id, s4.unique_id, s5.unique_id]

    second = _weigh(trip, at=t0 + timedelta(hours=1), net_weight_kg="1000",
                    trip_collection_point_ids=[s3.unique_id, s4.unique_id, s5.unique_id])
    assert second.previous_net_weight_kg == Decimal("400.00")
    assert second.allocated_weight_kg == Decimal("600.00")  # 1000 − 400
    assert _weights(s1, s2, s3, s4, s5) == [Decimal("200.00")] * 5


@pytest.mark.django_db
def test_unloaded_vehicle_does_not_subtract_previous(company, project):
    trip = _trip(company, project)
    a, b = _bin(trip, 1), _bin(trip, 2)
    t0 = timezone.now()
    _weigh(trip, at=t0, net_weight_kg="500", trip_collection_point_ids=[a.unique_id])
    w = _weigh(
        trip, at=t0 + timedelta(minutes=30), net_weight_kg="300",
        is_cumulative=False, trip_collection_point_ids=[b.unique_id],
    )
    assert w.allocated_weight_kg == Decimal("300.00")
    assert _weights(a, b) == [Decimal("500.00"), Decimal("300.00")]


@pytest.mark.django_db
def test_rejects_net_not_above_previous_and_reweighing_bins(company, project):
    trip = _trip(company, project)
    a, b = _bin(trip, 1), _bin(trip, 2)
    t0 = timezone.now()
    _weigh(trip, at=t0, net_weight_kg="500", trip_collection_point_ids=[a.unique_id])

    with pytest.raises(ValidationError):
        _weigh(trip, at=t0 + timedelta(minutes=5), net_weight_kg="450", trip_collection_point_ids=[b.unique_id])
    with pytest.raises(ValidationError):
        _weigh(trip, at=t0 + timedelta(minutes=5), net_weight_kg="900", trip_collection_point_ids=[a.unique_id])
    with pytest.raises(ValidationError):
        _weigh(trip, at=t0 - timedelta(minutes=5), net_weight_kg="900", trip_collection_point_ids=[b.unique_id])


@pytest.mark.django_db
def test_nothing_can_be_weighed_after_plant(company, project):
    trip = _trip(company, project)
    _bin(trip, 1)
    t0 = timezone.now()
    _weigh(trip, at=t0, weighment_type="PLANT", net_weight_kg="500")
    late = _bin(trip, 2)
    with pytest.raises(ValidationError):
        _weigh(trip, at=t0 + timedelta(minutes=5), net_weight_kg="900", trip_collection_point_ids=[late.unique_id])


@pytest.mark.django_db
def test_cancelled_trip_rejected(company, project):
    trip = _trip(company, project, status=DailyTripAssignment.STATUS_CANCELLED)
    _bin(trip, 1)
    with pytest.raises(ValidationError):
        _weigh(trip, weighment_type="PLANT", net_weight_kg="500")


@pytest.mark.django_db
def test_delete_restores_previous_weights_and_only_latest(company, project):
    trip = _trip(company, project)
    a, b = _bin(trip, 1), _bin(trip, 2)
    t0 = timezone.now()
    first = _weigh(trip, at=t0, net_weight_kg="500", trip_collection_point_ids=[a.unique_id])
    second = _weigh(trip, at=t0 + timedelta(minutes=10), net_weight_kg="800", trip_collection_point_ids=[b.unique_id])

    with pytest.raises(ValidationError):
        delete_weighment(first)

    delete_weighment(second)
    delete_weighment(TripWeighment.objects.get(pk=first.pk))

    assert _weights(a, b) == [None, None]
    assert weighing_state(trip)["weighment_count"] == 0
    assert len(weighing_state(trip)["pending_bins"]) == 2


@pytest.mark.django_db
def test_bins_with_weight_are_hidden_and_subtracted_once(company, project):
    """A bin whose weight was entered on the bin event is not offered for
    splitting, but it is in the vehicle, so its weight comes off the
    reading — once, at the first weighment it was in the vehicle for."""
    trip = _trip(company, project)
    t0 = timezone.now()
    weighed_by_hand = _bin(trip, 1, weight=Decimal("50"))
    a = _bin(trip, 2)
    DailyTripCollectionPoint.objects.filter(pk__in=[weighed_by_hand.pk, a.pk]).update(
        collected_at=t0 - timedelta(minutes=30)
    )
    old_zero = _bin(trip, 3, weight=Decimal("0"))  # 0 = no weight (legacy blank)

    state = weighing_state(trip)
    assert {p["trip_collection_point_id"] for p in state["pending_bins"]} == {a.unique_id, old_zero.unique_id}
    assert [p["trip_collection_point_id"] for p in state["bins_with_weight"]] == [weighed_by_hand.unique_id]

    with pytest.raises(ValidationError):  # a bin with a weight cannot be picked
        _weigh(trip, at=t0, net_weight_kg="700", trip_collection_point_ids=[weighed_by_hand.unique_id])

    first = _weigh(trip, at=t0, net_weight_kg="750", trip_collection_point_ids=[a.unique_id])
    assert first.existing_weight_kg == Decimal("50.00")
    assert first.allocated_weight_kg == Decimal("700.00")

    plant = _weigh(trip, at=t0 + timedelta(hours=1), weighment_type="PLANT", net_weight_kg="1000")
    assert plant.existing_weight_kg == Decimal("0")  # already subtracted at the first one
    assert plant.allocated_weight_kg == Decimal("250.00")
    assert _weights(weighed_by_hand, a, old_zero) == [Decimal("50.00"), Decimal("700.00"), Decimal("250.00")]

    delete_weighment(plant)
    delete_weighment(TripWeighment.objects.get(pk=first.pk))
    assert _weights(weighed_by_hand) == [Decimal("50.00")]


@pytest.mark.django_db
def test_bin_with_weight_collected_after_nearby_weighment_waits_for_next(company, project):
    trip = _trip(company, project)
    t0 = timezone.now()
    a = _bin(trip, 1)
    later = _bin(trip, 2, weight=Decimal("40"))
    DailyTripCollectionPoint.objects.filter(pk=later.pk).update(collected_at=t0 + timedelta(minutes=20))

    first = _weigh(trip, at=t0, net_weight_kg="300", trip_collection_point_ids=[a.unique_id])
    assert first.existing_weight_kg == Decimal("0")
    c = _bin(trip, 3)
    plant = _weigh(trip, at=t0 + timedelta(hours=1), weighment_type="PLANT", net_weight_kg="500")
    assert plant.existing_weight_kg == Decimal("40.00")
    assert _weights(c) == [Decimal("160.00")]


# ---------------------------------------------------------------------------
# API (viewset) — trip-state, create, delete through the web endpoints
# ---------------------------------------------------------------------------

from rest_framework.test import APIRequestFactory, force_authenticate  # noqa: E402

from app.viewsets.core_modules.daily_operations.trip_weighment_viewset import TripWeighmentViewSet  # noqa: E402


@pytest.fixture
def api_trip(bin_plan, collection_point, bin_obj):
    assignment = DailyTripAssignment.objects.create(
        trip_plan_id=bin_plan.unique_id, company_id=bin_plan.company_id,
        project_id=bin_plan.project_id, vehicle_id=bin_plan.vehicle_id,
        trip_date=timezone.localdate(), scheduled_time=bin_plan.scheduled_time,
        status="In Progress",
    )
    tcp = DailyTripCollectionPoint.objects.create(
        trip_assignment_id=assignment.unique_id, collection_point_id=collection_point.unique_id,
        bin_id=bin_obj.unique_id, sequence=1, status=COLLECTED, is_collected=True,
        company_id=assignment.company_id, project_id=assignment.project_id,
    )
    return assignment, tcp


def _call(user, method, action, path, data=None, **kwargs):
    factory = APIRequestFactory()
    request = (
        factory.get(path, data or {}) if method == "get"
        else factory.delete(path) if method == "delete"
        else factory.post(path, data or {}, format="json")
    )
    force_authenticate(request, user=user)
    return TripWeighmentViewSet.as_view({method: action})(request, **kwargs)


@pytest.mark.django_db
def test_api_trip_state_create_and_delete(api_trip, supervisor, collection_point, bin_obj):
    assignment, tcp = api_trip

    state = _call(supervisor, "get", "trip_state", "/trip-weighments/trip-state/",
                  {"trip_assignment_id": assignment.unique_id})
    assert state.status_code == 200, state.data
    assert [b["trip_collection_point_id"] for b in state.data["pending_bins"]] == [tcp.unique_id]
    assert state.data["pending_bins"][0]["collection_point_name"] == collection_point.cp_name

    created = _call(supervisor, "post", "create", "/trip-weighments/", {
        "trip_assignment_id": assignment.unique_id,
        "weighment_type": "PLANT",
        "gross_weight_kg": "8650.50",
        "tare_weight_kg": "8000",
        "ticket_no": "T-77",
    })
    assert created.status_code == 201, created.data
    assert created.data["net_weight_kg"] == "650.50"
    assert created.data["allocations"][0]["bin_name"] == bin_obj.bin_name
    tcp.refresh_from_db()
    assert tcp.collected_weight_kg == Decimal("650.50")

    again = _call(supervisor, "post", "create", "/trip-weighments/", {
        "trip_assignment_id": assignment.unique_id, "weighment_type": "PLANT", "net_weight_kg": "900",
    })
    assert again.status_code == 400

    deleted = _call(supervisor, "delete", "destroy", "/trip-weighments/x/", unique_id=created.data["unique_id"])
    assert deleted.status_code == 204
    tcp.refresh_from_db()
    assert tcp.collected_weight_kg is None


@pytest.mark.django_db
def test_api_unknown_trip_is_rejected(supervisor):
    response = _call(supervisor, "post", "create", "/trip-weighments/", {
        "trip_assignment_id": "TRIP-NOPE", "net_weight_kg": "100",
    })
    assert response.status_code == 400


@pytest.mark.django_db
def test_trip_state_prefills_tare_from_vehicle_then_last_weighment(api_trip, supervisor):
    from app.models.masters.transport_masters.vehicleCreation import VehicleCreation

    assignment, tcp = api_trip
    vehicle = VehicleCreation.objects.get(unique_id=assignment.vehicle_id)

    def state():
        r = _call(supervisor, "get", "trip_state", "/trip-weighments/trip-state/",
                  {"trip_assignment_id": assignment.unique_id})
        assert r.status_code == 200, r.data
        return r.data["tare_weight_kg"], r.data["tare_source"]

    VehicleCreation.objects.filter(pk=vehicle.pk).update(tare_weight_kg=None)
    assert state() == (None, None)

    _weigh(assignment, net_weight_kg=None, gross_weight_kg="8500", tare_weight_kg="7950",
           trip_collection_point_ids=[tcp.unique_id])
    assert state() == (Decimal("7950.00"), "last_weighment")

    VehicleCreation.objects.filter(pk=vehicle.pk).update(tare_weight_kg=Decimal("8000"))
    assert state() == (Decimal("8000.00"), "vehicle")


@pytest.mark.django_db
def test_collected_bin_event_without_weight_is_accepted_then_weighed(
    bin_plan, collection_point, bin_obj, supervisor,
):
    from app.viewsets.core_modules.daily_operations.bin_collection_event_viewset import BinCollectionEventViewSet

    assignment = DailyTripAssignment.objects.create(
        trip_plan_id=bin_plan.unique_id, company_id=bin_plan.company_id,
        project_id=bin_plan.project_id, vehicle_id=bin_plan.vehicle_id,
        trip_date=timezone.localdate(), scheduled_time=bin_plan.scheduled_time,
        status="In Progress",
    )
    tcp = DailyTripCollectionPoint.objects.create(
        trip_assignment_id=assignment.unique_id, collection_point_id=collection_point.unique_id,
        bin_id=bin_obj.unique_id, sequence=1, company_id=assignment.company_id,
        project_id=assignment.project_id,
    )
    request = APIRequestFactory().post("/bin-collection-events/", {
        "trip_assignment_id": assignment.unique_id,
        "trip_collection_point_id": tcp.unique_id,
        "bin_id": bin_obj.unique_id,
        "status": "Collected",
        "driver_latitude": str(collection_point.latitude),
        "driver_longitude": str(collection_point.longitude),
    }, format="json")
    force_authenticate(request, user=supervisor)
    response = BinCollectionEventViewSet.as_view({"post": "create"})(request)
    assert response.status_code == 201, response.data

    tcp.refresh_from_db()
    assert tcp.status == COLLECTED
    assert tcp.collected_weight_kg is None  # waiting for the weighbridge, not 0

    _weigh(assignment, weighment_type="PLANT", net_weight_kg="420")
    tcp.refresh_from_db()
    assert tcp.collected_weight_kg == Decimal("420.00")
    assert BinCollectionEvent.objects.get(trip_collection_point_id=tcp.unique_id).collected_weight_kg == Decimal("420.00")


@pytest.mark.django_db
def test_operator_history_reads_weighbridge_weight_without_event_field_errors(api_trip, operator):
    from app.viewsets.operator_mobile.trip_history_viewset import TripHistoryViewSet
    from app.models.superadmin.role_management.staffUserType import StaffUserType
    from app.models.superadmin.staff_management.staffcreation import Staffcreation

    assignment, tcp = api_trip
    role = StaffUserType.objects.create(name='Company Operator')
    Staffcreation.objects.filter(pk=operator.pk).update(staffusertype_id=role.unique_id)
    operator.refresh_from_db()
    BinCollectionEvent.objects.create(
        trip_assignment_id=assignment.unique_id,
        trip_collection_point_id=tcp.unique_id,
        collection_point_id=tcp.collection_point_id,
        bin_id=tcp.bin_id,
        status=BinCollectionEvent.STATUS_COLLECTED,
    )
    _weigh(assignment, weighment_type='PLANT', net_weight_kg='420')
    request = APIRequestFactory().get('/operator-mobile/trip-history/'+assignment.unique_id+'/')
    force_authenticate(request, user=operator)
    response = TripHistoryViewSet.as_view({'get': 'retrieve'})(request, unique_id=assignment.unique_id)
    assert response.status_code == 200, response.data
    assert Decimal(response.data['total_weight_kg']) == Decimal('420')
    assert response.data['collection_points'][0]['weight_source'] == 'weighbridge_allocated'
    assert response.data['events'][0]['collected_weight_kg'] == '420.00'


@pytest.mark.django_db
def test_api_multipart_create_with_slip_image_and_waste_types(api_trip, supervisor, bin_obj, settings, tmp_path):
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    from app.models.masters.waste_masters.bins import Bins
    from app.models.waste_collection_bluetooth.waste_collection_bluetooth import WasteType

    settings.MEDIA_ROOT = str(tmp_path)
    assignment, tcp = api_trip
    dry = WasteType.objects.create(waste_type_name="Dry Waste")
    Bins.objects.filter(pk=bin_obj.pk).update(wastetype_id=dry.unique_id)
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buf, format="PNG")
    slip = SimpleUploadedFile("slip.png", buf.getvalue(), content_type="image/png")

    state = _call(supervisor, "get", "trip_state", "/trip-weighments/trip-state/",
                  {"trip_assignment_id": assignment.unique_id})
    expected_type = state.data["pending_bins"][0]["waste_type_name"]
    assert expected_type == "Dry Waste"
    assert "waste_types" in state.data

    request = APIRequestFactory().post("/trip-weighments/", {
        "trip_assignment_id": assignment.unique_id,
        "weighment_type": "INTERMEDIATE",
        "net_weight_kg": "300",
        "is_cumulative": "true",
        "trip_collection_point_ids": [tcp.unique_id],
        "slip_image": slip,
    }, format="multipart")
    force_authenticate(request, user=supervisor)
    response = TripWeighmentViewSet.as_view({"post": "create"})(request)
    assert response.status_code == 201, response.data
    assert response.data["slip_image_url"].endswith(".png")
    assert response.data["allocations"][0]["waste_type_name"] == expected_type
    assert response.data["waste_types"] == ["Dry Waste"]
    assert TripWeighment.objects.get(pk=response.data["unique_id"]).slip_image.name.startswith("weighbridge_slips/")


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------

from app.services.trip_weighment_service import update_weighment  # noqa: E402


@pytest.mark.django_db
def test_edit_latest_resplits_with_new_values_and_bins(company, project):
    trip = _trip(company, project)
    a, b, c = _bin(trip, 1), _bin(trip, 2), _bin(trip, 3)
    t0 = timezone.now()
    first = _weigh(trip, at=t0, net_weight_kg="400", trip_collection_point_ids=[a.unique_id])
    second = _weigh(trip, at=t0 + timedelta(minutes=30), net_weight_kg="1000",
                    trip_collection_point_ids=[b.unique_id, c.unique_id])
    assert _weights(b, c) == [Decimal("300.00")] * 2

    # Edit form starts from the trip as if `second` did not exist.
    state = weighing_state(trip, exclude=second.pk)
    assert {p["trip_collection_point_id"] for p in state["pending_bins"]} == {b.unique_id, c.unique_id}
    assert state["previous_net_weight_kg"] == Decimal("400.00")

    # Slip was misread (1100, not 1000) and only bin b was on that load.
    edited = update_weighment(second, {
        "weighment_type": "INTERMEDIATE", "net_weight_kg": Decimal("1100"),
        "weighed_at": t0 + timedelta(minutes=30), "trip_collection_point_ids": [b.unique_id],
        "ticket_no": "T-2",
    })
    assert edited.unique_id == second.unique_id
    assert edited.allocated_weight_kg == Decimal("700.00")
    assert edited.ticket_no == "T-2"
    assert _weights(a, b, c) == [Decimal("400.00"), Decimal("700.00"), None]
    assert [p["trip_collection_point_id"] for p in weighing_state(trip)["pending_bins"]] == [c.unique_id]
    assert first.allocations.count() == 1


@pytest.mark.django_db
def test_failed_edit_changes_nothing(company, project):
    trip = _trip(company, project)
    a = _bin(trip, 1)
    t0 = timezone.now()
    _weigh(trip, at=t0, net_weight_kg="400", trip_collection_point_ids=[a.unique_id])
    b = _bin(trip, 2)
    second = _weigh(trip, at=t0 + timedelta(minutes=5), net_weight_kg="700", trip_collection_point_ids=[b.unique_id])

    with pytest.raises(ValidationError):  # 350 < previous 400
        update_weighment(second, {"net_weight_kg": Decimal("350"), "weighed_at": t0 + timedelta(minutes=5),
                                  "trip_collection_point_ids": [b.unique_id]})
    second.refresh_from_db()
    assert second.net_weight_kg == Decimal("700.00")
    assert _weights(b) == [Decimal("300.00")]
    assert second.allocations.count() == 1


@pytest.mark.django_db
def test_earlier_weighment_allows_slip_details_only(company, project):
    trip = _trip(company, project)
    a, b = _bin(trip, 1), _bin(trip, 2)
    t0 = timezone.now()
    first = _weigh(trip, at=t0, net_weight_kg="400", trip_collection_point_ids=[a.unique_id])
    _weigh(trip, at=t0 + timedelta(minutes=5), net_weight_kg="700", trip_collection_point_ids=[b.unique_id])

    with pytest.raises(ValidationError):
        update_weighment(first, {"net_weight_kg": Decimal("450")})

    update_weighment(first, {"details_only": True, "ticket_no": " WB-9 ", "weighbridge_name": "Sri Murugan",
                             "net_weight_kg": Decimal("999")})
    first.refresh_from_db()
    assert (first.ticket_no, first.weighbridge_name, first.net_weight_kg) == ("WB-9", "Sri Murugan", Decimal("400.00"))
    assert _weights(a) == [Decimal("400.00")]


@pytest.mark.django_db
def test_api_patch_edits_latest(api_trip, supervisor):
    assignment, tcp = api_trip
    created = _call(supervisor, "post", "create", "/trip-weighments/", {
        "trip_assignment_id": assignment.unique_id, "weighment_type": "PLANT", "net_weight_kg": "500",
    })
    assert created.status_code == 201, created.data

    request = APIRequestFactory().patch(f"/trip-weighments/{created.data['unique_id']}/", {
        "weighment_type": "PLANT", "gross_weight_kg": "8600", "tare_weight_kg": "8000",
        "remarks": "corrected",
    }, format="multipart")
    force_authenticate(request, user=supervisor)
    response = TripWeighmentViewSet.as_view({"patch": "partial_update"})(request, unique_id=created.data["unique_id"])
    assert response.status_code == 200, response.data
    assert response.data["net_weight_kg"] == "600.00"
    assert response.data["remarks"] == "corrected"
    tcp.refresh_from_db()
    assert tcp.collected_weight_kg == Decimal("600.00")


# ---------------------------------------------------------------------------
# read-slip: weighbridge slip OCR (Gemini mocked)
# ---------------------------------------------------------------------------

from app.services import weighbridge_ocr_service  # noqa: E402


def _slip_upload():
    from django.core.files.uploadedfile import SimpleUploadedFile
    return SimpleUploadedFile("slip.png", b"\x89PNG fake", content_type="image/png")


def _read_slip(user, data):
    request = APIRequestFactory().post("/trip-weighments/read-slip/", data, format="multipart")
    force_authenticate(request, user=user)
    return TripWeighmentViewSet.as_view({"post": "read_slip"})(request)


@pytest.mark.django_db
def test_read_slip_returns_values_and_flags_other_vehicle(api_trip, supervisor, monkeypatch):
    assignment, _ = api_trip
    monkeypatch.setattr(weighbridge_ocr_service, "read_weighbridge_slip", lambda img, mime: {
        "data": {"ticket_no": "4521", "vehicle_no": "XX 99 ZZ 0000", "weighed_at": "2020-06-14T16:59",
                 "gross_weight_kg": 12500,
                 "tare_weight_kg": 8200, "net_weight_kg": 4300},
        "warnings": [], "model": "test", "usage": {},
    })
    response = _read_slip(supervisor, {"slip_image": _slip_upload(), "trip_assignment_id": assignment.unique_id})
    assert response.status_code == 200, response.data
    assert response.data["data"]["net_weight_kg"] == 4300
    assert any("does not match this trip's vehicle" in w for w in response.data["warnings"])
    assert any("Slip date 2020-06-14 is not the trip date" in w for w in response.data["warnings"])
    assert not TripWeighment.objects.exists()  # reading a slip saves nothing


@pytest.mark.django_db
def test_read_slip_matching_vehicle_ignores_spacing(api_trip, supervisor, monkeypatch):
    assignment, _ = api_trip
    plate = assignment.vehicle.vehicle_no
    monkeypatch.setattr(weighbridge_ocr_service, "read_weighbridge_slip", lambda img, mime: {
        "data": {"vehicle_no": f" {plate[:2]} {plate[2:].lower()} ",
                 "weighed_at": f"{assignment.trip_date.isoformat()}T10:42"}, "warnings": [], "model": "t", "usage": {},
    })
    response = _read_slip(supervisor, {"slip_image": _slip_upload(), "trip_assignment_id": assignment.unique_id})
    assert response.status_code == 200, response.data
    assert response.data["warnings"] == []


@pytest.mark.django_db
def test_read_slip_requires_image_and_reports_ocr_errors(supervisor, monkeypatch):
    assert _read_slip(supervisor, {}).status_code == 400

    def fail(img, mime):
        raise weighbridge_ocr_service.WeighbridgeOcrError("Gemini is busy right now")
    monkeypatch.setattr(weighbridge_ocr_service, "read_weighbridge_slip", fail)
    response = _read_slip(supervisor, {"slip_image": _slip_upload()})
    assert response.status_code == 400
    assert "busy" in str(response.data["detail"])


def test_ocr_falls_back_to_next_model_when_busy(settings, monkeypatch):
    import json as _json

    settings.GEMINI_API_KEY = "test-key"
    settings.GEMINI_MODEL = "main-model"
    settings.GEMINI_FALLBACK_MODELS = "busy-model, good-model"
    monkeypatch.setattr(weighbridge_ocr_service, "RETRY_DELAY", 0)
    calls = []

    class Resp:
        def __init__(self, code, body):
            self.status_code, self._body, self.text = code, body, ""

        def json(self):
            return self._body

    def fake_post(url, **kwargs):
        calls.append(url.split("/models/")[1].split(":")[0])
        if calls[-1] != "good-model":
            return Resp(503, {"error": {"message": "high demand"}})
        slip = {"gross_weight_kg": 12500, "tare_weight_kg": 8200, "net_weight_kg": 4200}
        return Resp(200, {"candidates": [{"content": {"parts": [{"text": _json.dumps(slip)}]}}]})

    monkeypatch.setattr(weighbridge_ocr_service.requests, "post", fake_post)
    result = weighbridge_ocr_service.read_weighbridge_slip(b"img", "image/png")
    assert calls == ["main-model", "busy-model", "good-model"]
    assert result["model"] == "good-model"
    assert any("net reads 4200" in w for w in result["warnings"])  # gross − tare ≠ net

from datetime import timedelta

import pytest
from django.utils import timezone

from app.services import extra_collection_service as service
from app.services import manual_extra_collection as manual
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.trip_extra_collection_request import TripExtraCollectionRequest
from app.models.core_modules.notifications.staff_notification import StaffNotification
from app.models.masters.waste_masters.bins import Bins
from app.models.superadmin.staff_management.staffcreation import Staffcreation
from app.models.waste_collection_bluetooth.waste_collection_bluetooth import WasteType
from app.serializers.operator_mobile.trip_today_serializer import extra_collection_history, TripCollectionPointSerializer
from app.viewsets.operator_mobile.helpers import validate_bin_against_assignment, raise_if_moved_away, OperatorFlowError
from .test_extra_collection import world, _raise, _bin, _stop, _call

pytestmark = pytest.mark.django_db


@pytest.fixture
def free_bin(world, company, project, district, city, waste_type_obj):
    return _bin(company, project, district, city, world['near'].collection_point,
                waste_type_obj, 'Unassigned test bin')


def assign(world, request, ids):
    return service.assign_stops(request, reviewed_by=world['supervisor'], stop_ids=ids)


def test_manual_search_without_gps_and_unassigned_bin_can_be_collected(world, free_bin):
    request = _raise(world)
    rows = manual.candidates(request, reviewer=world['supervisor'], area='all')['stops']
    assert any(row['stop_id'] == 'bin:'+free_bin.unique_id and row['eligible'] for row in rows)
    result = assign(world, request, ['bin:'+free_bin.unique_id])
    stop = DailyTripCollectionPoint.objects.get(unique_id=result.assigned_stops[0]['new_stop_id'])
    assert stop.status == DailyTripCollectionPoint.STATUS_PENDING
    assert stop.is_collected is False
    assert validate_bin_against_assignment(free_bin, world['trip1']).pk == stop.pk
    assert TripCollectionPointSerializer(context={}).get_extra_stop(stop)['origin'] == 'unassigned'


def test_manual_endpoint_search_filters_and_permission(world, free_bin, company, project):
    request = _raise(world)
    found = _call(world['supervisor'], 'get', 'manual-stops', request.unique_id,
                  query={'area': 'all', 'term': free_bin.bin_name})
    assert found.status_code == 200, found.data
    assert found.data['stops'][0]['stop_id'] == 'bin:'+free_bin.unique_id
    assert found.data['selected_area'] == 'all'
    assert found.data['areas']
    stranger = Staffcreation.objects.create(
        employee_name='No Access', company_id=company.unique_id, project_id=project.unique_id)
    denied = _call(stranger, 'get', 'manual-stops', request.unique_id)
    assert denied.status_code == 403


def test_manual_transfer_preserves_history_and_rejects_stale_source_collection(world):
    request = _raise(world)
    result = assign(world, request, ['bin:'+world['near'].bin_id])
    history = extra_collection_history(world['trip2'].unique_id)
    assert history[0]['target_assignment_id'] == world['trip1'].unique_id
    assert history[0]['source_stop_id'] == world['near'].unique_id
    assert result.assigned_stops[0]['origin'] == 'transfer'
    with pytest.raises(OperatorFlowError) as exc:
        raise_if_moved_away(world['trip2'], DailyTripCollectionPoint,
                           collection_point_id=world['near'].collection_point_id, bin_id=world['near'].bin_id)
    assert exc.value.code == 'STOP_CARRIED_OVER'


@pytest.mark.parametrize('mode', ['manual', 'nearby'])
def test_repeated_assignment_is_idempotent_without_duplicate_notifications(world, mode):
    request = _raise(world)
    ids = ['bin:'+world['near'].bin_id] if mode == 'manual' else [world['near'].unique_id]
    first = assign(world, request, ids)
    count = StaffNotification.objects.count()
    second = assign(world, request, ids)
    assert first.assigned_stops == second.assigned_stops
    assert StaffNotification.objects.count() == count


@pytest.mark.parametrize('stop_status, fragment', [
    (DailyTripCollectionPoint.STATUS_COLLECTED, 'collected'),
    (DailyTripCollectionPoint.STATUS_IN_PROGRESS, 'progress'),
    (DailyTripCollectionPoint.STATUS_MISSED, 'Not available'),
])
def test_stale_selection_blocks_whole_batch_and_retains_photos_history(world, free_bin, stop_status, fragment):
    request = _raise(world)
    DailyTripCollectionPoint.objects.filter(pk=world['near'].pk).update(status=stop_status, is_collected=stop_status == DailyTripCollectionPoint.STATUS_COLLECTED)
    before = StaffNotification.objects.count()
    with pytest.raises(service.ExtraCollectionError, match=fragment):
        assign(world, request, ['bin:'+free_bin.unique_id, 'bin:'+world['near'].bin_id])
    assert not DailyTripCollectionPoint.objects.filter(trip_assignment_id=world['trip1'].unique_id, bin_id=free_bin.unique_id).exists()
    request.refresh_from_db()
    assert request.status == TripExtraCollectionRequest.STATUS_PENDING
    assert StaffNotification.objects.count() == before


def test_collect_later_may_transfer_with_original_reason_in_audit(world):
    request = _raise(world)
    DailyTripCollectionPoint.objects.filter(pk=world['near'].pk).update(status=DailyTripCollectionPoint.STATUS_SKIPPED, status_reason='Return in an hour')
    result = assign(world, request, ['bin:'+world['near'].bin_id])
    assert result.assigned_stops[0]['previous_reason'] == 'Return in an hour'
    assert result.assigned_stops[0]['previous_status'] == DailyTripCollectionPoint.STATUS_SKIPPED


@pytest.mark.parametrize('inactive', ['bin', 'point'])
def test_inactive_rows_shown_with_reasons_but_cannot_be_assigned(world, free_bin, inactive):
    request = _raise(world)
    obj = free_bin if inactive == 'bin' else free_bin.collection_point
    type(obj).objects.filter(pk=obj.pk).update(is_active=False)
    result = manual.candidates(request, reviewer=world['supervisor'], area='all', query=free_bin.bin_name, show_unavailable=True)
    row = next(s for s in result['stops'] if s['stop_id'] == 'bin:'+free_bin.unique_id)
    assert row['eligible'] is False
    with pytest.raises(service.ExtraCollectionError, match='inactive'):
        assign(world, request, [row['stop_id']])


def test_incompatible_waste_and_duplicate_active_assignment_are_blocked(world, free_bin):
    request = _raise(world)
    waste = WasteType.objects.create(waste_type_name='Incompatible')
    Bins.objects.filter(pk=free_bin.pk).update(wastetype_id=waste.unique_id)
    with pytest.raises(service.ExtraCollectionError, match='incompatible'):
        assign(world, request, ['bin:'+free_bin.unique_id])
    _stop(world['trip1'], world['near'].collection_point, world['near'].bin)
    with pytest.raises(service.ExtraCollectionError, match='Already on'):
        assign(world, request, ['bin:'+world['near'].bin_id])


def test_closed_source_and_expired_request_cannot_move_work(world, free_bin):
    request = _raise(world)
    DailyTripAssignment.objects.filter(pk=world['trip2'].pk).update(status=DailyTripAssignment.STATUS_COMPLETED)
    with pytest.raises(service.ExtraCollectionError, match='closed'):
        assign(world, request, ['bin:'+world['near'].bin_id])
    TripExtraCollectionRequest.objects.filter(pk=request.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    with pytest.raises(service.ExtraCollectionUnavailable, match='expired'):
        assign(world, request, ['bin:'+free_bin.unique_id])


def test_ended_target_and_vehicle_breakdown_are_blocked(world, free_bin):
    request = _raise(world)
    vehicle = world['trip1'].vehicle
    type(vehicle).objects.filter(pk=vehicle.pk).update(operational_status='BREAKDOWN')
    with pytest.raises(service.ExtraCollectionUnavailable, match='breakdown'):
        assign(world, request, ['bin:'+free_bin.unique_id])
    DailyTripAssignment.objects.filter(pk=world['trip1'].pk).update(status=DailyTripAssignment.STATUS_COMPLETED)
    with pytest.raises(service.ExtraCollectionUnavailable, match='running'):
        assign(world, request, ['bin:'+free_bin.unique_id])


def test_foreign_project_bin_and_duplicate_selection_are_rejected(world, free_bin):
    request = _raise(world)
    Bins.objects.filter(pk=free_bin.pk).update(project_id='OTHER-PROJECT')
    with pytest.raises(service.ExtraCollectionError, match='project'):
        assign(world, request, ['bin:'+free_bin.unique_id])
    with pytest.raises(service.ExtraCollectionError, match='twice'):
        assign(world, request, ['bin:'+world['near'].bin_id, world['near'].unique_id])

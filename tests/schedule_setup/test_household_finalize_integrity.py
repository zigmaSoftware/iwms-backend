from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory
from django.core.files.uploadedfile import SimpleUploadedFile

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_household_collection import DailyTripHouseholdCollection
from app.models.core_modules.daily_operations.daily_trip_log import DailyTripLog
from app.models.waste_collection_bluetooth.waste_collection_bluetooth import WasteCollectionMain, WasteCollectionSub
from app.viewsets.waste_collection_bluetooth import waste_bluetooth_viewset as module


@pytest.mark.django_db
def test_finalize_commits_trip_and_retry_returns_same_receipt(
    company, project, staff_template, vehicle, household_customer, waste_type_obj, driver, supervisor, monkeypatch,
):
    assignment = DailyTripAssignment.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        staff_template_id=staff_template.unique_id, vehicle_id=vehicle.unique_id,
        trip_date=timezone.localdate(), scheduled_time='07:00',
        status=DailyTripAssignment.STATUS_IN_PROGRESS, actual_start_at=timezone.now(),
    )
    DailyTripHouseholdCollection.objects.create(
        trip_assignment_id=assignment.unique_id,
        customer_id=household_customer.unique_id,
        collection_type=DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD,
        sequence=1,
    )
    WasteCollectionSub.objects.create(
        screen_unique_id='visit-one', customer_id=household_customer.unique_id,
        waste_type_id=waste_type_obj.unique_id, weight=12.5,
    )
    from app.viewsets.operator_mobile import helpers
    monkeypatch.setattr(helpers, 'resolve_operator_staff', lambda user: driver)
    payload = {
        'screen_unique_id': 'visit-one', 'customer_id': household_customer.unique_id,
        'assignment_id': assignment.unique_id, 'entry_type': 'app',
    }
    view = module.WasteCollectionBluetoothViewSet.as_view({'post': 'finalize_waste_collection'}, permission_classes=[])
    first = view(APIRequestFactory().post('/waste/finalize-waste/', payload))
    assert first.status_code == 200, first.data
    assert first.data['household_sync'] == 'synced'
    stop = DailyTripHouseholdCollection.objects.get(trip_assignment_id=assignment.unique_id)
    assert stop.is_collected and stop.collected_weight_kg == Decimal('12.5')
    assert DailyTripLog.objects.get(trip_assignment_id=assignment.unique_id).household_collected_weight_kg == Decimal('12.5')
    second = view(APIRequestFactory().post('/waste/finalize-waste/', payload))
    assert second.status_code == 200, second.data
    assert second.data['already_saved'] is True
    assert second.data['main_unique_id'] == first.data['main_unique_id']
    assert WasteCollectionMain.objects.filter(screen_unique_id='visit-one').count() == 1
    monkeypatch.setattr(helpers, 'resolve_operator_staff', lambda user: supervisor)
    forbidden = view(APIRequestFactory().post('/waste/finalize-waste/', payload))
    assert forbidden.status_code == 403


@pytest.mark.django_db
def test_finalize_rolls_back_legacy_receipt_when_trip_sync_fails(
    company, project, staff_template, vehicle, household_customer, waste_type_obj, driver, monkeypatch,
):
    assignment = DailyTripAssignment.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        staff_template_id=staff_template.unique_id, vehicle_id=vehicle.unique_id,
        trip_date=timezone.localdate(), scheduled_time='07:00',
        status=DailyTripAssignment.STATUS_IN_PROGRESS, actual_start_at=timezone.now(),
    )
    DailyTripHouseholdCollection.objects.create(
        trip_assignment_id=assignment.unique_id,
        customer_id=household_customer.unique_id,
        collection_type=DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD,
        sequence=1,
    )
    WasteCollectionSub.objects.create(
        screen_unique_id='visit-fails', customer_id=household_customer.unique_id,
        waste_type_id=waste_type_obj.unique_id, weight=5,
    )
    from app.viewsets.operator_mobile import helpers
    monkeypatch.setattr(helpers, 'resolve_operator_staff', lambda user: driver)
    def fail(*args, **kwargs):
        raise RuntimeError('trip sync failed')
    monkeypatch.setattr(module.WasteCollectionBluetoothViewSet, '_sync_to_household_collection', fail)
    response = module.WasteCollectionBluetoothViewSet.as_view(
        {'post': 'finalize_waste_collection'}, permission_classes=[],
    )(APIRequestFactory().post('/waste/finalize-waste/', {
        'screen_unique_id': 'visit-fails', 'customer_id': household_customer.unique_id,
        'assignment_id': assignment.unique_id,
    }))
    assert response.status_code == 503, response.data
    assert not WasteCollectionMain.objects.filter(screen_unique_id='visit-fails').exists()
    assert WasteCollectionSub.objects.get(screen_unique_id='visit-fails').form_unique_id is None


@pytest.mark.django_db
def test_replayed_household_photo_upload_keeps_one_weight(
    company, project, staff_template, vehicle, household_customer, waste_type_obj, driver,
    monkeypatch, settings, tmp_path,
):
    settings.MEDIA_ROOT = str(tmp_path)
    assignment = DailyTripAssignment.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        staff_template_id=staff_template.unique_id, vehicle_id=vehicle.unique_id,
        trip_date=timezone.localdate(), scheduled_time='07:00',
        status=DailyTripAssignment.STATUS_IN_PROGRESS, actual_start_at=timezone.now(),
    )
    DailyTripHouseholdCollection.objects.create(
        trip_assignment_id=assignment.unique_id, customer_id=household_customer.unique_id,
        collection_type=DailyTripHouseholdCollection.COLLECTION_TYPE_HOUSEHOLD, sequence=1,
    )
    from app.viewsets.operator_mobile import helpers
    monkeypatch.setattr(helpers, 'resolve_operator_staff', lambda user: driver)
    view = module.WasteCollectionBluetoothViewSet.as_view({'post': 'insert_waste_sub'}, permission_classes=[])
    def request(weight='7.5'):
        return APIRequestFactory().post('/waste/insert-waste-sub/', {
            'screen_unique_id': 'visit-photo', 'customer_id': household_customer.unique_id,
            'assignment_id': assignment.unique_id, 'waste_type': waste_type_obj.unique_id,
            'weight': weight,
            'image': SimpleUploadedFile('proof.jpg', b'photo', content_type='image/jpeg'),
        }, format='multipart')
    first = view(request())
    second = view(request())
    assert first.status_code == 200, first.data
    assert second.status_code == 200, second.data
    assert first.data['unique_id'] == second.data['unique_id']
    assert WasteCollectionSub.objects.filter(screen_unique_id='visit-photo').count() == 1
    conflict = view(request('8.0'))
    assert conflict.status_code == 409

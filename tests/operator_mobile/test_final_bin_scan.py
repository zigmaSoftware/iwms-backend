import io
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIRequestFactory

from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.daily_trip_log import DailyTripLog
from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.viewsets.operator_mobile import scan_bin_viewset as module
from app.serializers.operator_mobile.scan_serializers import ScanBinRequestSerializer


def photo(name):
    buf = io.BytesIO()
    Image.new('RGB', (20, 20), 'green').save(buf, format='JPEG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


def test_new_bin_proof_contract_rejects_missing_photos_and_location():
    serializer = ScanBinRequestSerializer(data={
        'bin_qr': 'BIN-TEST', 'action': 'collect', 'proof_version': '2',
    })
    assert not serializer.is_valid()
    assert {'evidence_image', 'after_image', 'location'} <= set(serializer.errors)


@pytest.mark.django_db
@pytest.mark.parametrize('weight', ['12.50', None])
def test_final_bin_saves_photos_and_unverified_log(company, project, settings, tmp_path, monkeypatch, weight):
    settings.MEDIA_ROOT = str(tmp_path)
    assignment = DailyTripAssignment.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        trip_date=timezone.localdate(), scheduled_time='07:00',
        status=DailyTripAssignment.STATUS_IN_PROGRESS,
        actual_start_at=timezone.now(),
    )
    stop = DailyTripCollectionPoint.objects.create(
        trip_assignment_id=assignment.unique_id, collection_point_id='CP-TEST', bin_id='BIN-TEST', sequence=1,
    )
    operator = SimpleNamespace(staff_unique_id='ST-TEST')
    ctx = SimpleNamespace(assignment=assignment, trip_cp=stop,
                          bin=SimpleNamespace(unique_id='BIN-TEST', collection_point_id='CP-TEST', wastetype_id=None))
    monkeypatch.setattr(module, 'resolve_operator_staff', lambda user: operator)
    monkeypatch.setattr(module, 'build_scan_context', lambda qr, staff: ctx)
    for name in ('serialize_bin_brief', 'serialize_cp_brief', 'serialize_trip_cp_brief', 'serialize_assignment_brief'):
        monkeypatch.setattr(module, name, lambda *args, **kwargs: {})
    data = {'bin_qr': 'BIN-TEST', 'action': 'collect',
            'client_submission_id': 'scan-test-final-bin',
            'evidence_image': photo('before.jpg'), 'after_image': photo('after.jpg')}
    if weight is not None:
        data['weight_kg'] = weight
    request = APIRequestFactory().post('/api/v1/operator-mobile/scan-bin/', data, format='multipart')
    response = module.ScanBinViewSet.as_view({'post': 'create'}, permission_classes=[])(request)
    assert response.status_code == 201, response.data
    assert response.data['trip_progress']['completed'] is True
    stop.refresh_from_db()
    assert stop.is_collected is True
    event = BinCollectionEvent.objects.get(trip_assignment_id=assignment.unique_id)
    assert event.status_evidence_image and event.after_image
    assert event.status_evidence_image.storage.exists(event.status_evidence_image.name)
    assert event.after_image.storage.exists(event.after_image.name)
    log = DailyTripLog.objects.get(trip_assignment_id=assignment.unique_id)
    assert log.log_status == DailyTripLog.LOG_STATUS_UNVERIFIED
    assert log.collected_weight_kg == Decimal(weight or '0')
    assignment.refresh_from_db()
    assert assignment.status == DailyTripAssignment.STATUS_IN_PROGRESS
    monkeypatch.setattr(module, '_staff_owns_assignment', lambda assignment, staff: True)
    monkeypatch.setattr(module, 'resolve_bin_from_qr', lambda qr: ctx.bin)
    retry = APIRequestFactory().post('/api/v1/operator-mobile/scan-bin/', {
        'bin_qr': 'BIN-TEST', 'client_submission_id': 'scan-test-final-bin',
    }, format='multipart')
    repeated = module.ScanBinViewSet.as_view({'post': 'create'}, permission_classes=[])(retry)
    assert repeated.status_code == 200, repeated.data
    assert repeated.data['already_saved'] is True
    assert repeated.data['event']['unique_id'] == event.unique_id
    assert BinCollectionEvent.objects.filter(trip_assignment_id=assignment.unique_id).count() == 1

from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory, force_authenticate

from app.models.core_modules.attendance.attendance import Employee
from app.models.superadmin.staff_management.staffcreation import Staffcreation
from app.serializers.employee import StaffOfficeSerializer
from app.services import face_recognition
from app.viewsets.core_modules.attendance.register import RegisterViewSet


@pytest.fixture
def employee(db, company):
    return Staffcreation.objects.create(employee_name='Supervisor', company_id=company.unique_id)


@pytest.fixture
def enroll(settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT = str(tmp_path)
    provider = SimpleNamespace(name='test', validate_reference=lambda raw: SimpleNamespace(embedding=[1, 2, 3]))
    monkeypatch.setattr(face_recognition, 'get_provider', lambda: provider)
    monkeypatch.setattr('app.viewsets.core_modules.attendance.register.generate_qr', lambda *args: 'qr.png')

    def call(staff, actor=None, replace=False):
        req = APIRequestFactory().post('/api/v1/attendance/register/', {
            'emp_id': staff.staff_unique_id,
            'source_image': SimpleUploadedFile('face.jpg', b'validated-photo', content_type='image/jpeg'),
            'replace': str(replace).lower(),
        }, format='multipart')
        force_authenticate(req, user=actor or staff)
        return RegisterViewSet.as_view({'post': 'create'})(req)
    return call, provider


def test_registration_profile_and_explicit_replacement(employee, enroll):
    call, provider = enroll
    assert StaffOfficeSerializer(employee).data['has_registered_face'] is False
    first = call(employee)
    assert first.status_code == 200
    row = Employee.objects.get(staff_id=employee.staff_unique_id)
    old_pk, old_photo = row.pk, row.image_path
    data = StaffOfficeSerializer(employee).data
    assert data['has_registered_face'] is True
    assert data['photo'] == data['attendance_reg_image'] == old_photo
    assert call(employee).data['updated'] is False
    provider.validate_reference = lambda raw: SimpleNamespace(embedding=[4, 5, 6])
    result = call(employee, replace=True)
    assert result.status_code == 200
    assert result.data['updated'] is True
    row.refresh_from_db()
    assert row.pk == old_pk
    assert row.image_path != old_photo
    assert row.face_embedding == [4, 5, 6]
    assert Employee.objects.filter(staff_id=employee.staff_unique_id).count() == 1
    assert StaffOfficeSerializer(employee).data['photo'] == row.image_path


def test_invalid_replacement_preserves_reference(employee, enroll):
    call, provider = enroll
    call(employee)
    before = Employee.objects.get(staff_id=employee.staff_unique_id)
    def reject(raw):
        raise face_recognition.FaceError('Use a photo with one clear face.')
    provider.validate_reference = reject
    assert call(employee, replace=True).status_code == 400
    after = Employee.objects.get(pk=before.pk)
    assert (after.image_path, after.face_embedding) == (before.image_path, before.face_embedding)


def test_cannot_replace_another_staff_face(employee, enroll):
    call, _ = enroll
    call(employee)
    other = Staffcreation.objects.create(employee_name='Other')
    assert call(employee, actor=other, replace=True).status_code == 403

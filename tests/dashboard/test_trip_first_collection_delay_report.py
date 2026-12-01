"""API tests for the trip first-collection delay report."""
from datetime import datetime, time, timedelta

import pytest
from django.utils import timezone

from app.models.core_modules.attendance.attendance import Recognized
from app.models.core_modules.attendance.attendance_new import AttendanceNew
from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import (
    DailyTripCollectionPoint,
)
from app.models.core_modules.schedule_setup.staff_template import StaffTemplate

BASE = "/api/v1/reports/trip-first-collection-delay/"
DAY = timezone.localdate() - timedelta(days=1)


def at(hh, mm):
    return timezone.make_aware(datetime.combine(DAY, time(hh, mm)))


def _trip(company, project, template, start=None, scheduled=time(6, 0)):
    return DailyTripAssignment.objects.create(
        company_id=company.unique_id,
        project_id=project.unique_id,
        staff_template_id=template.unique_id,
        trip_date=DAY,
        scheduled_time=scheduled,
        actual_start_at=start,
        status=DailyTripAssignment.STATUS_COMPLETED if start else DailyTripAssignment.STATUS_SCHEDULED,
    )


def _collected(trip, when):
    DailyTripCollectionPoint.objects.create(
        company_id=trip.company_id,
        project_id=trip.project_id,
        trip_assignment_id=trip.unique_id,
        status=DailyTripCollectionPoint.STATUS_COLLECTED,
        is_collected=True,
        collected_at=when,
    )


def _punch(staff_id, when):
    Recognized.objects.create(
        staff_id=staff_id,
        emp_id="E1",
        name=staff_id,
        records=when,
        captured_image_path="x.jpg",
        similarity_score=0.9,
        latitude="0",
        longitude="0",
        recognition_date=when.date(),
        recognition_time=timezone.localtime(when).time(),
        punch_type="IN",
    )


@pytest.fixture
def template(db, company, project):
    return StaffTemplate.objects.create(
        driver_id="STF-DRV",
        operator_id="STF-OPR",
        company_id=company.unique_id,
        project_id=project.unique_id,
    )


def _get(client, **params):
    resp = client.get(BASE, {"from_date": DAY.isoformat(), "to_date": DAY.isoformat(), **params})
    assert resp.status_code == 200, resp.content
    return resp.json()


def _row(data, trip):
    return next(r for r in data["results"] if r["trip_id"] == trip.unique_id)


@pytest.mark.django_db
class TestTripFirstCollectionDelayReport:
    def test_unauthenticated_is_refused(self, api_client):
        assert api_client.get(BASE).status_code in (401, 403)

    def test_first_trip_is_measured_from_the_earliest_crew_punch(self, auth_client, company, project, template):
        trip = _trip(company, project, template, start=at(6, 30))
        _punch("STF-OPR", at(6, 5))
        _punch("STF-DRV", at(6, 10))
        _collected(trip, at(7, 50))

        row = _row(_get(auth_client), trip)
        assert row["delay_measured_from"] == "punch"
        assert row["punch_to_start_minutes"] == 25
        assert row["start_to_first_collection_minutes"] == 80
        assert row["punch_to_first_collection_minutes"] == 105
        assert row["delay_minutes"] == 105
        assert row["status"] == "delayed"
        assert row["is_first_trip_of_day"] is True
        assert row["punch_missing"] is False

    def test_threshold_decides_delayed_or_on_time(self, auth_client, company, project, template):
        trip = _trip(company, project, template, start=at(6, 10))
        _punch("STF-DRV", at(6, 0))
        _collected(trip, at(6, 45))

        assert _row(_get(auth_client, threshold_minutes=60), trip)["status"] == "on_time"
        assert _row(_get(auth_client, threshold_minutes=30), trip)["status"] == "delayed"

    def test_second_trip_is_measured_from_its_own_start(self, auth_client, company, project, template):
        first = _trip(company, project, template, start=at(6, 0))
        second = _trip(company, project, template, start=at(11, 0), scheduled=time(11, 0))
        _punch("STF-DRV", at(5, 50))
        _collected(first, at(6, 20))
        _collected(second, at(11, 15))

        data = _get(auth_client)
        row = _row(data, second)
        assert row["is_first_trip_of_day"] is False
        assert row["punch_at"] is None
        assert row["delay_measured_from"] == "trip_start"
        assert row["delay_minutes"] == 15
        assert _row(data, first)["delay_minutes"] == 30

    def test_earliest_collection_across_sources_wins(self, auth_client, company, project, template):
        trip = _trip(company, project, template, start=at(6, 0))
        AttendanceNew.objects.create(staff_id="STF-DRV", punch_at=at(5, 45))
        _collected(trip, at(7, 0))
        BinCollectionEvent.objects.create(
            company_id=company.unique_id,
            project_id=project.unique_id,
            trip_assignment_id=trip.unique_id,
            status=BinCollectionEvent.STATUS_COLLECTED,
            collection_date=DAY,
            collection_time=time(6, 30),
        )

        row = _row(_get(auth_client), trip)
        assert row["delay_minutes"] == 45  # 05:45 punch -> 06:30 scan

    def test_punched_but_never_collected_and_untouched_trips(self, auth_client, company, project, template):
        punched = _trip(company, project, template)
        _punch("STF-DRV", at(6, 0))
        other_template = StaffTemplate.objects.create(
            driver_id="STF-IDLE", company_id=company.unique_id, project_id=project.unique_id,
        )
        idle = _trip(company, project, other_template)

        data = _get(auth_client)
        assert _row(data, punched)["status"] == "no_collection"
        assert all(r["trip_id"] != idle.unique_id for r in data["results"])
        assert data["status_counts"]["no_collection"] == 1

    def test_missing_punch_falls_back_to_trip_start(self, auth_client, company, project, template):
        trip = _trip(company, project, template, start=at(6, 0))
        _collected(trip, at(6, 20))

        row = _row(_get(auth_client), trip)
        assert row["punch_missing"] is True
        assert row["delay_measured_from"] == "trip_start"
        assert row["delay_minutes"] == 20

    def test_staff_breakdown_counts_each_crew_member(self, auth_client, company, project, template):
        trip = _trip(company, project, template, start=at(6, 0))
        _punch("STF-DRV", at(5, 0))
        _collected(trip, at(7, 0))

        data = _get(auth_client)
        by_staff = {s["staff_id"]: s for s in data["staff_breakdown"]}
        assert by_staff["STF-DRV"]["roles"] == ["Driver"]
        assert by_staff["STF-DRV"]["delayed"] == 1
        assert by_staff["STF-DRV"]["max_delay_minutes"] == 120
        assert by_staff["STF-OPR"]["trips"] == 1
        assert data["kpis"]["max_delay_trip_id"] == trip.unique_id

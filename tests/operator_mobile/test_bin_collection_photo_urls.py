from types import SimpleNamespace

import pytest
from django.test import RequestFactory

from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.serializers.operator_mobile.trip_today_serializer import (
    TripCollectionPointSerializer, bin_collection_photo_map,
)


@pytest.mark.django_db
def test_collected_stop_returns_both_photos_from_its_latest_event():
    event = BinCollectionEvent.objects.create(
        trip_assignment_id='TRIP-1', trip_collection_point_id='POINT-1',
        status=BinCollectionEvent.STATUS_COLLECTED,
        status_evidence_image='bin_status_evidence/before.jpg',
        after_image='bin_collection_after/after.jpg',
    )
    point = SimpleNamespace(unique_id='POINT-1', is_collected=True)
    photos = bin_collection_photo_map([point], 'TRIP-1')
    assert photos['POINT-1'].pk == event.pk
    serializer = TripCollectionPointSerializer(context={
        'bin_photos': photos, 'request': RequestFactory().get('/api/v1/operator-mobile/trip-stops/'),
    })
    assert serializer.get_before_image_url(point).endswith('/media/bin_status_evidence/before.jpg')
    assert serializer.get_after_image_url(point).endswith('/media/bin_collection_after/after.jpg')
    assert bin_collection_photo_map([point], 'OTHER-TRIP') == {}

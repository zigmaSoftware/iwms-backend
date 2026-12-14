"""Manual bin selection. Search and assignment use the same eligibility rules."""
from django.db.models import Q
from app.models.core_modules.schedule_setup.collection_point import Collection_point
from app.models.masters.waste_masters.bins import Bins
from app.models.core_modules.daily_operations.daily_trip_assignment import DailyTripAssignment
from app.models.core_modules.daily_operations.daily_trip_collection_point import DailyTripCollectionPoint
from app.models.core_modules.daily_operations.bin_collection_event import BinCollectionEvent
from app.models.core_modules.daily_operations.trip_weighment import TripWeighment
from app.models.superadmin.staff_management.staff_access_configuration import StaffAccessConfiguration


def allowed_points(target, reviewer=None):
    qs = Collection_point.objects.filter(company_id=target.company_id, project_id=target.project_id)
    config = StaffAccessConfiguration.objects.filter(staff_id=getattr(reviewer, 'staff_unique_id', None), is_active=True, is_deleted=False).first() if reviewer else None
    if config:
        for field, getter in [('state_id','get_state_ids'), ('district_id','get_district_ids'), ('city_id','get_city_ids'), ('zone_id','get_zone_ids'), ('panchayat_id','get_panchayat_ids')]:
            ids = getattr(config, getter)()
            if ids:
                qs = qs.filter(**{field+'__in': ids})
        wards = config.get_ward_ids()
        if wards:
            condition = Q(pk__in=[])
            for ward in wards:
                condition |= Q(ward_ids=ward) | Q(ward_ids__startswith=ward+',') | Q(ward_ids__endswith=','+ward) | Q(ward_ids__contains=','+ward+',')
            qs = qs.filter(condition)
    return qs


def target_reason(target):
    if target.status != DailyTripAssignment.STATUS_IN_PROGRESS:
        return 'The receiving trip is no longer running.'
    if target.blocked_by_vehicle_breakdown():
        return 'The receiving vehicle is under breakdown.'
    # In-progress trips can also have a live breakdown; blocked_by_vehicle_breakdown
    # deliberately only gates scheduled trips, so inspect the vehicle state too.
    if str(getattr(target.vehicle, 'operational_status', '')).upper() == 'BREAKDOWN':
        return 'The receiving vehicle is under breakdown.'
    if TripWeighment.objects.filter(trip_assignment_id=target.unique_id, weighment_type=TripWeighment.TYPE_PLANT, is_deleted=False).exists():
        return 'This trip has already completed plant weighment.'
    return None


def bin_state(bin_obj, cp, target, trips, stops, events, reviewer=None, allow_other_supervisors=False, permitted_cp_ids=None):
    """Return (reason, current stop); no mutation, including on unavailable bins."""
    if not bin_obj.is_active or bin_obj.is_deleted or not cp.is_active or cp.is_deleted:
        return 'Collection point or bin is inactive.', None
    permitted = cp.unique_id in permitted_cp_ids if permitted_cp_ids is not None else allowed_points(target, reviewer).filter(pk=cp.pk).exists()
    if not permitted:
        return 'Outside your permitted area.', None
    waste = set(target.get_waste_type_ids() or target.waste_type_ids or [])
    if bin_obj.wastetype_id and waste and bin_obj.wastetype_id not in waste:
        return 'Waste type is incompatible with the receiving trip.', None
    rows = [s for s in stops if s.bin_id == bin_obj.unique_id and not s.is_deleted and not s.carried_to_assignment]
    if any(s.trip_assignment_id == target.unique_id for s in stops if s.bin_id == bin_obj.unique_id):
        return 'Already on or previously recorded on the receiving trip.', None
    if any(s.is_collected or s.status == DailyTripCollectionPoint.STATUS_COLLECTED for s in rows) or bin_obj.unique_id in events:
        return 'Already collected for this date. A repeat visit requires a separate collection task.', None
    if len(rows) > 1:
        return 'Multiple active assignments. Resolve the duplicate before assigning.', None
    current = rows[0] if rows else None
    if current:
        source = trips.get(current.trip_assignment_id)
        if current.status == DailyTripCollectionPoint.STATUS_IN_PROGRESS:
            return 'Collection is in progress with the original crew.', current
        if current.status == DailyTripCollectionPoint.STATUS_MISSED:
            return 'Not available: '+(current.status_reason or 'A deliberate retry is required.'), current
        if not source or source.status not in (DailyTripAssignment.STATUS_SCHEDULED, DailyTripAssignment.STATUS_IN_PROGRESS):
            return 'The source trip is closed.', current
        supervisor = getattr(source.trip_plan, 'supervisor_id', None)
        if supervisor and str(supervisor) != str(getattr(reviewer, 'staff_unique_id', None)) and not allow_other_supervisors:
            return 'Another supervisor owns this work. Additional review permission is required.', current
    return None, current


def state_context(target):
    trips = {t.unique_id: t for t in DailyTripAssignment.objects.filter(company_id=target.company_id, project_id=target.project_id, trip_date=target.trip_date, is_deleted=False)}
    stops = list(DailyTripCollectionPoint.objects.filter(trip_assignment_id__in=trips))
    events = set(BinCollectionEvent.objects.filter(company_id=target.company_id, project_id=target.project_id, collection_date=target.trip_date, status=BinCollectionEvent.STATUS_COLLECTED, is_deleted=False).values_list('bin_id', flat=True))
    return trips, stops, events


def candidates(request, *, reviewer=None, allow_other_supervisors=False, area='', ward='', query='', page=1, show_unavailable=False):
    from django.utils import timezone
    from app.services.extra_collection_service import deadline_for
    from app.models.masters.panchayat import Panchayat
    from app.models.masters.zone import Zone
    from app.models.masters.ward import Ward
    target = request.assignment
    points = allowed_points(target, reviewer)
    if not area:
        default = ('plb:'+target.panchayat_id) if target.panchayat_id else ('zone:'+target.zone_id if getattr(target, 'zone_id', None) else '')
        if default and (points.filter(panchayat_id=target.panchayat_id).exists() if default.startswith('plb:') else points.filter(zone_id=target.zone_id).exists()):
            area = default
    if area == 'all':
        area = ''
    pids = set(points.exclude(panchayat_id__isnull=True).values_list('panchayat_id', flat=True))
    zids = set(points.exclude(zone_id__isnull=True).values_list('zone_id', flat=True))
    areas = [{'id': 'plb:'+p.unique_id, 'name': p.panchayat_name, 'kind': 'PLB'} for p in Panchayat.objects.filter(unique_id__in=pids, is_deleted=False)]
    areas += [{'id': 'zone:'+z.unique_id, 'name': z.zone_name, 'kind': 'Zone'} for z in Zone.objects.filter(unique_id__in=zids, is_deleted=False)]
    default_area = ('plb:'+target.panchayat_id) if target.panchayat_id else ('zone:'+target.zone_id if getattr(target, 'zone_id', None) else '')
    if area.startswith('plb:'):
        points = points.filter(panchayat_id=area[4:])
    elif area.startswith('zone:'):
        points = points.filter(zone_id=area[5:])
    ward_ids = {w for csv in points.values_list('ward_ids', flat=True) for w in csv.split(',') if w}
    wards = [{'id': w.unique_id, 'name': w.ward_name} for w in Ward.objects.filter(unique_id__in=ward_ids, is_deleted=False)]
    if ward:
        points = points.filter(Q(ward_ids=ward) | Q(ward_ids__startswith=ward+',') | Q(ward_ids__endswith=','+ward) | Q(ward_ids__contains=','+ward+','))
    cp_map = {cp.unique_id: cp for cp in points}
    bins = Bins.objects.filter(company_id=target.company_id, project_id=target.project_id, collection_point_id__in=cp_map).order_by('collection_point_id', 'bin_name', 'unique_id')
    if query:
        matching = [cp.unique_id for cp in cp_map.values() if query.casefold() in cp.cp_name.casefold()]
        bins = bins.filter(Q(bin_name__icontains=query) | Q(collection_point_id__in=matching))
    trips, stops, events = state_context(target)
    rows = []
    why_target = target_reason(target)
    if request.status != request.STATUS_PENDING:
        why_target = 'This request has already been decided.'
    elif timezone.now() >= deadline_for(request):
        why_target = 'This request has expired. Refresh the request list.'
    from app.services.extra_collection_service import _crew_of
    permitted_cp_ids = set(cp_map)
    seen_cps = set()
    for bin_obj in bins:
        seen_cps.add(bin_obj.collection_point_id)
        cp = cp_map[bin_obj.collection_point_id]
        reason, current = bin_state(bin_obj, cp, target, trips, stops, events, reviewer, allow_other_supervisors, permitted_cp_ids)
        reason = why_target or reason
        if reason and not show_unavailable:
            continue
        source = trips.get(current.trip_assignment_id) if current else None
        rows.append(dict(stop_id='bin:'+bin_obj.unique_id, stop_type='bin', bin_id=bin_obj.unique_id,
                         collection_point_id=cp.unique_id, collection_point_name=cp.cp_name,
                         name=bin_obj.bin_name, status=current.status if current else 'Unassigned',
                         eligible=reason is None, unavailable_reason=reason, assignment_id=source.unique_id if source else '',
                         vehicle_no=getattr(source.vehicle, 'vehicle_no', '') if source else '',
                         assignment_status=source.status if source else '',
                         crew=', '.join(s.employee_name for s in _crew_of(source)) if source else '',
                         waste_type_match=True, weight_unknown=True))
    if show_unavailable:
        for cp in cp_map.values():
            if cp.unique_id not in seen_cps and (not query or query.casefold() in cp.cp_name.casefold()):
                rows.append(dict(stop_id='cp:'+cp.unique_id, stop_type='bin', name='No matching bins',
                                 collection_point_id=cp.unique_id, collection_point_name=cp.cp_name,
                                 eligible=False, unavailable_reason='No eligible master bins at this collection point.',
                                 status='Unavailable', assignment_id=''))
    start = (max(page,1)-1)*40
    return dict(stops=rows[start:start+40], count=len(rows), page=max(page,1), has_next=start+40<len(rows),
                areas=areas, wards=wards, default_area=default_area, selected_area=area or 'all', target_error=why_target)

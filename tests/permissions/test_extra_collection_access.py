import pytest

from app.models.superadmin.screen_management.app_module import AppModule
from app.models.superadmin.screen_management.mainscreen import MainScreen
from app.models.superadmin.screen_management.userscreen import UserScreen
from app.models.superadmin.screen_management.userscreenaction import UserScreenAction
from app.models.superadmin.screen_management.companyuserscreenpermission import CompanyUserScreenPermission
from app.models.superadmin.staff_management.staff_access_configuration import StaffAccessConfiguration, StaffAccessConfigurationPermission
from app.services.extra_collection_access import ensure_extra_collection_access


@pytest.mark.django_db
def test_extra_stop_repair_grants_role_actions_and_preserves_revocations():
    main = MainScreen.objects.create(mainscreen_name='schedule-operations', icon_name='ops', order_no=1)
    source = UserScreen.objects.create(userscreen_name='retrip-requests', folder_name='retrips', icon_name='retrip', mainscreen_id=main.unique_id, order_no=1)
    actions = {}
    for name in ('view', 'add', 'edit'):
        actions[name] = UserScreenAction.objects.create(action_name=name.title(), variable_name=name)
        CompanyUserScreenPermission.objects.create(company_id='COMP-1', project_id='PROJ-1', mainscreen_id=main.unique_id, userscreen_id=source.unique_id, userscreenaction_id=actions[name].unique_id, order_no=1)
    configs = {}
    for role in ('driver', 'supervisor'):
        module = AppModule.objects.create(module_key=role, surface_key=role, label=role, route='/'+role)
        configs[role] = StaffAccessConfiguration.objects.create(staff_id='ST-'+role, company_id='COMP-1', project_ids='PROJ-1', app_module_id=module.unique_id)
    other = StaffAccessConfiguration.objects.create(staff_id='ST-other', company_id='OTHER', project_ids='OTHER', app_module_id=module.unique_id)
    assert ensure_extra_collection_access() == 5
    screen = UserScreen.objects.get(userscreen_name='extra-collection-requests')
    for role, names in [('driver', ('view', 'add')), ('supervisor', ('view', 'add', 'edit'))]:
        assert set(StaffAccessConfigurationPermission.objects.filter(staff_access_configuration_id=configs[role].unique_id).values_list('userscreenaction_id', flat=True)) == {actions[n].unique_id for n in names}
    assert not StaffAccessConfigurationPermission.objects.filter(staff_access_configuration_id=other.unique_id).exists()
    grant = StaffAccessConfigurationPermission.objects.get(staff_access_configuration_id=configs['supervisor'].unique_id, userscreenaction_id=actions['edit'].unique_id)
    grant.is_active = False
    grant.save(update_fields=['is_active'])
    assert ensure_extra_collection_access() == 0
    grant.refresh_from_db()
    assert grant.is_active is False
    assert CompanyUserScreenPermission.objects.filter(userscreen_id=screen.unique_id, company_id='COMP-1', project_id='PROJ-1').count() == 3

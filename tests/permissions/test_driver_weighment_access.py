import pytest
from app.models.superadmin.screen_management.app_module import AppModule
from app.models.superadmin.screen_management.userscreen import UserScreen
from app.models.superadmin.screen_management.userscreenaction import UserScreenAction
from app.models.superadmin.staff_management.staff_access_configuration import (
    StaffAccessConfiguration, StaffAccessConfigurationPermission,
)


@pytest.mark.django_db
def test_migration_grants_only_driver_weighment_actions():
    driver = AppModule.objects.create(module_key='driver', surface_key='driver', label='Driver', route='/driver')
    supervisor = AppModule.objects.create(module_key='supervisor', surface_key='supervisor', label='Supervisor', route='/supervisor')
    screen = UserScreen.objects.create(userscreen_name='trip-weighments', folder_name='weighments', icon_name='scale', order_no=1)
    actions = [UserScreenAction.objects.create(action_name=n.title(), variable_name=n) for n in ('view', 'add')]
    configs = [StaffAccessConfiguration.objects.create(staff_id=f'ST-{i}', app_module_id=module.unique_id)
               for i, module in enumerate((driver, supervisor))]
    from app.services.driver_weighment_access import ensure_driver_weighment_access
    assert ensure_driver_weighment_access() == 2
    assert ensure_driver_weighment_access() == 0
    assert set(StaffAccessConfigurationPermission.objects.filter(
        staff_access_configuration_id=configs[0].unique_id, userscreen_id=screen.unique_id,
        is_deleted=False, is_active=True).values_list('userscreenaction_id', flat=True)) == {a.unique_id for a in actions}
    assert not StaffAccessConfigurationPermission.objects.filter(
        staff_access_configuration_id=configs[1].unique_id, userscreen_id=screen.unique_id).exists()


@pytest.mark.django_db
def test_repair_seeds_missing_screen_and_project_catalog():
    from app.models.superadmin.screen_management.mainscreen import MainScreen
    from app.models.superadmin.screen_management.companyuserscreenpermission import CompanyUserScreenPermission
    from app.services.driver_weighment_access import ensure_driver_weighment_access
    main = MainScreen.objects.create(mainscreen_name='schedule-operations', icon_name='ops', order_no=1)
    bins = UserScreen.objects.create(userscreen_name='bin-collection-events', folder_name='bins', icon_name='bin', mainscreen_id=main.unique_id, order_no=1)
    driver = AppModule.objects.create(module_key='driver', surface_key='driver', label='Driver', route='/driver')
    config = StaffAccessConfiguration.objects.create(staff_id='ST-1', app_module_id=driver.unique_id, company_id='COMP-1', project_ids='PROJ-1')
    for n in ('view', 'add'):
        action = UserScreenAction.objects.create(action_name=n.title(), variable_name=n)
        CompanyUserScreenPermission.objects.create(company_id='COMP-1', project_id='PROJ-1', mainscreen_id=main.unique_id, userscreen_id=bins.unique_id, userscreenaction_id=action.unique_id, order_no=1)
    assert ensure_driver_weighment_access() == 2
    screen = UserScreen.objects.get(userscreen_name='trip-weighments')
    assert CompanyUserScreenPermission.objects.filter(userscreen_id=screen.unique_id, company_id='COMP-1', project_id='PROJ-1', is_active=True).count() == 2
    assert StaffAccessConfigurationPermission.objects.filter(userscreen_id=screen.unique_id, staff_access_configuration_id=config.unique_id).count() == 2
    assert ensure_driver_weighment_access() == 0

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

"""Fill the weighbridge grant missing from older driver configurations.

The driver app has always offered Weigh, and its current role template includes
this screen, but template changes do not update existing configurations.
Keep this repair narrow: only active Driver app configurations, and only the
view/add actions needed by the mobile entry flow. It is safe to run again.
"""
from app.models.superadmin.screen_management.app_module import AppModule
from app.models.superadmin.screen_management.userscreen import UserScreen
from app.models.superadmin.screen_management.userscreenaction import UserScreenAction
from app.models.superadmin.staff_management.staff_access_configuration import (
    StaffAccessConfiguration, StaffAccessConfigurationPermission,
)


def ensure_driver_weighment_access():
    driver = AppModule.objects.filter(surface_key='driver', is_deleted=False, is_active=True).first()
    screen = UserScreen.objects.filter(userscreen_name='trip-weighments', is_deleted=False, is_active=True).first()
    if driver is None or screen is None:
        return 0
    actions = {a.variable_name.lower(): a for a in UserScreenAction.objects.filter(
        variable_name__in=['view', 'add'], is_deleted=False, is_active=True)}
    created_count = 0
    for config in StaffAccessConfiguration.objects.filter(
        app_module_id=driver.unique_id, is_deleted=False, is_active=True
    ):
        for name in ('view', 'add'):
            action = actions.get(name)
            if action is None:
                continue
            identity = dict(
                staff_access_configuration_id=config.unique_id,
                userscreen_id=screen.unique_id,
                userscreenaction_id=action.unique_id,
            )
            # An inactive or deleted row represents an administrator's explicit
            # removal; leave it alone. Only fill grants never set up before.
            if StaffAccessConfigurationPermission.objects.filter(**identity).exists():
                continue
            StaffAccessConfigurationPermission.objects.create(
                **identity, mainscreen_id=screen.mainscreen_id,
                is_deleted=False, is_active=True,
            )
            created_count += 1
    return created_count

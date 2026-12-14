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


def ensure_weighment_catalog(screen_name='trip-weighments', source_name='bin-collection-events', action_names=('view', 'add')):
    from django.db.models import Max
    from app.models.superadmin.screen_management.mainscreen import MainScreen
    from app.models.superadmin.screen_management.companyuserscreenpermission import CompanyUserScreenPermission

    main = MainScreen.objects.filter(mainscreen_name='schedule-operations', is_deleted=False).first()
    if main is None:
        return None
    screen, _ = UserScreen.objects.get_or_create(
        userscreen_name=screen_name,
        defaults=dict(mainscreen_id=main.unique_id, folder_name=screen_name,
                      icon_name=screen_name, is_active=True, is_deleted=False,
                      order_no=(UserScreen.objects.filter(mainscreen_id=main.unique_id).aggregate(n=Max('order_no'))['n'] or 0) + 1),
    )
    # Mirror the bin-event capability at the same company/project boundary.
    # Existing inactive/deleted weighment grants remain explicit revocations.
    bins = UserScreen.objects.filter(userscreen_name=source_name, is_deleted=False).first()
    if bins is None:
        return screen
    action_ids = list(UserScreenAction.objects.filter(variable_name__in=action_names, is_active=True, is_deleted=False).values_list('unique_id', flat=True))
    sources = CompanyUserScreenPermission.objects.filter(
        userscreen_id=bins.unique_id, permission_type='screen',
        userscreenaction_id__in=action_ids, is_active=True, is_deleted=False,
    )
    for source in sources:
        identity = dict(company_id=source.company_id, project_id=source.project_id,
                        userscreen_id=screen.unique_id, userscreenaction_id=source.userscreenaction_id,
                        permission_type='screen')
        if not CompanyUserScreenPermission.objects.filter(**identity).exists():
            CompanyUserScreenPermission.objects.create(
                **identity, mainscreen_id=screen.mainscreen_id, order_no=source.order_no,
                is_active=True, is_deleted=False,
            )
    return screen


def ensure_driver_weighment_access():
    ensure_weighment_catalog()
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

"""Backfill the new Extra Collection Requests screen at existing tenant scopes."""
from app.models.superadmin.screen_management.app_module import AppModule
from app.models.superadmin.screen_management.userscreenaction import UserScreenAction
from app.models.superadmin.screen_management.companyuserscreenpermission import CompanyUserScreenPermission
from app.models.superadmin.staff_management.staff_access_configuration import (
    StaffAccessConfiguration, StaffAccessConfigurationPermission,
)
from app.services.driver_weighment_access import ensure_weighment_catalog


EXTRA_ACTIONS = {
    'driver': ('view', 'add'),
    'operator': ('view', 'add'),
    'supervisor': ('view', 'add', 'edit'),
}


def ensure_extra_collection_access():
    # Re-trip review and extra-stop review belong to the same company/project
    # operations capability. Populate only scopes already enabled there.
    screen = ensure_weighment_catalog(
        screen_name='extra-collection-requests', source_name='retrip-requests',
        action_names=('view', 'add', 'edit'),
    )
    if screen is None or not screen.is_active or screen.is_deleted:
        return 0
    modules = dict(AppModule.objects.filter(
        surface_key__in=EXTRA_ACTIONS, is_active=True, is_deleted=False,
    ).values_list('unique_id', 'surface_key'))
    actions = {a.variable_name: a for a in UserScreenAction.objects.filter(
        variable_name__in=('view', 'add', 'edit'), is_active=True, is_deleted=False,
    )}
    count = 0
    for config in StaffAccessConfiguration.objects.filter(
        app_module_id__in=modules, is_active=True, is_deleted=False,
    ):
        for name in EXTRA_ACTIONS[modules[config.app_module_id]]:
            action = actions.get(name)
            if action is None:
                continue
            catalog = CompanyUserScreenPermission.objects.filter(
                company_id=config.company_id, userscreen_id=screen.unique_id,
                userscreenaction_id=action.unique_id, permission_type='screen',
                is_active=True, is_deleted=False,
            )
            projects = config.get_project_ids()
            catalog = catalog.filter(project_id__in=projects) if projects else catalog.filter(project_id__isnull=True)
            if not catalog.exists():
                continue
            identity = dict(staff_access_configuration_id=config.unique_id,
                            userscreen_id=screen.unique_id, userscreenaction_id=action.unique_id)
            # Preserve a deliberate revocation, including soft-deleted rows.
            if StaffAccessConfigurationPermission.objects.filter(**identity).exists():
                continue
            StaffAccessConfigurationPermission.objects.create(
                **identity, mainscreen_id=screen.mainscreen_id, is_active=True, is_deleted=False,
            )
            count += 1
    return count

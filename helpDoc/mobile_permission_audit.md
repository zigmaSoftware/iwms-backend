# Driver and supervisor mobile permission audit

The driver app uses the ordinary web Staff Access Configuration grants. A screen must first exist in UserScreen and the company/project CompanyUserScreenPermission catalog before the web can offer its actions. Selecting all visible actions cannot grant a missing catalog entry.

Live check on 2026-12-14: driver_user lacked only schedule-operations/extra-collection-requests (view/add) against the current driver template. That screen was absent from the selected project catalog. Weighbridge view/add is now present. Supervisor login was not tested; its review uses this same missing project catalog screen.

## Driver actions

| Module | Screen | Actions |
|---|---|---|
| customers | customercreations | view |
| schedule-operations | daily-trip-assignments | view, edit |
| schedule-operations | daily-trip-collection-points | view, edit |
| schedule-operations | daily-trip-household-collections | view, edit |
| schedule-operations | bin-collection-events | view, add |
| schedule-operations | daily-trip-logs | view, add, edit |
| schedule-operations | vehicle-breakdowns | view, add |
| schedule-operations | trip-delay-reports | view, add |
| schedule-operations | staff-notifications | view, add, edit |
| schedule-operations | retrip-requests | view |
| schedule-operations | extra-collection-requests | view, add |
| schedule-operations | trip-weighments | view, add |
| attendance | attendance | view, add, edit |
| schedule-setup | collection-points | view |
| transport-masters | vehicle-creation | view |
| transport-masters | vehicle-type | view |

## Extra stops workflow

- Driver: Extra Collection Requests view/add. The trip lifecycle request endpoint sends the request; the separate list/detail endpoints need this screen grant.
- Supervisor: Extra Collection Requests view/edit; add also permits raising a request on a crew’s behalf. Nearby stops uses view; assign and decline use edit. Trip ownership and tenant checks still apply.
- Re-Trip Requests is a separate screen: driver view, supervisor view/edit. It handles continuing unfinished work, while Extra Collection Requests handles spare capacity after finishing stops.

The grievance-tickets route is an alias for the tickets screen, not another checkbox to seed.

## Deployment

After deploying the backend code, run inside the deployed backend environment:

```sh
python manage.py repair_extra_collection_access
```

The same setup also runs with manage.py migrate through post_migrate. The repair populates the Extra Collection Requests catalog at scopes with Re-Trip Requests capabilities, adds role-specific grants only within configured company/project catalogs, and preserves existing inactive/deleted grants. Refresh the web form and sign out/in on mobile to reload permission snapshots.

No frontend or app rebuild is required for this permission repair. This change was tested locally; the live database has not been changed.

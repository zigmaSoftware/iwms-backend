"""Spare parts screens: one screen's grant must cover the dropdowns its own
form loads, while writes to those other resources still need their own grant.

Each case is (screen granted, request the screen's page makes)."""
import pytest

from app.viewsets.masters.transport_masters.spare_category_viewset import SpareCategoryViewSet
from app.viewsets.masters.transport_masters.spare_issue_viewset import SpareIssueViewSet
from app.viewsets.masters.transport_masters.spare_item_viewset import SpareItemViewSet
from app.viewsets.masters.transport_masters.spare_stock_viewset import SpareStockViewSet
from app.viewsets.masters.transport_masters.vehicleCreation_viewset import VehicleCreationViewSet
from app.viewsets.masters.transport_masters.vehicle_service_viewset import VehicleServiceViewSet

from tests.test_middleware.test_module_permission_middleware import _run_as

BASE = "/api/v1/transport-masters"

VIEWS = {
    "spare-categories": SpareCategoryViewSet,
    "spare-items": SpareItemViewSet,
    "spare-stocks": SpareStockViewSet,
    "spare-issues": SpareIssueViewSet,
    "vehicle-services": VehicleServiceViewSet,
    "vehicle-creation": VehicleCreationViewSet,
}

# screen -> resources its page reads besides its own (form dropdowns, filters,
# the available-stock figure).
PAGE_LOOKUPS = {
    "spare-items": ("spare-categories",),
    "spare-stocks": ("spare-items", "spare-categories"),
    "spare-issues": ("spare-items", "vehicle-creation", "spare-stocks"),
    "vehicle-services": ("vehicle-creation", "spare-items"),
}


def grant(screen, *actions):
    return {"transport-masters": {screen: list(actions or ("view",))}}


@pytest.mark.parametrize("screen", sorted(VIEWS))
def test_each_screen_reaches_its_own_api(monkeypatch, screen):
    perms = grant(screen, "view", "add", "edit", "delete")
    for method, path in (
        ("get", f"{BASE}/{screen}/"),
        ("post", f"{BASE}/{screen}/"),
        ("patch", f"{BASE}/{screen}/X1/"),
        ("delete", f"{BASE}/{screen}/X1/"),
    ):
        status, _ = _run_as(monkeypatch, perms, method, path, VIEWS[screen])
        assert status == 200, (screen, method)


@pytest.mark.parametrize("screen", sorted(VIEWS))
def test_no_grant_no_access(monkeypatch, screen):
    status, _ = _run_as(monkeypatch, {}, "get", f"{BASE}/{screen}/", VIEWS[screen])
    assert status == 403


@pytest.mark.parametrize(
    "screen,lookup",
    [(screen, lookup) for screen, lookups in PAGE_LOOKUPS.items() for lookup in lookups],
)
def test_form_dropdowns_come_with_the_screen(monkeypatch, screen, lookup):
    perms = grant(screen, "view", "add")
    status, request = _run_as(monkeypatch, perms, "get", f"{BASE}/{lookup}/", VIEWS[lookup])
    assert status == 200, f"{screen} page cannot load {lookup}"
    # ...but only to read it.
    status, _ = _run_as(monkeypatch, perms, "post", f"{BASE}/{lookup}/", VIEWS[lookup])
    assert status == 403, f"{screen} grant must not allow writing {lookup}"


def test_stock_summary_follows_spare_stock_view(monkeypatch):
    path = f"{BASE}/spare-stocks/summary/"
    assert _run_as(monkeypatch, grant("spare-stocks"), "get", path, SpareStockViewSet)[0] == 200
    assert _run_as(monkeypatch, grant("spare-issues"), "get", path, SpareStockViewSet)[0] == 200
    assert _run_as(monkeypatch, grant("spare-categories"), "get", path, SpareStockViewSet)[0] == 403


def test_vehicle_history_follows_vehicle_view(monkeypatch):
    path = f"{BASE}/vehicle-creation/V1/maintenance-history/"
    assert _run_as(monkeypatch, grant("vehicle-creation"), "get", path, VehicleCreationViewSet)[0] == 200
    # Issue/return users read vehicles for their dropdown, which covers the history too.
    assert _run_as(monkeypatch, grant("spare-issues"), "get", path, VehicleCreationViewSet)[0] == 200
    assert _run_as(monkeypatch, grant("spare-categories"), "get", path, VehicleCreationViewSet)[0] == 403


def test_service_schedule_is_gone(monkeypatch):
    from app.utils.permission_catalog import SCREEN_STRUCTURE
    screens = {name for screens in SCREEN_STRUCTURE.values() for name in screens}
    assert "service-schedules" not in screens

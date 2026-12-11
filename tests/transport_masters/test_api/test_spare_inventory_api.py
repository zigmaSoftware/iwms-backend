"""Spare stock balance: purchases and returns add stock, issues remove it,
and nothing may push an item's stock below zero."""
import pytest

from app.models.masters.transport_masters.spare_category import SpareCategory
from app.models.masters.transport_masters.spare_issue import SpareIssue
from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.spare_stock import SpareStock
from app.models.masters.transport_masters.vehicleCreation import VehicleCreation

STOCKS = "/api/v1/transport-masters/spare-stocks/"
ISSUES = "/api/v1/transport-masters/spare-issues/"
SUMMARY = STOCKS + "summary/"


@pytest.fixture
def item(company, project):
    category = SpareCategory.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        category_name="Tyre", unit="Nos",
    )
    return SpareItem.objects.create(
        company_id=company.unique_id, project_id=project.unique_id,
        category_id=category.unique_id, item_name="Front Tyre", item_code="TY-01",
        reorder_level=2,
    )


@pytest.fixture
def vehicle(company, project):
    vehicle = VehicleCreation.objects.filter(company_id=company.unique_id).first()
    if vehicle:
        return vehicle
    fields = {f.name for f in VehicleCreation._meta.get_fields()}
    data = {"vehicle_no": "TN01AB1234"}
    if "company_id" in fields:
        data["company_id"] = company.unique_id
    if "project_id" in fields:
        data["project_id"] = project.unique_id
    try:
        return VehicleCreation.objects.create(**data)
    except Exception as exc:  # pragma: no cover - depends on VehicleCreation's required fields
        pytest.skip(f"Cannot build a VehicleCreation fixture: {exc}")


def purchase(company, project, item, qty, date="2026-11-01"):
    return SpareStock.objects.create(
        company_id=company.unique_id, project_id=project.unique_id, item_id=item.unique_id,
        received_date=date, received_quantity=qty, unit_price=100, total_amount=qty * 100,
    )


def issue_payload(company, project, item, vehicle, qty, kind="ISSUE", date="2026-11-10"):
    return {
        "company_id_input": company.unique_id, "project_id_input": project.unique_id,
        "vehicle_id_input": vehicle.unique_id, "item_id_input": item.unique_id,
        "transaction_date": date, "transaction_type": kind, "quantity": qty, "is_active": True,
    }


def summary_row(client, company, project, item):
    resp = client.get(SUMMARY, {"company_id": company.unique_id, "project_id": project.unique_id})
    assert resp.status_code == 200, resp.content
    return next(row for row in resp.json() if row["item_id"] == item.unique_id)


@pytest.mark.django_db
class TestSpareStockSummary:
    def test_balance_is_purchased_plus_returned_minus_issued(self, auth_client, company, project, item):
        purchase(company, project, item, 10)
        SpareIssue.objects.create(
            company_id=company.unique_id, project_id=project.unique_id, vehicle_id="V1",
            item_id=item.unique_id, transaction_date="2026-11-05", quantity=4,
            transaction_type="ISSUE",
        )
        SpareIssue.objects.create(
            company_id=company.unique_id, project_id=project.unique_id, vehicle_id="V1",
            item_id=item.unique_id, transaction_date="2026-11-06", quantity=1,
            transaction_type="RETURN",
        )
        row = summary_row(auth_client, company, project, item)
        assert (row["purchased"], row["issued"], row["returned"], row["current_stock"]) == (10, 4, 1, 7)
        assert row["stock_status"] == "IN_STOCK"
        assert row["unit"] == "Nos"

    def test_summary_without_company_or_project_lists_all_items(self, auth_client, company, project, item):
        # The list page defaults its company/project filter to "All".
        purchase(company, project, item, 6)
        resp = auth_client.get(SUMMARY)
        assert resp.status_code == 200, resp.content
        row = next(r for r in resp.json() if r["item_id"] == item.unique_id)
        assert row["current_stock"] == 6

    def test_inactive_and_deleted_records_are_ignored(self, auth_client, company, project, item):
        purchase(company, project, item, 5)
        inactive = purchase(company, project, item, 7, date="2026-11-02")
        inactive.is_active = False
        inactive.save()
        deleted = purchase(company, project, item, 9, date="2026-11-03")
        deleted.delete()
        assert summary_row(auth_client, company, project, item)["current_stock"] == 5

    def test_low_and_out_of_stock_status(self, auth_client, company, project, item):
        assert summary_row(auth_client, company, project, item)["stock_status"] == "OUT_OF_STOCK"
        purchase(company, project, item, 2)
        assert summary_row(auth_client, company, project, item)["stock_status"] == "LOW_STOCK"


@pytest.mark.django_db
class TestStockGuard:
    def test_issue_more_than_available_is_rejected(self, auth_client, company, project, item, vehicle):
        purchase(company, project, item, 3)
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 5), format="json")
        assert resp.status_code == 400
        assert "Available: 3" in str(resp.json())
        assert not SpareIssue.objects.exists()

    def test_issue_within_stock_reduces_balance(self, auth_client, company, project, item, vehicle):
        purchase(company, project, item, 3)
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 3), format="json")
        assert resp.status_code in (200, 201), resp.content
        assert summary_row(auth_client, company, project, item)["current_stock"] == 0

    def test_return_adds_stock(self, auth_client, company, project, item, vehicle):
        purchase(company, project, item, 3)
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 3), format="json")
        resp = auth_client.post(
            ISSUES, issue_payload(company, project, item, vehicle, 2, kind="RETURN", date="2026-11-11"), format="json"
        )
        assert resp.status_code in (200, 201), resp.content
        assert summary_row(auth_client, company, project, item)["current_stock"] == 2

    def test_editing_an_issue_counts_its_own_quantity_as_available(
        self, auth_client, company, project, item, vehicle
    ):
        purchase(company, project, item, 5)
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 4), format="json")
        issue_id = resp.json()["unique_id"]
        # 5 purchased, this record already holds 4 -> it may grow to 5 but not 6.
        ok = auth_client.patch(f"{ISSUES}{issue_id}/", {"quantity": 5}, format="json")
        assert ok.status_code == 200, ok.content
        too_many = auth_client.patch(f"{ISSUES}{issue_id}/", {"quantity": 6}, format="json")
        assert too_many.status_code == 400

    def test_cannot_delete_purchase_already_issued(self, auth_client, company, project, item, vehicle):
        stock = purchase(company, project, item, 4)
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 3), format="json")
        resp = auth_client.delete(f"{STOCKS}{stock.unique_id}/", {"delete_reason": "test"}, format="json")
        assert resp.status_code == 400
        assert SpareStock.objects.get(pk=stock.pk).is_deleted is False

    def test_cannot_reduce_purchase_below_issued(self, auth_client, company, project, item, vehicle):
        stock = purchase(company, project, item, 4)
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 3), format="json")
        resp = auth_client.patch(f"{STOCKS}{stock.unique_id}/", {"received_quantity": 2}, format="json")
        assert resp.status_code == 400
        ok = auth_client.patch(f"{STOCKS}{stock.unique_id}/", {"received_quantity": 3}, format="json")
        assert ok.status_code == 200, ok.content


def make_vehicle(company, project, number):
    fields = {f.name for f in VehicleCreation._meta.get_fields()}
    data = {"vehicle_no": number}
    if "company_id" in fields:
        data["company_id"] = company.unique_id
    if "project_id" in fields:
        data["project_id"] = project.unique_id
    return VehicleCreation.objects.create(**data)


@pytest.mark.django_db
class TestFlowLoopholes:
    def test_same_item_can_be_issued_to_two_vehicles_on_one_day(self, auth_client, company, project, item, vehicle):
        other = make_vehicle(company, project, "TN01ZZ9999")
        purchase(company, project, item, 4)
        first = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 1), format="json")
        second = auth_client.post(ISSUES, issue_payload(company, project, item, other, 1), format="json")
        assert first.status_code in (200, 201), first.content
        assert second.status_code in (200, 201), second.content

    def test_two_purchases_of_one_item_on_one_day(self, auth_client, company, project, item):
        payload = {
            "company_id_input": company.unique_id, "project_id_input": project.unique_id,
            "item_id_input": item.unique_id, "received_date": "2026-11-01",
            "received_quantity": 2, "unit_price": 10, "is_active": True,
        }
        assert auth_client.post(STOCKS, payload, format="json").status_code in (200, 201)
        assert auth_client.post(STOCKS, payload, format="json").status_code in (200, 201)

    def test_cannot_return_more_than_issued_to_that_vehicle(self, auth_client, company, project, item, vehicle):
        other = make_vehicle(company, project, "TN01ZZ9999")
        purchase(company, project, item, 5)
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 2), format="json")
        # Never issued to `other`.
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, other, 1, kind="RETURN"), format="json")
        assert resp.status_code == 400
        # More than the 2 issued to `vehicle`.
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 3, kind="RETURN"), format="json")
        assert resp.status_code == 400
        ok = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 2, kind="RETURN"), format="json")
        assert ok.status_code in (200, 201), ok.content

    def test_cannot_delete_issue_already_returned(self, auth_client, company, project, item, vehicle):
        purchase(company, project, item, 5)
        issue_id = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 2), format="json").json()["unique_id"]
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 2, kind="RETURN"), format="json")
        resp = auth_client.delete(f"{ISSUES}{issue_id}/", {"delete_reason": "test"}, format="json")
        assert resp.status_code == 400

    @pytest.mark.parametrize("qty", [0, -1])
    def test_quantity_must_be_positive(self, auth_client, company, project, item, vehicle, qty):
        purchase(company, project, item, 5)
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, qty), format="json")
        assert resp.status_code == 400

    def test_future_dates_rejected(self, auth_client, company, project, item, vehicle):
        purchase(company, project, item, 5)
        resp = auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 1, date="2999-01-01"), format="json")
        assert resp.status_code == 400

    def test_duplicate_item_code_is_400_not_500(self, auth_client, company, project, item):
        resp = auth_client.post("/api/v1/transport-masters/spare-items/", {
            "company_id_input": company.unique_id, "project_id_input": project.unique_id,
            "category_id_input": item.category_id, "item_name": "Copy", "item_code": "ty-01",
            "reorder_level": 0,
        }, format="json")
        assert resp.status_code == 400
        assert "item_code" in resp.json()

    def test_item_with_records_cannot_be_deleted(self, auth_client, company, project, item):
        purchase(company, project, item, 1)
        resp = auth_client.delete(f"/api/v1/transport-masters/spare-items/{item.unique_id}/", {"delete_reason": "t"}, format="json")
        assert resp.status_code == 400
        assert SpareItem.objects.get(pk=item.pk).is_deleted is False

    def test_category_with_items_cannot_be_deleted(self, auth_client, item):
        resp = auth_client.delete(f"/api/v1/transport-masters/spare-categories/{item.category_id}/", {"delete_reason": "t"}, format="json")
        assert resp.status_code == 400

    def test_document_type_is_checked(self, auth_client, company, project, item):
        from django.core.files.uploadedfile import SimpleUploadedFile
        resp = auth_client.post(STOCKS, {
            "company_id_input": company.unique_id, "project_id_input": project.unique_id,
            "item_id_input": item.unique_id, "received_date": "2026-11-01",
            "received_quantity": 1, "unit_price": 1, "is_active": "true",
            "document": SimpleUploadedFile("bill.html", b"<script>alert(1)</script>", content_type="text/html"),
        }, format="multipart")
        assert resp.status_code == 400
        assert "document" in resp.json()


@pytest.mark.django_db
class TestVehicleMaintenanceHistory:
    def test_history_counts_issues_returns_and_services(self, auth_client, company, project, item, vehicle):
        from app.models.masters.transport_masters.vehicle_service import VehicleService
        purchase(company, project, item, 10)
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 2, date="2026-11-02"), format="json")
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 3, date="2026-11-03"), format="json")
        auth_client.post(ISSUES, issue_payload(company, project, item, vehicle, 1, kind="RETURN", date="2026-11-04"), format="json")
        VehicleService.objects.create(
            company_id=company.unique_id, project_id=project.unique_id, vehicle_id=vehicle.unique_id,
            item_type="GENERAL", service_date="2026-11-05", service_cost=500,
        )
        resp = auth_client.get(f"/api/v1/transport-masters/vehicle-creation/{vehicle.unique_id}/maintenance-history/")
        assert resp.status_code == 200, resp.content
        data = resp.json()
        assert data["spare_summary"]["issue_count"] == 2
        assert data["spare_summary"]["issued_quantity"] == 5
        assert data["spare_summary"]["returned_quantity"] == 1
        assert data["items"][0]["in_vehicle"] == 4
        assert data["service_summary"]["service_count"] == 1
        assert data["service_summary"]["last_service_date"] == "2026-11-05"

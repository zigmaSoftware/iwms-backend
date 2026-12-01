"""Spare parts and service history for one vehicle.

Counts only active, non-deleted records — the same records that move stock
(see app/services/spare_inventory.py).
"""

from collections import defaultdict
from decimal import Decimal

from app.models.masters.transport_masters.spare_category import SpareCategory
from app.models.masters.transport_masters.spare_issue import SpareIssue
from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.vehicle_service import VehicleService

ISSUE = SpareIssue.TransactionTypeChoices.ISSUE
RETURN = SpareIssue.TransactionTypeChoices.RETURN


def _iso(value):
    return value.isoformat() if value else None


def vehicle_maintenance_history(vehicle, request=None):
    transactions = list(
        SpareIssue.objects.filter(vehicle_id=vehicle.unique_id, is_deleted=False, is_active=True)
        .order_by("-transaction_date", "-created_at")
    )
    services = list(
        VehicleService.objects.filter(vehicle_id=vehicle.unique_id, is_deleted=False, is_active=True)
        .order_by("-service_date", "-created_at")
    )

    item_ids = {t.item_id for t in transactions} | {s.item_id for s in services if s.item_id}
    items = {item.unique_id: item for item in SpareItem.objects.filter(unique_id__in=item_ids)}
    categories = {
        c.unique_id: c
        for c in SpareCategory.objects.filter(unique_id__in={i.category_id for i in items.values()})
    }

    def item_info(item_id):
        item = items.get(item_id)
        category = categories.get(item.category_id) if item else None
        return {
            "item_id": item_id,
            "item_name": item.item_name if item else "",
            "item_code": item.item_code if item else "",
            "unit": category.unit if category else "",
        }

    # ---- spare parts -------------------------------------------------
    per_item = defaultdict(lambda: {"issued": 0, "returned": 0, "issue_count": 0, "return_count": 0})
    spare_rows = []
    for t in transactions:
        bucket = per_item[t.item_id]
        if t.transaction_type == RETURN:
            bucket["returned"] += t.quantity
            bucket["return_count"] += 1
        else:
            bucket["issued"] += t.quantity
            bucket["issue_count"] += 1
        spare_rows.append({
            "unique_id": t.unique_id,
            "date": _iso(t.transaction_date),
            "transaction_type": t.transaction_type,
            "quantity": t.quantity,
            "remarks": t.remarks or "",
            **item_info(t.item_id),
        })

    item_rows = []
    for item_id, bucket in per_item.items():
        item_rows.append({
            **item_info(item_id),
            **bucket,
            "in_vehicle": bucket["issued"] - bucket["returned"],
        })
    item_rows.sort(key=lambda row: row["item_name"].lower())

    issues = [t for t in transactions if t.transaction_type != RETURN]
    returns = [t for t in transactions if t.transaction_type == RETURN]

    # ---- services ----------------------------------------------------
    by_type = defaultdict(int)
    total_cost = Decimal("0")
    service_rows = []
    for s in services:
        by_type[s.item_type] += 1
        total_cost += s.service_cost or 0
        document = None
        if s.document:
            document = request.build_absolute_uri(s.document.url) if request else s.document.url
        service_rows.append({
            "unique_id": s.unique_id,
            "date": _iso(s.service_date),
            "item_type": s.item_type,
            "item_type_label": s.get_item_type_display(),
            "service_cost": str(s.service_cost or 0),
            "remarks": s.remarks or "",
            "document": document,
            **(item_info(s.item_id) if s.item_id else {"item_id": None, "item_name": "", "item_code": "", "unit": ""}),
        })

    return {
        "vehicle_id": vehicle.unique_id,
        "vehicle_no": vehicle.vehicle_no,
        "spare_summary": {
            "issue_count": len(issues),
            "issued_quantity": sum(t.quantity for t in issues),
            "return_count": len(returns),
            "returned_quantity": sum(t.quantity for t in returns),
            "last_issue_date": _iso(issues[0].transaction_date) if issues else None,
        },
        "service_summary": {
            "service_count": len(services),
            "total_cost": str(total_cost),
            "last_service_date": _iso(services[0].service_date) if services else None,
            "by_type": [
                {"item_type": choice.value, "label": choice.label, "count": by_type.get(choice.value, 0)}
                for choice in VehicleService.ItemTypeChoices
            ],
        },
        "items": item_rows,
        "spare_transactions": spare_rows,
        "services": service_rows,
    }

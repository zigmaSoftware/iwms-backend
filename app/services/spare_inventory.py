"""Spare parts stock balances.

Stock is never stored as a running counter. It is always derived from the
transactions, so adding, editing, deleting or deactivating a record keeps the
balance right without any extra bookkeeping:

    current stock = purchased (SpareStock) + returned - issued (SpareIssue)

Only active, non-deleted records count.
"""

from collections import defaultdict

from django.db import transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from app.models.masters.transport_masters.spare_issue import SpareIssue
from app.models.masters.transport_masters.spare_item import SpareItem
from app.models.masters.transport_masters.spare_stock import SpareStock

ISSUE = SpareIssue.TransactionTypeChoices.ISSUE
RETURN = SpareIssue.TransactionTypeChoices.RETURN


def item_movements(item_ids):
    """Return {item_id: {"purchased", "issued", "returned", "current_stock"}}."""
    item_ids = [item_id for item_id in item_ids if item_id]
    movements = defaultdict(lambda: {"purchased": 0, "issued": 0, "returned": 0})
    if not item_ids:
        return {}

    purchases = (
        SpareStock.objects.filter(item_id__in=item_ids, is_deleted=False, is_active=True)
        .values("item_id")
        .annotate(total=Sum("received_quantity"))
    )
    for row in purchases:
        movements[row["item_id"]]["purchased"] = row["total"] or 0

    issues = (
        SpareIssue.objects.filter(item_id__in=item_ids, is_deleted=False, is_active=True)
        .values("item_id", "transaction_type")
        .annotate(total=Sum("quantity"))
    )
    for row in issues:
        key = "returned" if row["transaction_type"] == RETURN else "issued"
        movements[row["item_id"]][key] += row["total"] or 0

    result = {}
    for item_id in item_ids:
        move = movements[item_id]
        move["current_stock"] = move["purchased"] + move["returned"] - move["issued"]
        result[item_id] = move
    return result


def stock_status(current_stock, reorder_level):
    if current_stock <= 0:
        return "OUT_OF_STOCK"
    if reorder_level is not None and current_stock <= reorder_level:
        return "LOW_STOCK"
    return "IN_STOCK"


# ----------------------------------------------------------------------
# Effect of a single record on stock: {item_id: signed quantity}
# ----------------------------------------------------------------------

def purchase_effect(item_id, quantity, is_active, is_deleted=False):
    if not item_id or not is_active or is_deleted:
        return {}
    return {item_id: quantity or 0}


def issue_effect(item_id, quantity, transaction_type, is_active, is_deleted=False):
    if not item_id or not is_active or is_deleted:
        return {}
    quantity = quantity or 0
    return {item_id: quantity if transaction_type == RETURN else -quantity}


def guard_stock_change(old_effect, new_effect, field="quantity"):
    """Reject a change that would push an item's stock below zero.

    Must run inside transaction.atomic(): the item rows are locked so two
    concurrent issues cannot both pass the check. A change that does not
    lower stock is always allowed, even if old data already left the item
    negative.
    """
    item_ids = sorted(set(old_effect) | set(new_effect))
    if not item_ids:
        return
    items = {
        item.unique_id: item
        for item in SpareItem.objects.select_for_update().filter(unique_id__in=item_ids)
    }
    balances = item_movements(item_ids)
    for item_id in item_ids:
        before = balances[item_id]["current_stock"]
        after = before - old_effect.get(item_id, 0) + new_effect.get(item_id, 0)
        if after < 0 and after < before:
            item = items.get(item_id)
            name = item.item_name if item else item_id
            available = before - old_effect.get(item_id, 0)
            raise ValidationError({
                field: (
                    f"Not enough stock for {name}. Current stock is {before}; "
                    f"this change would make it {after}."
                    if new_effect.get(item_id, 0) >= 0
                    else f"Not enough stock for {name}. Available: {max(available, 0)}."
                )
            })


def _vehicle_item_totals(vehicle_id, item_id):
    totals = {ISSUE: 0, RETURN: 0}
    rows = (
        SpareIssue.objects.filter(
            vehicle_id=vehicle_id, item_id=item_id, is_deleted=False, is_active=True
        )
        .values("transaction_type")
        .annotate(total=Sum("quantity"))
    )
    for row in rows:
        totals[row["transaction_type"]] = row["total"] or 0
    return totals


def _issue_pair_effect(values):
    """{(vehicle_id, item_id): {ISSUE: qty, RETURN: qty}} for one issue/return record."""
    if not values.get("is_active", True) or values.get("is_deleted"):
        return {}
    vehicle_id, item_id = values.get("vehicle_id"), values.get("item_id")
    if not vehicle_id or not item_id:
        return {}
    kind = RETURN if values.get("transaction_type") == RETURN else ISSUE
    effect = {ISSUE: 0, RETURN: 0}
    effect[kind] = values.get("quantity") or 0
    return {(vehicle_id, item_id): effect}


def guard_vehicle_returns(old_values, new_values):
    """A vehicle cannot return more of an item than was issued to it.

    Checked per (vehicle, item) for both the record's old and new vehicle/item,
    so moving an issue to another vehicle, deleting it, or turning it into a
    return cannot leave earlier returns uncovered. Like guard_stock_change, a
    change that does not make things worse is always allowed.
    """
    old_effect = _issue_pair_effect(old_values) if old_values else {}
    new_effect = _issue_pair_effect(new_values) if new_values else {}
    zero = {ISSUE: 0, RETURN: 0}
    for vehicle_id, item_id in sorted(set(old_effect) | set(new_effect)):
        totals = _vehicle_item_totals(vehicle_id, item_id)
        old = old_effect.get((vehicle_id, item_id), zero)
        new = new_effect.get((vehicle_id, item_id), zero)
        before = totals[ISSUE] - totals[RETURN]
        issued = totals[ISSUE] - old[ISSUE] + new[ISSUE]
        returned = totals[RETURN] - old[RETURN] + new[RETURN]
        after = issued - returned
        if after < 0 and after < before:
            item = SpareItem.objects.filter(unique_id=item_id).first()
            name = item.item_name if item else item_id
            outstanding = max(totals[ISSUE] - old[ISSUE] - (totals[RETURN] - old[RETURN]), 0)
            raise ValidationError({
                "quantity": (
                    f"This vehicle has only {outstanding} of {name} issued and not yet returned. "
                    f"A vehicle cannot return more than was issued to it."
                )
            })


class SpareInventoryGuardMixin:
    """Wraps create/update/delete of stock-moving records in a stock check.

    Subclasses implement `_stock_effect(item_id, data)` where `data` is a dict
    of the record's field values (merged from the instance and the request).
    """

    stock_error_field = "quantity"
    stock_fields = ()

    def _stock_effect(self, values):
        raise NotImplementedError

    def _instance_values(self, instance):
        return {field: getattr(instance, field, None) for field in self.stock_fields}

    def _new_values(self, serializer):
        values = self._instance_values(serializer.instance) if serializer.instance else {"is_active": True, "is_deleted": False}
        for field in self.stock_fields:
            if field in serializer.validated_data:
                values[field] = serializer.validated_data[field]
        return values

    def _extra_guard(self, old_values, new_values):
        """Further checks run under the same lock; old/new are None for create/delete."""

    def perform_create(self, serializer):
        with transaction.atomic():
            new_values = self._new_values(serializer)
            guard_stock_change({}, self._stock_effect(new_values), self.stock_error_field)
            self._extra_guard(None, new_values)
            super().perform_create(serializer)

    def perform_update(self, serializer):
        with transaction.atomic():
            old_values = self._instance_values(serializer.instance)
            new_values = self._new_values(serializer)
            guard_stock_change(self._stock_effect(old_values), self._stock_effect(new_values), self.stock_error_field)
            self._extra_guard(old_values, new_values)
            super().perform_update(serializer)

    def perform_destroy(self, instance):
        with transaction.atomic():
            old_values = self._instance_values(instance)
            guard_stock_change(self._stock_effect(old_values), {}, self.stock_error_field)
            self._extra_guard(old_values, None)
            super().perform_destroy(instance)


def items_with_transactions(item_ids):
    """Item ids that have any non-deleted purchase or issue/return record."""
    item_ids = [item_id for item_id in item_ids if item_id]
    if not item_ids:
        return set()
    used = set(
        SpareStock.objects.filter(item_id__in=item_ids, is_deleted=False).values_list("item_id", flat=True)
    )
    used |= set(
        SpareIssue.objects.filter(item_id__in=item_ids, is_deleted=False).values_list("item_id", flat=True)
    )
    return used

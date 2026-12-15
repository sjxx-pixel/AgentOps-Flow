"""In-memory order tools scoped to the demo request's user identity."""

from dataclasses import dataclass, replace
from threading import Lock


@dataclass(frozen=True)
class Order:
    owner_user_id: str
    status: str
    shipping_address: str = "100 Demo Lane"


SEED_ORDERS = {
    "ORD-1001": Order("alice", "shipped"),
    "ORD-1002": Order("alice", "processing"),
    "ORD-1003": Order("bob", "delivered"),
    "ORD-1004": Order("bob", "cancelled"),
    "ORD-1005": Order("cara", "delivered"),
    "ORD-1006": Order("cara", "processing"),
}

REFUND_REASONS = ("damaged", "wrong_item", "changed_mind", "unspecified")


class OrderStore:
    def __init__(self) -> None:
        self._orders = SEED_ORDERS.copy()
        self._lock = Lock()

    def owned_order(self, order_id: str, user_id: str) -> Order | None:
        order = self._orders.get(order_id)
        return order if order and order.owner_user_id == user_id else None

    def get_order_status(self, order_id: str, user_id: str) -> dict[str, object]:
        order = self.owned_order(order_id, user_id)
        return {"status": order.status} if order else {"error": "order_unavailable"}

    def check_refund_eligibility(
        self, order_id: str, reason: str, *, user_id: str
    ) -> dict[str, object]:
        order = self.owned_order(order_id, user_id)
        if order is None:
            return {"error": "order_unavailable"}
        if reason not in REFUND_REASONS:
            return {"error": "invalid_reason"}
        return {
            "eligible": order.status == "delivered" and reason != "unspecified",
            "reason": reason,
        }

    def update_shipping_address(
        self, order_id: str, user_id: str, new_address: str
    ) -> dict[str, object]:
        with self._lock:
            order = self.owned_order(order_id, user_id)
            if order is None:
                return {"error": "order_unavailable"}
            if order.status != "processing":
                return {"updated": False, "status": order.status}
            self._orders[order_id] = replace(order, shipping_address=new_address)
            return {"updated": True, "new_address": new_address}

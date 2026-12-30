
from database.queries import (
    get_order_details,
    get_account_details,
    get_shipment_status,
    get_refund_details,
    get_pending_approvals,
    get_order_history
)

print("\n--- ORDER DETAILS ---")
print(get_order_details(1))

print("\n--- ACCOUNT DETAILS ---")
print(get_account_details(1))

print("\n--- SHIPMENT STATUS ---")
print(get_shipment_status(1))

print("\n--- REFUND DETAILS ---")
print(get_refund_details(8))

print("\n--- PENDING APPROVALS ---")
print(get_pending_approvals())

print("\n--- ORDER HISTORY ---")
print(get_order_history(1))

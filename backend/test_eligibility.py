
from backend.eligibility import check_refund_eligibility

for order_id in range(1, 31):
    result = check_refund_eligibility(order_id)

    print(f"\nOrder #{order_id}")
    print(f"Eligible: {result.eligible}")
    print(f"Reason: {result.reason}")
    print(f"Refund amount: {result.refund_amount}")
    print(f"Days elapsed: {result.days_elapsed}")
    print(f"Refund window: {result.refund_window}")
    print(f"Citations: {result.citations}")

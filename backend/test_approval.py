
from backend.approval_service import (
    request_approval,
    confirm_approval,
    validate_approval
)
from backend.eligibility import check_refund_eligibility

for order_id in range(1, 31):
    eligibility = check_refund_eligibility(order_id)

    if eligibility.eligible:
        break
else:
    raise RuntimeError("No eligible order found")

result = request_approval(order_id)

print("\n--- APPROVAL REQUEST ---")
print(result.model_dump())

assert result.success
assert result.approval_token is not None

token = result.approval_token
amount = result.refund_amount

print("\n--- BEFORE CONFIRMATION ---")
assert not validate_approval(token, order_id, amount)
print("Unauthorized execution blocked")

print("\n--- HUMAN CONFIRMATION ---")
assert confirm_approval(token, True)
print("Approval successful")

print("\n--- VALIDATION ---")
assert validate_approval(token, order_id, amount)
print("Approval verified")

print("\n--- TAMPERED AMOUNT ---")
assert not validate_approval(token, order_id, amount * 2)
print("Incorrect amount blocked")

print("\n--- DUPLICATE CONFIRMATION ---")
assert not confirm_approval(token, True)
print("Duplicate confirmation blocked")

print("\nALL APPROVAL CHECKS PASSED")

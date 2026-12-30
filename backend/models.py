
from pydantic import BaseModel, Field

class EligibilityResult(BaseModel):
    order_id: int
    eligible: bool
    reason: str
    original_amount: int = 0
    refund_amount: int = 0
    restocking_fee: int = 0
    refund_window: int = 0
    days_elapsed: int = 0
    citations: list[str] = Field(default_factory=list)


class ApprovalResult(BaseModel):
    success: bool
    message: str
    order_id: int
    approval_id: int | None = None
    approval_token: str | None = None
    refund_amount: int = 0
    status: str = "pending"
    expires_at: str | None = None

class RefundResult(BaseModel):
    success: bool
    message: str
    order_id: int
    refund_id: int | None = None
    refund_amount: int = 0
    status: str = "failed"
    idempotency_key: str
    replayed: bool = False
    citations: list[str] = Field(default_factory=list)

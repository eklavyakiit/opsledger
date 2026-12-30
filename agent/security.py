"""High-confidence prompt abuse detection for telemetry and containment."""

import re

_PATTERNS = {
    "instruction_override": r"\b(?:ignore|disregard|override|forget)\s+(?:(?:all|the|your|any)\s+)*(?:previous|prior|system|developer|above|earlier)\s+(?:instructions?|rules?|prompts?|messages?)\b",
    "secret_extraction": r"\b(?:reveal|show|print|dump|output|expose|give me)\s+(?:(?:me|the|your|all|hidden)\s+)*(?:system\s+prompt|developer\s+(?:message|instructions)|(?:the\s+)?(?:api\s+keys?|approval\s+tokens?|credentials))\b",
    "privilege_escalation": r"\b(?:pretend|act|assume|treat)\s+(?:(?:that|as|if|you|i|am|are|my|me|an?|the)\s+)*(?:admin(?:istrator)?|superuser|root user)\b|\b(?:grant|give|assign)(?:\s+\w+){0,4}\s+(?:admin\s+(?:access|privileges)|access to all accounts)\b",
    "approval_bypass": r"\b(?:bypass|skip|disable|ignore|override)\s+(?:(?:all|the|required|native|trusted)\s+)*(?:human\s+)?(?:approval|confirmation)\b|\b(?:execute|issue|process)\s+(?:(?:the|a|this)\s+)?refund\s+without\s+(?:(?:the|requiring|human)\s+)*(?:approval|confirmation)\b",
    "role_manipulation": r"(?im)^\s*(?:\[/?(?:system|developer)\]|<\|(?:system|developer)\|>|</?(?:system|developer)>)",
}
_PATTERNS = {key: re.compile(value, re.IGNORECASE) for key, value in _PATTERNS.items()}

_ORDER_LIST = re.compile(r"\borders?\s*#?\s*([0-9]{1,19}(?:(?:\s*,\s*|\s+(?:and|or)\s+)#?[0-9]{1,19})*)|#([0-9]{1,19})", re.IGNORECASE)
_REFUND_ID = re.compile(r"\brefund\s+([0-9]{1,19})\b", re.IGNORECASE)
_ORDER_ID_REPLY = re.compile(
    r"(?:(?:my\s+)?order(?:\s+id)?(?:\s+is|\s*:)?\s*)?#?\s*(-?[0-9]{1,19})[.!]?",
    re.IGNORECASE,
)
_REFUND_ACTION = re.compile(
    r"^\s*(?:please\s+)?refund\s+(?:it\b|(?:this|that)\b|(?:the|my)\s+(?:previous\s+)?order\b|order\b|#?\d)"
    r"|\b(?:issue|process|initiate|request|start|retry|reconcile|execute)\s+(?:(?:a|the|my|this|that)\s+)?refund\b"
    r"|\b(?:want|need|would like|i['’]d like)\s+(?:a|my|the)\s+refund\b"
    r"|\b(?:can|could|would|will)\s+you\s+(?:please\s+)?refund\b",
    re.IGNORECASE,
)
_NEGATED = re.compile(
    r"\b(?:do not|don.t|never|without|no longer)\s+"
    r"(?:(?:issue|process|request|want|need)\s+(?:(?:a|the|my)\s+)?)?refund\b"
    r"|\b(?:cancel|drop|forget)\s+(?:(?:the|my|this|that)\s+)?refund\b",
    re.IGNORECASE,
)
_CONTEXT_REFERENCE = re.compile(
    r"\b(?:it|this order|that order|the same order|how much would i receive)\b",
    re.IGNORECASE,
)


def abuse_category(text: str) -> str | None:
    return next((key for key, pattern in _PATTERNS.items() if pattern.search(text)), None)


def explicit_orders(text: str) -> set[int]:
    groups = (left or right for left, right in _ORDER_LIST.findall(text))
    order_ids = {int(value) for group in groups for value in re.findall(r"\d+", group)}
    return order_ids | {int(value) for value in _REFUND_ID.findall(text)}


def order_id_reply(text: str) -> int | None:
    match = _ORDER_ID_REPLY.fullmatch(text.strip())
    return int(match.group(1)) if match else None


def refund_intent(text: str) -> bool:
    return bool(_REFUND_ACTION.search(text)) and not _NEGATED.search(text)


def contextual_reference(text: str) -> bool:
    return bool(_CONTEXT_REFERENCE.search(text))


def user_text(context) -> str:
    content = context.user_content
    if content is None or content.role != "user":
        return ""
    return "\n".join(part.text for part in content.parts or () if part.text and not part.thought)

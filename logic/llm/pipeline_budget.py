"""Reserve context for downstream mandatory audits before spending inference."""

from dataclasses import dataclass

from pydantic import BaseModel

from core.schemas import AuditVerdict
from .tokenization import TokenBudget


@dataclass(frozen=True)
class AuditReserve:
    kind: str
    messages: list[dict[str, str]]
    include_primary: bool = False
    include_candidate: bool = False
    schema: type[BaseModel] = AuditVerdict
    extra_input_tokens: int = 0


async def measure_pipeline(
    budget: TokenBudget,
    messages: list[dict[str, str]],
    schema: type[BaseModel],
    kind: str,
    audits: tuple[AuditReserve, ...],
) -> int:
    """Return equivalent primary input size for the largest complete request.

    Measure audit framing and schema with the same tokenizer as the actual call.
    Reserve the primary completion cap for the unknown candidate, in addition to
    each audit's own output allowance. Actual requests are still checked separately.
    """
    count = await budget.input_tokens(messages, schema, kind)
    primary_cap = budget.request_output_limit(kind)
    for audit in audits:
        audit_messages = [*(messages if audit.include_primary else []), *audit.messages]
        audit_count = await budget.input_tokens(audit_messages, audit.schema, audit.kind)
        count = max(
            count,
            audit_count
            + audit.extra_input_tokens
            + (primary_cap if audit.include_candidate else 0)
            + budget.request_output_limit(audit.kind)
            - primary_cap,
        )
    return count

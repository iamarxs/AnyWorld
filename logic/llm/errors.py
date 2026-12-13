"""Failures shared by inference, validation and auditing."""


class LLMResolutionError(RuntimeError):
    """Raised when the LLM cannot produce valid structured output."""


class LLMRepairError(LLMResolutionError):
    """A public-safe error with a bounded, model-only repair hint."""

    def __init__(self, message: str, repair_hint: str):
        super().__init__(message)
        self.repair_hint = repair_hint


class PrivacyDisclosureError(LLMRepairError):
    """A protected literal or private mechanic appeared in output."""

    def __init__(self, message: str, repair_hint: str, *, category: str = ""):
        super().__init__(message, repair_hint)
        self.category = category


class LLMOutputTruncatedError(LLMResolutionError):
    """Raised when the provider exhausts the output token limit before completion."""


class LLMBackendUnavailableError(LLMResolutionError):
    """The provider connection failed before a usable model response arrived."""


class SummaryRejectedError(LLMResolutionError):
    """An audit rejected memory and supplied private repair instructions."""

    def __init__(self, corrections: list[str]):
        super().__init__("Summary changed durable facts; original memory retained.")
        self.corrections = corrections


class SecretNarrativeRejectedError(LLMResolutionError):
    """A joint audit rejected a candidate; retain its field corrections for repair."""

    def __init__(self, preserved: bool, corrections: list[str]):
        self.corrections = list(corrections)
        super().__init__(
            "Secret outcome privacy/consistency audit rejected output "
            f"(preserved={preserved}): " + "; ".join(corrections)
        )


class SecretPlanRejectedError(LLMResolutionError):
    """A private planning audit rejected grounded checks before rolling dice."""

    def __init__(self, corrections: list[str]):
        self.corrections = list(corrections)
        super().__init__(
            "Secret plan contradicts established circumstances: " + "; ".join(corrections)
        )


class InconclusiveAuditError(LLMResolutionError):
    """The auditor supplied no reliable verdict; do not commit or blindly regenerate."""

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


class LLMOutputTruncatedError(LLMResolutionError):
    """Raised when the provider exhausts the output token limit before completion."""


class LLMBackendUnavailableError(LLMResolutionError):
    """The provider connection failed before a usable model response arrived."""


class SummaryRejectedError(LLMResolutionError):
    """An audit rejected memory and supplied private repair instructions."""

    def __init__(self, corrections: list[str]):
        super().__init__("Summary changed durable facts; original memory retained.")
        self.corrections = corrections

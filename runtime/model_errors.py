"""Provider-neutral model client failures."""


class LLMClientError(RuntimeError):
    pass


class LLMInputError(LLMClientError):
    pass


class AssistantInstructionError(LLMInputError):
    """A deployment configuration failure; alternate models cannot bypass it."""

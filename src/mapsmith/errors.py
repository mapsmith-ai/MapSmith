"""Expected MapSmith failures whose messages are safe to show to tool callers."""


class DomainValueError(ValueError):
    """An anticipated invalid value or operation, distinct from library failures."""


class DomainTypeError(TypeError):
    """An anticipated invalid argument type, distinct from internal failures."""


class DomainRuntimeError(RuntimeError):
    """An anticipated runtime refusal with a fixed, actionable public message."""


class DomainImportError(ImportError):
    """An anticipated missing dependency with fixed installation guidance."""

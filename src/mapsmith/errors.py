"""Expected MapSmith failures whose messages are safe to show to tool callers."""


class DomainValueError(ValueError):
    """An anticipated invalid value or operation, distinct from library failures."""


class DomainTypeError(TypeError):
    """An anticipated invalid argument type, distinct from internal failures."""

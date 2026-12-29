"""Test-only MCP process for trusted and unexpected tool failures."""

from mapsmith import server
from mapsmith.errors import DomainValueError


@server._tool(annotations=server._READONLY)
def domain_failure() -> dict[str, str]:
    raise DomainValueError("C:/not-a-real-place/domain-sentinel")


@server._tool(annotations=server._READONLY)
def library_failure() -> dict[str, str]:
    raise ValueError("C:/not-a-real-place/library-sentinel")


@server._tool(annotations=server._READONLY)
def internal_failure() -> dict[str, str]:
    raise RuntimeError("C:/not-a-real-place/internal-sentinel")


if __name__ == "__main__":
    server.main()

"""Guarded import of the optional PostgreSQL driver."""

from ..errors import DomainImportError


def load_psycopg():
    try:
        import psycopg
    except ImportError as exc:
        raise DomainImportError(
            "durable PostgreSQL jobs require the postgres extra: install mapsmith[postgres]"
        ) from exc
    return psycopg

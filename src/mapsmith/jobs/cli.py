"""Administrative commands for MapSmith durable jobs."""

from __future__ import annotations

import argparse
import os

from .schema import migrate


def main() -> None:
    parser = argparse.ArgumentParser(prog="mapsmith-jobs")
    subparsers = parser.add_subparsers(dest="command", required=True)
    migrate_parser = subparsers.add_parser("migrate", help="Apply the durable-job schema")
    migrate_parser.add_argument("--database-url", help="Defaults to DATABASE_URL")
    arguments = parser.parse_args()
    if arguments.command == "migrate":
        url = arguments.database_url or os.environ.get("DATABASE_URL")
        if not url:
            parser.error("migrate requires --database-url or DATABASE_URL")
        version = migrate(url)
        print(f"MapSmith durable-job schema {version.version} ({version.checksum})")


if __name__ == "__main__":
    main()

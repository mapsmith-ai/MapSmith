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
    worker_parser = subparsers.add_parser("worker", help="Run the durable-job worker")
    worker_parser.add_argument("--database-url", help="Defaults to DATABASE_URL")
    worker_parser.add_argument("--once", action="store_true", help="Process at most one claim")
    arguments = parser.parse_args()
    url = getattr(arguments, "database_url", None) or os.environ.get("DATABASE_URL")
    if not url:
        parser.error(f"{arguments.command} requires --database-url or DATABASE_URL")
    if arguments.command == "migrate":
        version = migrate(url)
        print(f"MapSmith durable-job schema {version.version} ({version.checksum})")
    else:
        os.environ["DATABASE_URL"] = url
        from .worker import WorkerConfig, run_worker

        run_worker(WorkerConfig.from_env(once=arguments.once))


if __name__ == "__main__":
    main()

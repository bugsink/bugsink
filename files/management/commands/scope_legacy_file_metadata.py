from importlib import import_module
from math import isfinite

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections


class Command(BaseCommand):
    help = (
        "Assign projectless file metadata to projects referencing its debug IDs. "
        "Run before migrate: files migration 0009 deletes the projectless metadata needed for this rescue. "
        "Existing project-specific metadata is preserved."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--timeout', type=float, default=30,
            help=("Event-scanning budget in seconds (default: 30; 0 skips scanning). "
                  "Checked between blocking operations."))
        parser.add_argument('--database', default=DEFAULT_DB_ALIAS, choices=connections)

    def handle(self, *args, **options):
        timeout = options['timeout']
        if not isfinite(timeout) or timeout < 0:
            raise CommandError("--timeout must be a finite, non-negative number of seconds.")

        def report(message):
            self.stdout.write(message)
            self.stdout.flush()

        migration = import_module("files.migrations.0008_scope_legacy_file_metadata")
        completed = migration.rescue_legacy_file_metadata(
            apps, options['database'], timeout=timeout, report=report)
        if not completed:
            raise CommandError("Event scanning timed out. Increase --timeout and rerun before migrating.")

"""Generate shared main-database migrations in bsmain.

This shared-migration generator is entirely LLM-generated. Django detects the
changes for each model app; this command orders them and wraps operations for
other apps in ForApp, retaining their model labels and table names. New files
depend on the shared tail, plus the old bsmain predecessor when a partially
applied history disables its replacement. Snappea keeps its separate history.
"""

from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError
from django.core.management.commands.makemigrations import Command as OriginalCommand
from django.db.migrations import Migration
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.writer import MigrationWriter

from bugsink.migration_autodetector import SharedMigrationAutodetector
from bugsink.migration_operations import ForApp

from . import monkey_patch_deconstruct
monkey_patch_deconstruct()


class Command(OriginalCommand):
    autodetector = SharedMigrationAutodetector

    def write_migration_files(self, changes, update_previous_migration_paths=None):
        main_apps = set(settings.BUGSINK_APPS) - {"snappea"}
        main_changes = {(app, migration.name): migration for app, migrations in changes.items()
                        if app in main_apps for migration in migrations}
        if not main_changes:
            return super().write_migration_files(changes, update_previous_migration_paths)
        if update_previous_migration_paths:
            raise CommandError("Create a new shared migration instead of using --update.")

        loader = MigrationLoader(None)
        main = {key for key in loader.graph.nodes if key[0] in main_apps}
        tails = {key for key in main if not any(node.key in main for node in loader.graph.node_map[key].children)}
        if len(tails) != 1:
            raise CommandError("Main migrations must have one execution order before adding a migration.")
        previous = next(iter(tails))
        dependencies = {previous}
        dependencies.update(loader.graph.leaf_nodes("bsmain"))
        for key in loader.graph.leaf_nodes("bsmain"):
            replaced = [target for target in loader.graph.nodes[key].replaces if target[0] == "bsmain"]
            if replaced:
                # Keep the same-app edge when a partial upgrade disables the replacement.
                dependencies.add(max(replaced))
        for migration in main_changes.values():
            dependencies.update(dep for dep in migration.dependencies if dep[0] not in main_apps)

        ordered = []
        remaining = dict(main_changes)
        while remaining:
            ready = sorted(key for key, migration in remaining.items()
                           if not any(tuple(dep) in remaining for dep in migration.dependencies))
            if not ready:
                raise CommandError("Generated migrations contain a dependency cycle.")
            for key in ready:
                ordered.append(remaining.pop(key))

        shared = Migration("shared", "bsmain")
        shared.dependencies = [previous, *sorted(dependencies - {previous})]
        shared.operations = [operation if migration.app_label == "bsmain" else ForApp(migration.app_label, operation)
                             for migration in ordered for operation in migration.operations]
        number = max(int(key[1].split("_")[0]) for key in loader.graph.leaf_nodes("bsmain")) + 1
        shared.name = f"{number:04d}_{self.migration_name or shared.suggest_name()}"
        other_changes = {app: migrations for app, migrations in changes.items() if app not in main_apps}
        super().write_migration_files({**other_changes, "bsmain": [shared]})
        if not self.dry_run:
            # Django's writer alphabetizes dependencies; keep the execution order first.
            path = Path(MigrationWriter(shared).path)
            source = path.read_text()
            start = source.index("    dependencies = [")
            end = source.index("    ]", start) + len("    ]")
            lines = []
            for dependency in shared.dependencies:
                if dependency == previous:
                    role = "Topological order"
                elif dependency[0] == "bsmain":
                    role = "App predecessor"
                elif dependency[0] == "__setting__":
                    role = "Swappable user"
                else:
                    role = "External dependency"
                expression = (f"migrations.swappable_dependency(settings.{dependency[1]})"
                              if dependency[0] == "__setting__" else repr(tuple(dependency)))
                lines.append(f"        {expression},  # {role}\n")
            path.write_text(source[:start] + "    dependencies = [\n" + "".join(lines) + "    ]" + source[end:])

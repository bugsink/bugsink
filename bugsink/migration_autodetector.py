from django.conf import settings
from django.db.migrations.autodetector import MigrationAutodetector


class SharedMigrationAutodetector(MigrationAutodetector):
    def arrange_for_graph(self, changes, graph, migration_name=None):
        # A cross-app replacement leaves no graph leaf under the model's own app.
        # These apps still have migration state; keep detecting their changes.
        self.questioner.specified_apps.update(set(changes) & (set(settings.BUGSINK_APPS) - {"snappea"}))
        return super().arrange_for_graph(changes, graph, migration_name)

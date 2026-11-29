from django.db.migrations.operations.base import Operation


class ForApp(Operation):
    """Run a standard operation for its model's app from the shared history."""

    def __init__(self, app_label, operation):
        self.app_label = app_label
        self.operation = operation
        self.atomic = operation.atomic
        self.reversible = operation.reversible
        self.reduces_to_sql = operation.reduces_to_sql
        self.elidable = operation.elidable
        self.category = operation.category

    def state_forwards(self, app_label, state):
        self.operation.state_forwards(self.app_label, state)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        self.operation.database_forwards(self.app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        self.operation.database_backwards(self.app_label, schema_editor, from_state, to_state)

    def describe(self):
        return f"{self.app_label}: {self.operation.describe()}"

    @property
    def migration_name_fragment(self):
        return self.operation.migration_name_fragment

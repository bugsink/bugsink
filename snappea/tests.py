from django.db import connections
from django.test import SimpleTestCase


class QueueDatabaseTestCase(SimpleTestCase):
    databases = {"default", "snappea"}

    def test_queue_and_application_tables_use_separate_databases(self):
        main_tables = set(connections["default"].introspection.table_names())
        queue_tables = set(connections["snappea"].introspection.table_names())
        queue_models = {"snappea_task", "snappea_stat"}
        application_models = {"projects_project", "auth_user"}
        self.assertTrue(queue_models <= queue_tables)
        self.assertFalse(queue_models & main_tables)
        self.assertTrue(application_models <= main_tables)
        self.assertFalse(application_models & queue_tables)

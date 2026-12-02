from textwrap import dedent
import unittest

from check_n_plus_one import Scanner


MODELS = """
from django.db import models
class Project(models.Model):
    pass
"""


def scan(source, depth=2, helpers=""):
    return Scanner({
        "projects/models.py": dedent(MODELS),
        "projects/views.py": dedent(source),
        "projects/helpers.py": dedent(helpers),
    }).scan(depth)


class PerItemQueryTests(unittest.TestCase):
    def test_collection_methods_and_lazy_queryset_construction_are_not_queries(self):
        self.assertEqual([], scan("""
            from .models import Project
            def example(items, settings):
                for item in items:
                    settings.get(item)
                    qs = Project.objects.filter(pk=item)
        """))

    def test_executed_query_depending_on_loop_item_is_reported(self):
        reports = scan("""
            from .models import Project
            def example(ids):
                for project_id in ids:
                    projects = Project.objects.filter(pk=project_id)
                    projects.exists()
        """)
        self.assertEqual(1, len(reports))
        self.assertEqual("projects.models.Project.exists()", reports[0]["queries"][0]["query"])

    def test_follow_imported_helpers_with_a_bounded_depth(self):
        source = """
            from .helpers import check
            def example(ids):
                for project_id in ids:
                    check(project_id)
        """
        helpers = """
            from .models import Project
            def check(project_id):
                return fetch(project_id)
            def fetch(project_id):
                return Project.objects.get(pk=project_id)
        """
        self.assertEqual([], scan(source, depth=1, helpers=helpers))
        reports = scan(source, depth=2, helpers=helpers)
        self.assertEqual(1, len(reports))
        self.assertEqual("projects/helpers.py", reports[0]["queries"][0]["file"])
        self.assertEqual(2, len(reports[0]["queries"][0]["via"]))

    def test_materializing_a_queryset_does_not_make_later_len_another_query(self):
        reports = scan("""
            from .models import Project
            def example(groups):
                for ids in groups:
                    projects = list(Project.objects.filter(pk__in=ids))
                    count = len(projects)
        """)
        self.assertEqual(1, len(reports[0]["queries"]))
        self.assertEqual("list(projects.models.Project queryset)", reports[0]["queries"][0]["query"])

    def test_helper_materializes_its_queryset_argument_before_counting(self):
        reports = scan("""
            from .models import Project
            from .helpers import count
            def example(ids):
                for project_id in ids:
                    count(Project.objects.all(), project_id)
        """, helpers="""
            def count(projects, project_id):
                projects = list(projects.filter(pk=project_id))
                return len(projects)
        """)
        self.assertEqual(1, len(reports[0]["queries"]))

    def test_default_does_not_report_queries_unrelated_to_the_loop_item(self):
        self.assertEqual([], scan("""
            from .models import Project
            def example(items):
                for item in items:
                    Project.objects.get(pk=1)
        """))

    def test_existing_explicit_exception_covers_the_loop(self):
        self.assertEqual([], scan("""
            from .models import Project
            def example(ids):
                with ignore_query_checks():
                    for project_id in ids:
                        Project.objects.get(pk=project_id)
        """))

    def test_batch_scope_does_not_hide_per_item_queries_within_it(self):
        reports = scan("""
            from .models import Project
            def example(batches):
                for batch in batches:
                    with count_query_locations('batch'):
                        for project_id in batch:
                            Project.objects.get(pk=project_id)
        """)
        self.assertEqual(1, len(reports))

    def test_queries_in_independently_checked_batch_helpers_are_not_added_together(self):
        self.assertEqual([], scan("""
            from .models import Project
            @count_query_locations('batch')
            def batch(ids):
                return list(Project.objects.filter(pk__in=ids))
            def example(groups):
                for ids in groups:
                    batch(ids)
        """))

    def test_comprehension_body_repeats_but_its_initial_query_does_not(self):
        self.assertEqual([], scan("""
            from .models import Project
            def example():
                return [p.pk for p in Project.objects.all()]
        """))
        reports = scan("""
            from .models import Project
            def example(ids):
                return [Project.objects.get(pk=project_id) for project_id in ids]
        """)
        self.assertEqual(1, len(reports))

    def test_inner_queryset_iteration_is_a_query_per_outer_item(self):
        reports = scan("""
            from .models import Project
            def example(groups):
                for ids in groups:
                    for project in Project.objects.filter(pk__in=ids):
                        print(project.pk)
        """)
        self.assertEqual(1, len(reports))
        self.assertEqual("iterate projects.models.Project queryset", reports[0]["queries"][0]["query"])


if __name__ == "__main__":
    unittest.main()

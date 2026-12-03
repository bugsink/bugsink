import textwrap
import unittest

from check_transaction_boundaries import scan


class TransactionBoundaryTest(unittest.TestCase):
    def saves(self, source):
        source = textwrap.dedent(source)
        lines = source.splitlines()
        return [lines[line - 1].strip() for line, origin, function in scan(source)]

    def test_patch_refetches_the_bound_instance_before_saving(self):
        source = '''\
            def partial_update(self, request, messaging_service):
                serializer = self.get_serializer(messaging_service, data=request.data, partial=True)
                serializer.is_valid(raise_exception=True)
                with immediate_atomic():
                    serializer.save()
        '''
        self.assertEqual(self.saves(source), ['serializer.save()'])
        fixed = source.replace('serializer.save()', '''serializer.instance = get_object_or_404(
                        self.get_queryset(), pk=messaging_service.pk)
                    serializer.save()''')
        self.assertEqual(self.saves(fixed), [])

    def test_model_read_before_lock_and_refresh_inside_lock(self):
        source = '''\
            def update(pk):
                project = Project.objects.get(pk=pk)
                with immediate_atomic():
                    project.name = "new name"
                    project.save(update_fields=["name"])
        '''
        self.assertEqual(self.saves(source), ['project.save(update_fields=["name"])'])
        fixed = source.replace('project.name =', 'project.refresh_from_db()\n                    project.name =')
        self.assertEqual(self.saves(fixed), [])

    def test_conditional_refetch_does_not_make_every_path_safe(self):
        source = '''\
            def update(pk, condition):
                project = Project.objects.get(pk=pk)
                with immediate_atomic():
                    if condition:
                        project.refresh_from_db()
                    project.save()
        '''
        self.assertEqual(self.saves(source), ['project.save()'])
        short_circuit = source.replace('if condition:\n                        project.refresh_from_db()',
                                       'condition and project.refresh_from_db()')
        self.assertEqual(self.saves(short_circuit), ['project.save()'])

    def test_binding_a_form_inside_lock_does_not_refresh_its_instance(self):
        self.assertEqual(self.saves('''\
            def update(pk, data):
                project = get_object_or_404(Project, pk=pk)
                with immediate_atomic():
                    form = ProjectForm(data, instance=project)
                    form.save()
        '''), ['form.save()'])

    def test_new_objects_and_objects_read_under_the_lock(self):
        self.assertEqual(self.saves('''\
            def update(self, pk, data):
                new_project = Project(name="new")
                serializer = self.get_serializer(data=data)
                with immediate_atomic():
                    project = Project.objects.get(pk=pk)
                    project.save()
                    new_project.save()
                    serializer.save()
        '''), [])

    def test_read_in_a_previous_write_transaction_is_still_old(self):
        self.assertEqual(self.saves('''\
            def update(pk):
                with immediate_atomic():
                    project = Project.objects.get(pk=pk)
                with immediate_atomic():
                    project.save()
        '''), ['project.save()'])

    def test_commit_false_does_not_write(self):
        self.assertEqual(self.saves('''\
            def update(project, data):
                form = ProjectForm(data, instance=project)
                with immediate_atomic():
                    unsaved = form.save(commit=False)
        '''), [])

    def test_deferred_function_body_is_not_executed_inside_the_lock(self):
        self.assertEqual(self.saves('''\
            def update(pk):
                project = Project.objects.get(pk=pk)
                with immediate_atomic():
                    callback = lambda: project.save()
        '''), [])


if __name__ == "__main__":
    unittest.main()

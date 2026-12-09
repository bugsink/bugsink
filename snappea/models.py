import os

from django.db import models
from django.utils._os import safe_join
from bugsink.transaction import durable_atomic
from bsmain.utils import b108_makedirs

from .settings import get_settings
from . import thread_uuid


class Task(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    task_name = models.CharField(max_length=255)
    args = models.TextField(null=False, default='[]')
    kwargs = models.TextField(null=False, default='{}')

    def __str__(self):
        return self.task_name

    class Meta:
        indexes = [
            models.Index(fields=['created_at']),
        ]


class Stat(models.Model):
    timestamp = models.DateTimeField(null=False)
    task_name = models.CharField(max_length=255)
    task_count = models.PositiveIntegerField(null=True)  # null signifies "too much to count quickly"
    done = models.PositiveIntegerField(null=False)
    errors = models.PositiveIntegerField(null=False)
    wall_time = models.FloatField(null=False)
    wait_time = models.FloatField(null=False)
    write_time = models.FloatField(null=False)
    max_wall_time = models.FloatField(null=False)
    max_wait_time = models.FloatField(null=False)
    max_write_time = models.FloatField(null=False)

    class Meta:
        unique_together = (
            ('timestamp', 'task_name'),  # in this order, for efficient deletions
        )

    def __str__(self):
        return f"{self.timestamp.isoformat()[:16]} - {self.task_name}"


def queue_is_full():
    settings = get_settings()
    if settings.QUEUE_SIZE is None or settings.TASK_ALWAYS_EAGER:
        return False

    # Use two queries here. SQLite scans the whole table for a combined MIN(id), MAX(id), but first() and last()
    # each read one end of the primary-key index. The transaction makes sure both see the same set of tasks.
    # If a task between those two IDs has already been removed, the span still counts it. We may return 429
    # a little early in that case.
    with durable_atomic(using="snappea"):
        ids = Task.objects.order_by("id").values_list("id", flat=True)
        lowest = ids.first()
        span = 0 if lowest is None else ids.last() - lowest + 1
        return span >= settings.QUEUE_SIZE


def wakeup_server():
    wakeup_file = safe_join(get_settings().WAKEUP_CALLS_DIR, thread_uuid)

    b108_makedirs(get_settings().WAKEUP_CALLS_DIR)

    if not os.path.exists(wakeup_file):
        with open(wakeup_file, "w"):
            pass

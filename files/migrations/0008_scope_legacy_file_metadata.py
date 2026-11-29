import json
import logging
from time import monotonic
from uuid import UUID

from django.db import migrations

from bugsink.transaction import immediate_atomic
from events.storage_registry import get_storage


EVENT_BATCH_SIZE = 25
METADATA_BATCH_SIZE = 100
logger = logging.getLogger("bugsink.migrations")


def referenced_debug_ids(data):
    if not isinstance(data, dict) or not isinstance(data.get("debug_meta"), dict):
        return set()
    images = data["debug_meta"].get("images")
    if not isinstance(images, list):
        return set()

    result = set()
    for image in images:
        if not isinstance(image, dict):
            continue
        try:
            result.add(UUID(image.get("debug_id")))
        except (ValueError, TypeError, AttributeError):
            continue
    return result


class _ScanTimeout(Exception):
    pass


def rescue_legacy_file_metadata(apps, using, *, timeout=30, report=logger.info):
    # References cannot prove ownership, but these projects already have access through the global legacy fallback.
    # Preserve that use before removing the fallback; do not replace explicit project-scoped uploads.
    FileMetadata = apps.get_model("files", "FileMetadata")
    Event = apps.get_model("events", "Event")
    Project = apps.get_model("projects", "Project")
    metadata = FileMetadata.objects.using(using)
    report("Checking for projectless file metadata.")
    legacy_debug_ids = set(metadata.filter(project__isnull=True).values_list("debug_id", flat=True)) - {None}
    if not legacy_debug_ids:
        report("No projectless metadata with a debug ID; skipping event scanning.")
        return True

    report(f"Found {len(legacy_debug_ids)} legacy debug IDs; starting event scanning with a {timeout:g}s timeout.")
    started = monotonic()
    deadline = started + timeout
    last_progress = started
    scanned = copied = skipped = 0

    def check_timeout():
        if monotonic() >= deadline:
            raise _ScanTimeout

    try:
        for project_id in Project.objects.using(using).filter(is_deleted=False).order_by("pk").values_list("pk", flat=True):
            check_timeout()
            report(f"Scanning events for project {project_id}.")
            remaining_debug_ids = legacy_debug_ids.copy()
            # Use the existing (project, event_id) index, without a join or sorting event payloads.
            events = Event.objects.using(using).filter(project_id=project_id).order_by("event_id")
            last_event_id = None
            while remaining_debug_ids:
                check_timeout()
                batch = list((events if last_event_id is None else events.filter(event_id__gt=last_event_id)).values(
                    "pk", "event_id", "data", "storage_backend")[:EVENT_BATCH_SIZE])
                if not batch:
                    report(f"No more events for project {project_id}; moving on.")
                    break
                last_event_id = batch[-1]["event_id"]
                debug_ids = set()
                # Event payloads (including external storage reads) are scanned without holding the write lock.
                for event in batch:
                    check_timeout()
                    scanned += 1
                    try:
                        if event["storage_backend"] is None:
                            data = json.loads(event["data"])
                        else:
                            with get_storage(event["storage_backend"]).open(event["pk"], "r") as f:
                                data = json.load(f)
                    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
                        skipped += 1
                        continue
                    debug_ids.update(referenced_debug_ids(data) & remaining_debug_ids)

                remaining_debug_ids.difference_update(debug_ids)
                if debug_ids:
                    report(f"Copying metadata for {len(debug_ids)} newly referenced debug IDs in project {project_id}.")
                debug_ids = list(debug_ids)
                for offset in range(0, len(debug_ids), METADATA_BATCH_SIZE):
                    check_timeout()
                    ids = debug_ids[offset:offset + METADATA_BATCH_SIZE]
                    with immediate_atomic(using=using):
                        existing = set(metadata.filter(project_id=project_id, debug_id__in=ids).values_list(
                            "debug_id", "file_type"))
                        new_metadata = []
                        for legacy in metadata.filter(project__isnull=True, debug_id__in=ids).order_by("pk"):
                            key = (legacy.debug_id, legacy.file_type)
                            if key in existing:
                                continue
                            existing.add(key)
                            new_metadata.append(FileMetadata(
                                project_id=project_id, debug_id=legacy.debug_id, file_type=legacy.file_type,
                                file_id=legacy.file_id, data=legacy.data))
                        metadata.bulk_create(new_metadata)
                    copied += len(new_metadata)

                now = monotonic()
                if now - last_progress >= 5:
                    report(f"Scanned {scanned} events and copied {copied} metadata rows in {now - started:.3f}s.")
                    last_progress = now
            else:
                report(f"All legacy debug IDs handled for project {project_id}; skipping its remaining events.")
    except _ScanTimeout:
        report(
            f"Event scanning timed out after {monotonic() - started:.3f}s (limit {timeout:g}s): "
            f"scanned {scanned} events, copied {copied} metadata rows, skipped {skipped} missing or invalid payloads.")
        report(
            "Unrescued projectless metadata will be deleted by files migration 0009. "
            "For a longer rescue, run bugsink-manage scope_legacy_file_metadata --timeout SECONDS before migrate.")
        return False

    report(
        f"Finished event scanning in {monotonic() - started:.3f}s: "
        f"scanned {scanned} events, copied {copied} metadata rows, skipped {skipped} missing or invalid payloads.")
    return True


def scope_legacy_file_metadata(apps, schema_editor):
    rescue_legacy_file_metadata(apps, schema_editor.connection.alias)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("files", "0007_chunk_storage_backend"),
        ("events", "0030_backfill_event_counts_per_hour"),
    ]

    operations = [
        migrations.RunPython(scope_legacy_file_metadata, migrations.RunPython.noop),
    ]

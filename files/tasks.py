import re
import logging
import tempfile
from datetime import timedelta
from zipfile import ZipFile
import json
from uuid import UUID
from hashlib import sha1
from os.path import basename
from django.utils import timezone
from django.db.models import Count, Sum, Q

from projects.models import Project

from compat.timestamp import parse_timestamp
from snappea.decorators import shared_task
from sentry.assemble import ChunkFileState
from sentry_sdk_extensions import capture_or_log_exception

from bugsink.transaction import immediate_atomic, delay_on_commit
from bugsink.query_checks import count_query_locations
from bugsink.app_settings import get_settings
from bugsink.moreiterutils import batched
from bugsink.streams import copy_stream_limited, MaxLengthExceeded
from bugsink.timed_sqlite_backend.base import allow_long_running_queries

from .models import (
    ASSEMBLY_ERROR_MAX_AGE,
    ArtifactBundleAssembly,
    Chunk,
    DifAssembly,
    File,
    FileMetadata,
    write_fileobj_to_storage,
    write_to_storage,
)
from .minidump import extract_dif_kind
from .storage_registry import get_write_storage
from .zip import open_zip_entry

logger = logging.getLogger("bugsink.api")


# budget is not yet tuned; reasons for high values: we're dealing with "leaves in the model-dep-tree here"; reasons for
# low values: deletion of files might just be expensive.
VACUUM_FILES_BATCH_SIZE = 50

# At roughly 200-500 bytes per file (reasonable enough for paths), 50 MiB accommodates about 100,000-250,000 files,
# which "should be enough" for non-pathalogical use-cases.
MAX_MANIFEST_SIZE = 50 * 1024 * 1024

FILE_BULK_BATCH_SIZE = 64
FILE_BULK_MAX_BYTES = 16 * 1024 * 1024


# "In the wild", we have run into non-unique debug IDs (one in code, one in comment-at-bottom). This regex matches a
# known pattern for "one in code", such that we can at least warn if it's not the same at the actually reported one.
# See #157
IN_CODE_DEBUG_ID_REGEX = re.compile(
    rb'e\._sentryDebugIds\[.*?\]\s*=\s*["\']([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})["\']'
)
DEBUG_ID_SCAN_TAIL_SIZE = 64 * 1024


def create_chunk(checksum, data):
    # a snug fit around the only DB-writing thing we do here to ensure minimal blocking
    with immediate_atomic():
        write_storage = get_write_storage("chunk")
        chunk, created = Chunk.objects.defer("data").get_or_create(
            checksum=checksum,
            defaults={
                "size": len(data),
                "data": b"" if write_storage is not None else data,
                "storage_backend": None if write_storage is None else write_storage.name,
            })

        if created and write_storage is not None:
            # Keep the write inside immediate_atomic so other requests cannot see an incomplete chunk.
            write_to_storage("chunk", checksum, data)

    return chunk, created


def create_file_from_local_file(checksum, filename, size, local_file):
    with immediate_atomic(only_if_needed=True):
        write_storage = get_write_storage("file")
        file, created = File.objects.defer("data").get_or_create(
            checksum=checksum,
            defaults={
                "size": size,
                "data": b"" if write_storage is not None else local_file.read,
                "filename": filename,
                "storage_backend": None if write_storage is None else write_storage.name,
            })

        if created and write_storage is not None:
            # Keep write_fileobj_to_storage inside immediate_atomic so other requests cannot see the File row
            # until all its contents have been written.
            local_file.seek(0)
            write_fileobj_to_storage("file", checksum, local_file)

    return file, created


def create_files_from_local_files(local_files):
    write_storage = get_write_storage("file")
    max_bytes = FILE_BULK_MAX_BYTES if write_storage is None else None
    files_by_checksum = {}
    with immediate_atomic(only_if_needed=True):
        for batch in local_file_batches(local_files, max_bytes):
            files_by_checksum.update(_create_files_from_local_files(batch, write_storage))
    return files_by_checksum


# Each bounded file batch is checked separately, including any per-file queries inside it.
@count_query_locations("create_files_from_local_files batch")
def _create_files_from_local_files(local_files, write_storage):
    checksums = {checksum for checksum, filename, size, local_path in local_files}
    files_by_checksum = File.objects.only("id", "checksum").in_bulk(checksums, field_name="checksum")
    if files_by_checksum:
        File.objects.filter(checksum__in=files_by_checksum).update(accessed_at=timezone.now())
    new_files_by_checksum = {}
    for checksum, filename, size, local_path in local_files:
        if checksum in files_by_checksum or checksum in new_files_by_checksum:
            continue
        with open(local_path, "rb") as local_file:
            if write_storage is not None:
                write_fileobj_to_storage("file", checksum, local_file)
            new_files_by_checksum[checksum] = File(
                checksum=checksum,
                filename=filename,
                size=size,
                data=local_file.read() if write_storage is None else b"",
                storage_backend=None if write_storage is None else write_storage.name,
            )
    File.objects.bulk_create(new_files_by_checksum.values())
    files_by_checksum.update(
        File.objects.only("id", "checksum").in_bulk(new_files_by_checksum, field_name="checksum"))

    return files_by_checksum


def local_file_batches(local_files, max_bytes):
    # Create batches bounded by file count (avoid oversized queries) and total file size
    # (DB-backed contents only, avoiding memory growth from loading too many files together).
    batch = []
    batch_bytes = 0
    for checksum, filename, size, local_path in local_files:
        full = len(batch) >= FILE_BULK_BATCH_SIZE
        too_large = max_bytes is not None and batch_bytes + size > max_bytes
        if batch and (full or too_large):
            yield batch
            batch = []
            batch_bytes = 0
        batch.append((checksum, filename, size, local_path))
        batch_bytes += size
    if batch:
        yield batch


@shared_task
def assemble_dif(assembly_id, chunk_checksums, filename):
    assemblies = DifAssembly.objects.filter(
        pk=assembly_id, state=ChunkFileState.ASSEMBLING, project__is_deleted=False)
    assembly = assemblies.first()
    if assembly is None:
        return  # The upload has been cleaned up, or its project has been deleted.

    try:
        # These calls sit outside the immediate_atomic block below so joining chunks and parsing debug
        # information don't hold the write lock. assemble_file uses its own transaction to store the result.
        file, _ = assemble_file(assembly.checksum, chunk_checksums, filename)
        dif_kind = extract_dif_kind(file.get_raw_data())

        with immediate_atomic():
            if not assemblies.exists():
                return
            File.objects.filter(pk=file.pk).update(accessed_at=timezone.now())
            FileMetadata.objects.get_or_create(
                project_id=assembly.project_id,
                debug_id=assembly.debug_id,
                file_type=dif_kind,  # NOTE: symbolic's kind goes into file_type...
                defaults={
                    "file": file,
                    "data": "{}",  # this is the "catch all" field but I don't think we have anything in this case.
                },
            )
            assemblies.update(state=ChunkFileState.OK, file=file)
    except Exception as e:
        with immediate_atomic():
            assemblies.update(
                state=ChunkFileState.ERROR,
                error_at=timezone.now(),
                detail="Could not assemble this debug file. Check the server logs for details.",
            )
        capture_or_log_exception(e, logger)


def read_limited_bytes(input_stream, max_bytes, reason):
    with tempfile.SpooledTemporaryFile(max_size=max_bytes + 1) as output_stream:
        bytes_read = copy_stream_limited(
            input_stream,
            output_stream,
            max_bytes=max_bytes,
            reason=reason,
        )
        output_stream.seek(0)
        return output_stream.read(), bytes_read


def extract_zip_entry_to_file(bundle_zip, entry_name, local_file, max_bytes, reason):
    # usedforsecurity=false: sha1 is not used cryptographically, it's part of the protocol, so we use it as is.
    checksum = sha1(usedforsecurity=False)

    with open_zip_entry(bundle_zip, entry_name) as input_stream:
        size = copy_stream_limited(
            input_stream,
            local_file,
            max_bytes=max_bytes,
            reason=reason,
            digest=checksum,
        )

    return checksum.hexdigest(), size


def find_in_code_debug_ids(local_file):
    matches = set()
    tail = b""

    local_file.seek(0)
    while True:
        chunk = local_file.read(64 * 1024)
        if not chunk:
            break

        haystack = tail + chunk
        if len(haystack) > DEBUG_ID_SCAN_TAIL_SIZE:
            cutoff = len(haystack) - DEBUG_ID_SCAN_TAIL_SIZE
            scan_bytes = haystack[:cutoff]
            tail = haystack[cutoff:]
        else:
            scan_bytes = b""
            tail = haystack

        matches.update(match.decode("ascii") for match in IN_CODE_DEBUG_ID_REGEX.findall(scan_bytes))

    matches.update(match.decode("ascii") for match in IN_CODE_DEBUG_ID_REGEX.findall(tail))
    return matches


def process_artifact_bundle(bundle_checksum, chunk_checksums, project_ids):
    # NOTE: as it stands we don't store the (optional) extra info of release/dist.

    # NOTE: there's also the concept of an artifact bundle as _tied_ to a release, i.e. without debug_ids. We don't
    # support that, but if we ever were to support it we'd need a separate method/param to distinguish it.

    bundle_file, _ = assemble_file(bundle_checksum, chunk_checksums, filename=f"{bundle_checksum}.zip")

    max_file_size = get_settings().MAX_FILE_SIZE
    max_manifest_size = min(max_file_size, MAX_MANIFEST_SIZE)
    manifest_limit_name = "MAX_FILE_SIZE" if max_file_size <= MAX_MANIFEST_SIZE else "MAX_MANIFEST_SIZE"
    with tempfile.TemporaryDirectory() as tempdir:
        with bundle_file.open_for_read() as f:
            with ZipFile(f) as bundle_zip:
                with open_zip_entry(bundle_zip, "manifest.json") as manifest_stream:
                    manifest_bytes, _ = read_limited_bytes(
                        manifest_stream, max_manifest_size, reason=f"{manifest_limit_name}: {max_manifest_size}")
                manifest = json.loads(manifest_bytes.decode("utf-8"))

                prepared_files = []
                remaining_bytes = max_file_size
                for zip_entry_name, manifest_entry in manifest["files"].items():
                    # delete=False keeps the file after closing so storage can reopen it.
                    # The enclosing TemporaryDirectory deletes it after processing.
                    with tempfile.NamedTemporaryFile(dir=tempdir, delete=False) as local_file:
                        checksum, size = extract_zip_entry_to_file(
                            bundle_zip, zip_entry_name, local_file, remaining_bytes,
                            reason=f"MAX_FILE_SIZE: {max_file_size} (total extracted size)",
                        )
                        remaining_bytes -= size
                        filename = basename(manifest_entry.get("url", zip_entry_name))[:255]
                        debug_id = manifest_entry.get("headers", {}).get("debug-id", None)
                        file_type = manifest_entry.get("type", None)

                        # the in-code regexes show up in the _minified_ source only (the sourcemap's original source
                        # code will not have been "polluted" with it yet, since it's the original).
                        if debug_id is not None and file_type == "minified_source":
                            mismatches = find_in_code_debug_ids(local_file) - {debug_id}
                            if mismatches:
                                logger.warning(
                                    (
                                        "Uploaded file %s contains multiple Debug IDs. "
                                        "Uploaded as %s, but also found: %s."
                                    ),
                                    filename,
                                    debug_id,
                                    ", ".join(sorted(mismatches)),
                                )

                        prepared_files.append((checksum, filename, size, local_file.name, manifest_entry))

                with immediate_atomic():
                    # Projects can be deleted while the ZIP is being unpacked.
                    project_ids = list(Project.objects.filter(
                        pk__in=project_ids, is_deleted=False).values_list("id", flat=True))
                    if project_ids:
                        files_by_checksum = create_files_from_local_files([
                            (checksum, filename, size, local_path)
                            for checksum, filename, size, local_path, manifest_entry in prepared_files
                        ])

                        metadata = []
                        for checksum, filename, size, local_path, manifest_entry in prepared_files:
                            debug_id = manifest_entry.get("headers", {}).get("debug-id", None)
                            file_type = manifest_entry.get("type", None)
                            if debug_id is None or file_type is None:
                                because = (
                                    "it has neither Debug ID nor file-type"
                                    if debug_id is None and file_type is None else
                                    "it has no Debug ID" if debug_id is None else "it has no file-type")

                                logger.warning(
                                    "Uploaded file %s will be ignored by Bugsink because %s.",
                                    filename,
                                    because,
                                )

                                continue

                            # Django's ignore_conflicts=True uses INSERT IGNORE on MySQL, which can truncate
                            # an overlong file_type instead of rejecting it.
                            if len(str(file_type)) > FileMetadata._meta.get_field("file_type").max_length:
                                raise ValueError("Artifact file type is too long")

                            debug_id = str(UUID(debug_id))
                            for project_id in project_ids:
                                metadata.append(FileMetadata(
                                    project_id=project_id,
                                    debug_id=debug_id,
                                    file_type=file_type,
                                    file=files_by_checksum[checksum],
                                    data=json.dumps(manifest_entry),
                                ))

                        # Note (2026-11-24): existing mappings win, otherwise the first in the bundle wins.
                        # This preserves the previous get_or_create behavior; that policy was not reconsidered here.
                        for batch in batched(metadata, FILE_BULK_BATCH_SIZE):
                            FileMetadata.objects.bulk_create(batch, ignore_conflicts=True)

    with immediate_atomic():
        if not get_settings().KEEP_ARTIFACT_BUNDLES:
            # delete the bundle file after processing, since we don't need it anymore.
            bundle_file.delete()


@shared_task
def assemble_artifact_bundle(bundle_checksum, chunk_checksums, project_ids):
    assemblies_to_start = ArtifactBundleAssembly.objects.filter(
        checksum=bundle_checksum,
        project_id__in=project_ids,
        state=ChunkFileState.CREATED,
        project__is_deleted=False,
    )
    with immediate_atomic():
        assembly_ids_and_project_ids = list(assemblies_to_start.values_list("id", "project_id"))
        if not assembly_ids_and_project_ids:
            return  # The upload has been processed or cleaned up, or all its projects have been deleted.

        assembly_ids, active_project_ids = zip(*assembly_ids_and_project_ids)
        assemblies = ArtifactBundleAssembly.objects.filter(id__in=assembly_ids, project__is_deleted=False)
        assemblies.update(state=ChunkFileState.ASSEMBLING)

    try:
        process_artifact_bundle(bundle_checksum, chunk_checksums, active_project_ids)
    except (AssembledFileTooLarge, MaxLengthExceeded) as e:
        with immediate_atomic():
            assemblies.update(state=ChunkFileState.ERROR, error_at=timezone.now(), detail=str(e))
    except Exception as e:
        with immediate_atomic():
            assemblies.update(
                state=ChunkFileState.ERROR,
                error_at=timezone.now(),
                detail="Could not assemble this artifact bundle. Check the server logs for details.",
            )
        capture_or_log_exception(e, logger)
    else:
        with immediate_atomic():
            assemblies.update(state=ChunkFileState.OK)


class AssembledFileTooLarge(ValueError):
    pass


def assemble_file(checksum, chunk_checksums, filename):
    """Assembles a file from chunks"""

    # NOTE: unimplemented checks/tricks
    # * explicit check chunk availability

    try:
        return File.objects.get(checksum=checksum), False
    except File.DoesNotExist:
        pass  # i.e. continue below

    chunks = Chunk.objects.filter(checksum__in=chunk_checksums)
    max_file_size = get_settings().MAX_FILE_SIZE
    # Read only sizes before checking the limit, so even an oversized request cannot load all its chunk data.
    chunk_sizes = dict(chunks.values_list("checksum", "size"))

    # The below fails when any chunk is missing but this "can't happen" because our endpoints does the check and also
    # a renewal to avoid vacuuming. i.e. it only happens if our worker is late by 24h.
    # Sum over the requested list so repeated chunks count each time they appear in the assembled file.
    if sum(chunk_sizes[checksum] for checksum in chunk_checksums) > max_file_size:
        raise AssembledFileTooLarge("Assembled file exceeds MAX_FILE_SIZE")

    chunks_dicts = {chunk.checksum: chunk for chunk in chunks}
    chunks_in_order = [chunks_dicts[checksum] for checksum in chunk_checksums]

    with tempfile.TemporaryDirectory() as tempdir:
        with tempfile.TemporaryFile(dir=tempdir) as local_file:
            # usedforsecurity=false: sha1 is not used cryptographically, and it's part of the protocol, so we use it
            # as is.
            checksum_state = sha1(usedforsecurity=False)
            size = 0

            for chunk in chunks_in_order:
                chunk_data = chunk.get_raw_data()
                next_size = size + len(chunk_data)
                if next_size > max_file_size:
                    raise AssembledFileTooLarge("Assembled file exceeds MAX_FILE_SIZE")

                local_file.write(chunk_data)
                checksum_state.update(chunk_data)
                size = next_size

            if checksum_state.hexdigest() != checksum:
                raise Exception("checksum mismatch")

            local_file.seek(0)
            file, created = create_file_from_local_file(checksum, filename, size, local_file)

            return file, created


@shared_task
def record_file_accesses(metadata_ids, accessed_at):
    # implemented as a task to get around the fact that file-access happens in an otherwise read-only view (and the fact
    # that the access happened is a write to the DB).

    # a few thoughts on the context of "doing this as a task": [1] the expected througput is relatively low (UI) so the
    # task overhead should be OK [2] it's not "absolutely criticial" to always record this (99% is enough) and [3] it's
    # not related to the reading transaction _at all_ (all we need to record is the fact that it happened.
    #
    # thought on instead pulling it to the top of the UI's view: code-wise, it's annoying but doable (annoying b/c
    # 'for_request_method' won't work anymore). But this would still make this key UI view depend on the write lock
    # which is such a shame for responsiveness so we'll stick with task-based.

    with immediate_atomic():
        parsed_accessed_at = parse_timestamp(accessed_at)

        # note: filtering on IDs comes with "robust for deletions" out-of-the-box (and: 2 queries only)
        file_ids = FileMetadata.objects.filter(id__in=metadata_ids).values_list("file_id", flat=True)
        File.objects.filter(id__in=file_ids).update(accessed_at=parsed_accessed_at)


def _get_file_totals():
    # the query below is known to be >5s in practice; rather than spending lots of time optimizing something that runs
    # sparsely and async anyway, we just throw in allow_long_running_queries()
    #
    # NOTE: allow_long_running_queries() mutates global state (it's not a context manager) but we're still OK in
    # practice: for commands polluting a one-off is fine; in snappea we rely on the fact that the global state is
    # mutated per-thread and snappea creates a worker-thread for actual work first.
    allow_long_running_queries()
    totals = File.objects.aggregate(total_count=Count("id"), total_bytes=Sum("size"))
    return totals["total_count"] or 0, totals["total_bytes"] or 0


def _caps_exceeded(total_count, total_bytes, max_file_count, max_file_bytes):
    return (
        (max_file_count is not None and total_count > max_file_count)
        or (max_file_bytes is not None and total_bytes > max_file_bytes)
    )


@shared_task
def vacuum_files(chunk_max_days=1, file_max_days=90, max_file_count=None, max_file_bytes=None):
    has_more_work, _num_deleted = vacuum_files_batch(
        chunk_max_days=chunk_max_days,
        file_max_days=file_max_days,
        max_file_count=max_file_count,
        max_file_bytes=max_file_bytes,
    )
    if has_more_work:
        # possibly more to delete, so we re-schedule the task
        delay_on_commit(
            vacuum_files,
            chunk_max_days=chunk_max_days,
            file_max_days=file_max_days,
            max_file_count=max_file_count,
            max_file_bytes=max_file_bytes,
        )


def vacuum_files_sync(chunk_max_days=1, file_max_days=90, max_file_count=None, max_file_bytes=None, log_progress=None):
    if log_progress is None:
        log_progress = lambda _message: None

    while True:
        has_more_work, num_deleted = vacuum_files_batch(
            chunk_max_days=chunk_max_days,
            file_max_days=file_max_days,
            max_file_count=max_file_count,
            max_file_bytes=max_file_bytes,
        )
        log_progress(f"  Deleted {num_deleted} chunks/files/upload statuses.")

        if not has_more_work:
            return


@count_query_locations("vacuum_files_batch")
def vacuum_files_batch(chunk_max_days=1, file_max_days=90, max_file_count=None, max_file_bytes=None):
    # returns True when there may be more work to do.
    with immediate_atomic():
        now = timezone.now()
        num_deleted = 0
        chunk_cutoff = now - timedelta(days=chunk_max_days)
        file_cutoff = now - timedelta(days=file_max_days)
        error_cutoff = now - ASSEMBLY_ERROR_MAX_AGE

        # The upload endpoints also expire errors so retries don't have to wait for vacuum.
        for assembly_model in (DifAssembly, ArtifactBundleAssembly):
            assembly_ids = list(
                assembly_model.objects.filter(
                    Q(state=ChunkFileState.ERROR, error_at__lt=error_cutoff)
                    | (~Q(state=ChunkFileState.ERROR) & Q(created_at__lt=chunk_cutoff)))
                .values_list("id", flat=True)[:VACUUM_FILES_BATCH_SIZE - num_deleted]
            )
            assembly_model.objects.filter(id__in=assembly_ids).delete()
            num_deleted += len(assembly_ids)

            if num_deleted == VACUUM_FILES_BATCH_SIZE:
                return True, num_deleted

        while num_deleted < VACUUM_FILES_BATCH_SIZE:
            ids = list(
                Chunk.objects
                .filter(created_at__lt=chunk_cutoff)[:VACUUM_FILES_BATCH_SIZE - num_deleted]
                .values_list("id", flat=True)
            )

            if not ids:
                break

            Chunk.objects.filter(id__in=ids).delete()
            num_deleted += len(ids)

        if num_deleted == VACUUM_FILES_BATCH_SIZE:
            # possibly more chunk work to do (batch size limit hit), so we return True
            return True, num_deleted

        remaining_batch_budget = VACUUM_FILES_BATCH_SIZE - num_deleted

        total_count, total_bytes = None, None  # init with "something" (only fetched if needed, potentially expensive)
        if max_file_count is not None or max_file_bytes is not None:
            # the below expensive is done for each batch (i.e. quadratic runtime) but given where immediate_atomic sits
            # it's not worth it to try to be smarter about it (you'd have to pass counts around but those counts would
            # escape their atomic contexts i.e. be non-thread-safe)
            total_count, total_bytes = _get_file_totals()

        files_to_delete = []

        candidates = list(
            File.objects
            .order_by("accessed_at", "id")
            .values_list("id", "checksum", "storage_backend", "size", "accessed_at")[:remaining_batch_budget]
        )

        for file_id, checksum, storage_backend, file_size, accessed_at in candidates:
            if accessed_at >= file_cutoff and not _caps_exceeded(
                total_count, total_bytes, max_file_count, max_file_bytes):
                # we can stop only if the file is both "young enough" and we're under caps (i.e. not exceeded)
                break

            files_to_delete.append((file_id, checksum, storage_backend))
            if total_count is not None:
                total_count -= 1
                total_bytes -= file_size

            remaining_batch_budget -= 1
            if remaining_batch_budget == 0:
                break

        if files_to_delete:
            # Distinguish between DB-backed and object-storage-backed File rows.
            #
            # DB-backed rows are dangerous case memory-wise, and trivial cleanup-wise, i.e. File.objects.filter(..)
            # eats up insane memory so must be avoided; but deletion is simpler because we don't need storage
            # cleanup.
            db_backed_ids = [
                file_id for file_id, _checksum, storage_backend in files_to_delete
                if storage_backend is None
            ]

            if db_backed_ids:
                DifAssembly.objects.filter(file_id__in=db_backed_ids)._raw_delete(DifAssembly.objects.db)
                FileMetadata.objects.filter(file_id__in=db_backed_ids)._raw_delete(FileMetadata.objects.db)
                File.objects.filter(id__in=db_backed_ids)._raw_delete(File.objects.db)

            # Object-storage-backed rows can just be loaded in-memory (don't have .data) and must trigger the
            # cleanup path (i.e. use regular .delete())
            stored_ids = [
                file_id for file_id, _checksum, storage_backend in files_to_delete
                if storage_backend is not None
            ]
            if stored_ids:
                File.objects.filter(id__in=stored_ids).delete()

            num_deleted += len(files_to_delete)

        # If we've exhausted the batch budget, we return True to indicate that there _may be_ more work to do.
        return remaining_batch_budget == 0, num_deleted

from collections import defaultdict
from contextlib import contextmanager
import zipfile

import symalot

from bugsink.streams import MaxDataReader, MaxLengthExceeded
from bugsink.query_checks import count_query_locations
from .models import File, get_file_metadata_for_debug_ids, get_file_metadata_for_types
from .zip import open_zip_entry


DEBUG_FILE_BATCH_SIZE = 64
DEBUG_FILE_BATCH_MAX_BYTES = 16 * 1024 * 1024


def get_native_debug_files(project, debug_ids):
    by_type = {"dbg": {}, "exe": {}, "lib": {}}
    for metadata in get_file_metadata_for_types(project, debug_ids, by_type, defer_file_data=True):
        by_type[metadata.file_type][metadata.debug_id] = metadata
    return by_type


def _debug_file_batches(metadata):
    batch = []
    batch_bytes = 0
    for item in metadata.values():
        size = item.file.size if item.file.storage_backend is None else 0
        if batch and (len(batch) >= DEBUG_FILE_BATCH_SIZE or batch_bytes + size > DEBUG_FILE_BATCH_MAX_BYTES):
            yield batch
            batch = []
            batch_bytes = 0
        batch.append(item)
        batch_bytes += size
    if batch:
        yield batch


@contextmanager
def _loaded_debug_file_batch(batch):
    # As with artifact uploads, bound both the file count and DB contents; an oversized file gets its own batch.
    with count_query_locations("debug-file batch"):
        files = [item.file for item in batch if item.file.storage_backend is None]
        try:
            if files:
                file_ids = {file.pk for file in files}
                contents = dict(File.objects.filter(pk__in=file_ids).values_list("pk", "data"))
                if file_ids - contents.keys():
                    raise File.DoesNotExist("A debug file was deleted during symbolication")
                for file in files:
                    file.data = contents[file.pk]
                del contents
            yield
        finally:
            # The metadata lookup keeps these models alive. Release this batch's contents before loading the next.
            for file in files:
                file.__dict__.pop("data", None)


def symbolicate_frames_by_debug_id(frames_by_debug_id, project, *, used_metadata_ids=None, prefer_source=False):
    by_type = get_native_debug_files(project, frames_by_debug_id)
    metadata = by_type["lib"] | by_type["exe"] | by_type["dbg"]
    source_frames_by_debug_id = {}
    for batch in _debug_file_batches(metadata):
        with _loaded_debug_file_batch(batch):
            for item in batch:
                if used_metadata_ids is not None:
                    used_metadata_ids.add(item.id)
                frames_by_filename = _symbolicate_frames(
                    item.file, frames_by_debug_id[item.debug_id], prefer_source=prefer_source,
                )
                if frames_by_filename:
                    source_frames_by_debug_id[item.debug_id] = frames_by_filename

    metadata = get_file_metadata_for_debug_ids(project, source_frames_by_debug_id, "src", defer_file_data=True)
    for batch in _debug_file_batches(metadata):
        with _loaded_debug_file_batch(batch):
            for item in batch:
                if used_metadata_ids is not None:
                    used_metadata_ids.add(item.id)
                _add_source_context(item.file, source_frames_by_debug_id[item.debug_id])


def read_source_lines(zf, filename):
    # sourcebundle entries use relative paths like "src/main.c" or so says ChatGPT
    candidates = [n for n in zf.namelist() if n.endswith(filename)]

    if not candidates:
        return []

    with open_zip_entry(zf, candidates[0]) as f:
        try:
            source = MaxDataReader("MAX_SOURCE_CONTEXT_FILE_SIZE", f).read()
        except MaxLengthExceeded:
            # Omit context rather than fail on oversized sources. The default value of the setting
            # "should be enough" for typical source files so it's "not expected to happen" but if it does
            # we want to do it gracefully.
            return []
    return source.decode("utf-8").splitlines()


def extract_source_context(lines, center_line, context=5):
    # Clamp line range to valid indices
    start = max(center_line - context - 1, 0)
    end = min(center_line + context, len(lines))

    pre_context = lines[start:center_line - 1]
    context_line = lines[center_line - 1] if 0 <= center_line - 1 < len(lines) else None
    post_context = lines[center_line:end]

    return pre_context, context_line, post_context


def _symbolicate_frames(file, frames, *, prefer_source):
    dif_bytes = file.get_raw_data()
    frames_by_filename = defaultdict(list)
    locations = symalot.lookup_addresses(dif_bytes, [rel for _, rel in frames])
    for (frame, _), infos in zip(frames, locations, strict=True):
        if infos:
            line_info = infos[0]
            if prefer_source:
                # Cocoa dSYMs can return a source-less entry before the actual source location.
                line_info = next((info for info in infos if info.filename and info.line), line_info)

            frame["function"] = line_info.function_name
            if line_info.filename:
                frame["filename"] = line_info.filename
            frame["lineno"] = line_info.line

            if line_info.filename and line_info.line:
                frames_by_filename[line_info.filename].append(frame)

    return frames_by_filename


def _add_source_context(file, frames_by_filename):
    with file.open_for_read() as f:
        with zipfile.ZipFile(f) as zf:
            for filename, frames in frames_by_filename.items():
                lines = read_source_lines(zf, filename)
                for frame in frames:
                    frame["pre_context"], frame["context_line"], frame["post_context"] = extract_source_context(
                        lines, frame["lineno"])

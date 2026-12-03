from collections import defaultdict
import zipfile

import symalot

from bugsink.streams import MaxDataReader, MaxLengthExceeded
from .models import get_file_metadata_for_debug_ids
from .zip import open_zip_entry


def symbolicate_frames_by_debug_id(frames_by_debug_id, project, *, used_metadata_ids=None, prefer_source=False):
    metadata = get_file_metadata_for_debug_ids(project, frames_by_debug_id, "dbg", defer_file_data=True)
    source_frames_by_debug_id = {}
    for debug_id, frames in frames_by_debug_id.items():
        if debug_id not in metadata:
            continue

        if used_metadata_ids is not None:
            used_metadata_ids.add(metadata[debug_id].id)

        # Memory-critical: reading a deferred file caches its contents on the model. Pop it here so those contents
        # can be released when the helper returns, rather than keeping every debug file loaded.
        frames_by_filename = _symbolicate_frames(metadata.pop(debug_id).file, frames, prefer_source=prefer_source)
        if frames_by_filename:
            source_frames_by_debug_id[debug_id] = frames_by_filename

    metadata = get_file_metadata_for_debug_ids(project, source_frames_by_debug_id, "src", defer_file_data=True)
    for debug_id, frames_by_filename in source_frames_by_debug_id.items():
        if debug_id not in metadata:
            continue

        if used_metadata_ids is not None:
            used_metadata_ids.add(metadata[debug_id].id)

        # Drop this model too, so the full source bundle isn't retained after the helper returns.
        _add_source_context(metadata.pop(debug_id).file, frames_by_filename)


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

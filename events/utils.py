from os.path import basename
from datetime import datetime, timezone
from uuid import UUID
import json
import re
import ecma426
from issues.utils import get_values
from sentry.at_glitchtip_af9a700a8706.utils.safe import get_path

from bugsink.transaction import delay_on_commit
from bugsink.utils import assert_

from compat.timestamp import format_timestamp

from files.models import get_file_metadata_for_debug_ids
from files.tasks import record_file_accesses


# Dijkstra, sourcemaps and Python lists start at 0, but sentry-event frames, editors and our UI (lines/cols) start at 1.
FROM_DISPLAY = -1
TO_DISPLAY = 1

TRACE_ID_RE = re.compile(r"[0-9a-fA-F]{32}")


def get_trace_url(event_data, url_template):
    trace_id = get_path(event_data, "contexts", "trace", "trace_id")
    if not url_template or not isinstance(trace_id, str) or not TRACE_ID_RE.fullmatch(trace_id):
        return None

    # str.replace rather than str.format: templates like Grafana's Explore URLs contain literal braces
    return url_template.replace("{trace_id}", trace_id)


def _thread_title(thread):
    if thread.get("id") is not None and thread.get("name"):
        return f"Thread #{thread['id']}: {thread['name']}"
    if thread.get("name"):
        return f"Thread: {thread['name']}"
    if thread.get("id") is not None:
        return f"Thread #{thread['id']}"
    return "Thread"


def _thread_description(thread):
    parts = []
    if thread.get("crashed") is not None:
        parts.append("errored: %s" % ("yes" if thread["crashed"] else "no"))
    if thread.get("state"):
        parts.append("state: %s" % thread["state"].replace("_", " ").title())
    return ", ".join(parts)


def get_thread_stacktrace_entries(event_data):
    threads = get_values(event_data.get("threads"))
    if not threads:
        return []  # The threads interface is optional.

    entries = []
    first_with_frames = None
    for i, thread in enumerate(threads):
        stacktrace = thread.get("stacktrace") or {}
        if first_with_frames is None and stacktrace.get("frames"):
            first_with_frames = i

        entries.append({
            "stacktrace": stacktrace,

            # thread stacktraces do not have "raise" frame labels / chained exceptions:
            "is_exception_stacktrace": False,

            "thread_title": _thread_title(thread),
            "thread_description": _thread_description(thread),
        })

    if first_with_frames is None:
        return []

    entries.insert(0, entries.pop(first_with_frames))
    return entries


def get_stacktrace_entries(event_data):
    exceptions = get_values(event_data.get("exception"))
    if exceptions:
        return [dict(exception, is_exception_stacktrace=True) for exception in exceptions]

    threads = get_thread_stacktrace_entries(event_data)
    if threads:
        return threads

    stacktrace = event_data.get("stacktrace") or {}
    if not stacktrace.get("frames"):
        return []

    return [{
        "stacktrace": stacktrace,

        # Event-level stacktraces do not have "raise" frame labels / chained exceptions:
        "is_exception_stacktrace": False,
    }]


class IncompleteList(list):
    """A list that indicates how many items were trimmed from the list."""
    def __init__(self, lst, cnt):
        super().__init__(lst)
        self.incomplete = cnt


class IncompleteDict(dict):
    """A dict that indicates how many items were trimmed from the dict."""
    def __init__(self, dct, cnt):
        super().__init__(dct)
        self.incomplete = cnt


def annotate_with_meta(values, meta_values):
    """
    Use the meta_values (values attr of a "_meta" key) to annotate the values, in particular to add information about
    which lists/dicts have been trimmed.

    This depends on an ondocumented API of the Python Sentry SDK; we've just reverse-engineered the format of the
    "_meta" values.

    From the Sentry SDK source code, one could conclude that there are various pieces of info (I've seen "rem", "len",
    "val", and "err" mentioned as keys and "!limit" as a value) but I've not actually been able to get the Sentry SDK
    to emit records with the "!limit" value, and there are no tests for it, so I'm not sure how it's supposed to work.
    For now, I'm basing myself on what I've actually seen in the wild. (Also: I'm less worried about pruning in depth
    than in breadth, because in the case of in-depth pruning the fallback is still to repr() the remaining stuff, so
    you don't end up with silently trimmed data).

    See also:
    https://github.com/getsentry/relay/blob/b3ecbb980c63be542547cf346f433061f69c4bba/relay-protocol/src/meta.rs#L417

    The values are modified in-place.
    """

    for str_i, meta_value in meta_values.items():
        annotate_exception_with_meta(values[int(str_i)], meta_value)


def annotate_exception_with_meta(exception, meta_value):
    frames = exception.get("stacktrace", {}).get("frames", {})
    meta_frames = meta_value.get("stacktrace", {}).get("frames", {})

    for str_i, meta_frame in meta_frames.items():
        annotate_frame_with_meta(frames[int(str_i)], meta_frame)


def annotate_frame_with_meta(frame, meta_frame):
    frame["vars"] = annotate_var_with_meta(frame["vars"], meta_frame["vars"])


def annotate_var_with_meta(var, meta_var):
    """
    'var' is a (potentially trimmed) list or dict, 'meta_var' is a dict describing the trimming.
    """
    assert_(isinstance(var, (list, dict, str)))

    if isinstance(var, list):
        Incomplete = IncompleteList
        at = lambda k: int(k)  # (for some reason the meta_k for list lookups is stored as a string)
        isinvar = lambda k: 0 <= int(k) < len(var)

    elif isinstance(var, dict):
        Incomplete = IncompleteDict
        at = lambda k: k
        isinvar = lambda k: k in var

    else:  # str
        # The case I've seen: var == '[Filtered]' and meta_var == {"": {"rem": [["!config", "s"]]}}
        # but I'm not going to assert on that.
        return var

    for meta_k, meta_v in meta_var.items():
        if meta_k == "":
            # meta_k == "" means the var (dict or list) itself was trimmed, so we add-in the incompleteness info for it
            var = Incomplete(var, meta_v["len"] - len(var))
        elif not isinvar(meta_k):
            pass  # the meta describes something that's not in the actual var; skip it.
        else:
            # recusrse
            var[at(meta_k)] = annotate_var_with_meta(var[at(meta_k)], meta_v)

    return var


def _postgres_fix(memoryview_or_bytes):
    if isinstance(memoryview_or_bytes, memoryview):
        # This is a workaround for the fact that some versions of psycopg return a memoryview instead of bytes;
        # see https://code.djangoproject.com/ticket/27813. This problem will go away "eventually", but here's the fix
        # till then (psycopg>=3.0.17 is OK)
        return bytes(memoryview_or_bytes)
    return memoryview_or_bytes


def get_sources_content(sm_data):
    # Index maps keep their sources in each section's map, not at the top level.
    maps = [sm_data] + [section["map"] for section in sm_data.get("sections", [])]

    result = {}
    for sm in maps:
        for (source_file_name, source_file) in zip(sm.get("sources", []), sm.get("sourcesContent", [])):
            if source_file is not None:
                result[source_file_name] = source_file.splitlines()
    return result


def apply_sourcemaps(event_data, project):
    images = event_data.get("debug_meta", {}).get("images", [])
    if not images:
        return

    debug_id_for_filename = {
        image["code_file"]: str(UUID(image["debug_id"]))
        for image in images
        if "debug_id" in image and "code_file" in image and image["type"] == "sourcemap"
    }

    metadata_obj_lookup = get_file_metadata_for_debug_ids(project, debug_id_for_filename.values(), "source_map")

    metadata_ids = [metadata_obj.id for metadata_obj in metadata_obj_lookup.values()]
    delay_on_commit(record_file_accesses, metadata_ids, format_timestamp(datetime.now(timezone.utc)))

    filenames_with_metas = [
        (filename, metadata_obj_lookup[debug_id])
        for (filename, debug_id) in debug_id_for_filename.items()
        if debug_id in metadata_obj_lookup  # if not: sourcemap not uploaded
        ]

    sourcemap_for_filename = {
        filename: ecma426.loads(_postgres_fix(meta.file.get_raw_data()))
        for (filename, meta) in filenames_with_metas
    }

    source_for_filename = {}
    for filename, meta in filenames_with_metas:
        sm_data = json.loads(_postgres_fix(meta.file.get_raw_data()))
        source_for_filename.update(get_sources_content(sm_data))

    for exception in get_values(event_data.get("exception", {})):
        for frame in exception.get("stacktrace", {}).get("frames", []):
            # code_file is the absolute path of the file, which is the frame's abs_path; filename is a display path.
            # Browser SDKs put the same URL in both, but @sentry/cloudflare reports filename "index.js" for abs_path
            # "/index.js". Match on abs_path first; filename stays as a fallback for events without an abs_path.
            code_file = next(
                (path for path in (frame.get("abs_path"), frame.get("filename")) if path in debug_id_for_filename),
                None)

            if code_file in sourcemap_for_filename:
                if not frame.get("lineno"):
                    continue

                sm = sourcemap_for_filename[code_file]
                generated_line = frame["lineno"] + FROM_DISPLAY
                generated_column = (frame.get("colno") or 1) + FROM_DISPLAY
                try:
                    mapping = sm.lookup_left(generated_line, generated_column)
                except (IndexError, KeyError):
                    # Some source maps simply have no mapping for the generated line/column in the frame.
                    # We skip sourcemap enrichment for that frame and leave the original frame data intact.
                    frame["debug_id"] = str(debug_id_for_filename[code_file])
                    frame["sourcemap_error"] = (
                        f"Error mapping ({generated_line}, {generated_column}) into sourcemap ({frame['debug_id']})"
                    )
                    continue

                if mapping.source in source_for_filename:
                    lines = source_for_filename[mapping.source]

                    frame["pre_context"] = lines[max(0, mapping.original_line - 5):mapping.original_line]
                    frame["context_line"] = lines[mapping.original_line]
                    frame["post_context"] = lines[mapping.original_line + 1:mapping.original_line + 5]
                    frame["lineno"] = mapping.original_line + TO_DISPLAY
                    frame["colno"] = mapping.original_column + TO_DISPLAY
                    frame['filename'] = mapping.source
                    frame['function'] = mapping.name

            elif code_file is not None:
                # The event_data reports that a debug_id is available for this filename, but we don't have it; this
                # could be because the sourcemap was not uploaded. We want to show the debug_id in the stacktrace as
                # a hint to the user that they should upload the sourcemap.
                frame["debug_id"] = str(debug_id_for_filename[code_file])


def get_sourcemap_images(event_data, project):
    # NOTE: butchered copy/paste of apply_sourcemaps; refactoring for DRY is a TODO
    images = event_data.get("debug_meta", {}).get("images", [])
    if not images:
        return []

    debug_id_for_filename = {
        image["code_file"]: str(UUID(image["debug_id"]))
        for image in images
        if "debug_id" in image and "code_file" in image and image["type"] == "sourcemap"
    }

    metadata_obj_lookup = get_file_metadata_for_debug_ids(project, debug_id_for_filename.values(), "source_map")

    return [
        (basename(filename),
         f"{debug_id} " + (" (uploaded)" if debug_id in metadata_obj_lookup else " (not uploaded)"))
        for filename, debug_id in debug_id_for_filename.items()
    ]

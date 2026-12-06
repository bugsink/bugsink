# copied from:
# https://github.com/getsentry/sentry/blob/f0ac91f2ec6b45ad18e5eea6df72c5c72573e964/src/sentry/models/minidump.py#L53
# with (as it stands) minor modifications.

import logging

import symalot

from files.minidump import MinidumpProcessingError, build_cfi_map_from_minidump_bytes, event_threads_for_process_state
from sentry_sdk_extensions import capture_or_log_exception


MINIDUMP_PROCESSING_ERROR = "minidump_processing_failed"
logger = logging.getLogger("bugsink.ingest")


def merge_minidump_event(data, minidump_bytes, project):
    used_metadata_ids = set()
    frame_info_map = build_cfi_map_from_minidump_bytes(
        minidump_bytes, project, used_metadata_ids=used_metadata_ids)
    try:
        process_state = symalot.process_minidump(minidump_bytes, cfi=frame_info_map)
    except ValueError as e:
        # Symalot uses ValueError for unreadable dumps, invalid CFI and runtime setup failures.
        capture_or_log_exception(e, logger)
        raise MinidumpProcessingError(str(e)) from e

    data['level'] = 'fatal' if process_state.crashed else 'info'

    if process_state.timestamp:
        data['timestamp'] = float(process_state.timestamp)

    # Extract as much system information as we can. TODO: We should create
    # a custom context and implement a specific minidump view in the event
    # UI.
    info = process_state.system_info
    context = data.setdefault('contexts', {})
    os = context.setdefault('os', {})
    device = context.setdefault('device', {})
    os['name'] = info.os_name
    os['version'] = info.os_version
    device['arch'] = info.cpu

    threads = event_threads_for_process_state(process_state, project, used_metadata_ids=used_metadata_ids)
    data.setdefault("threads", {})["values"] = threads

    if process_state.requesting_thread is not None:
        crashed_thread = threads[process_state.requesting_thread]

        exception_value = 'Assertion Error: %s' % process_state.assertion if process_state.assertion \
             else 'Fatal Error: %s' % process_state.crash_reason

        exception = {
            'value': exception_value,
            'thread_id': crashed_thread['id'],
            'type': process_state.crash_reason,
            'stacktrace': crashed_thread.pop('stacktrace'),
            'value': exception_value,
        }

        for frame in exception['stacktrace']['frames']:
            frame['in_app'] = True  # minidumps don't distinguish in_app frames; assume all are in_app

        exception['stacktrace']['frames'].reverse()  # "Frames should be sorted from oldest to newest."

        if len(exception['stacktrace']['frames']) > 1 and exception['stacktrace']['frames'][-1].get('function'):
            exception["type"] = exception['stacktrace']['frames'][-1].get('function')

        # TODO our UI doesn't actually display threads yet.
        # Whether it does or not, we may need to revert the per-thread stacktraces above as well.

        data.setdefault('exception', {}) \
            .setdefault('values', []) \
            .append(exception)

    # Extract loaded images
    images = [{
        'type': 'elf',                    # TODO not sure what this should _actually_ be
        'image_addr': module.addr,
        'image_size': module.size,
        'code_file': module.code_file,
        'code_id': module.code_id,
        'debug_file': module.debug_file,
        'debug_id': symalot.normalize_debug_id(module.debug_id) if module.debug_id else None,
    } for module in process_state.modules]

    data.setdefault('debug_meta', {})['images'] = images

    return used_metadata_ids

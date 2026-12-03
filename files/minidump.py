from collections import defaultdict

import symalot

from .models import get_file_metadata_for_debug_ids
from .native import symbolicate_frames_by_debug_id


def build_cfi_map_from_minidump_bytes(minidump_bytes, project, *, used_metadata_ids=None):
    module_ids_by_debug_id = defaultdict(set)
    for module in symalot.minidump_modules(minidump_bytes):
        if module.debug_id:
            debug_id = symalot.normalize_debug_id(module.debug_id)
            module_ids_by_debug_id[debug_id].add(module.debug_id)

    metadata = get_file_metadata_for_debug_ids(project, module_ids_by_debug_id, "dbg", defer_file_data=True)
    frame_info_map = {}
    for debug_id, module_ids in module_ids_by_debug_id.items():
        if debug_id not in metadata:
            continue

        if used_metadata_ids is not None:
            used_metadata_ids.add(metadata[debug_id].id)

        # Memory-critical: reading a deferred file caches its contents on the model. Pop it here so those contents
        # can be released when the helper returns, rather than keeping every debug file loaded.
        _add_cfi_for_modules(frame_info_map, metadata.pop(debug_id).file, module_ids)

    return frame_info_map


def _add_cfi_for_modules(frame_info_map, file, module_ids):
    dif_bytes = file.get_raw_data()
    cfi = symalot.generate_cfi(dif_bytes)
    for module_id in module_ids:
        frame_info_map[module_id] = cfi


def extract_dif_kind(dif_bytes):
    if dif_bytes.startswith(b"SYSB"):
        # Source bundles are valid uploads, but symalot rejects them as debug files to protect against
        # unbounded manifest parsing in Symbolic. Classify them here without parsing the manifest.
        return "src"

    return symalot.debug_file_kind(dif_bytes)


def _find_module_for_address(modules, abs_addr: int):
    for m in modules:
        if m.addr and m.size and m.addr <= abs_addr < (m.addr + m.size):
            return m
    return None


def event_threads_for_process_state(process_state, project, *, used_metadata_ids=None):
    modules = list(process_state.modules)
    debug_ids = {}
    frames_by_debug_id = defaultdict(list)
    threads = []
    for thread_index, symbolic_thread in enumerate(process_state.threads):
        frames = []

        for symbolic_frame in symbolic_thread.frames:
            module = _find_module_for_address(modules, symbolic_frame.instruction)

            frame = {"instruction_addr": f"0x{symbolic_frame.instruction:x}"}

            if module and module.debug_id:
                if module.debug_id not in debug_ids:
                    debug_ids[module.debug_id] = symalot.normalize_debug_id(module.debug_id)
                debug_id = debug_ids[module.debug_id]
                frames_by_debug_id[debug_id].append((frame, symbolic_frame.instruction - module.addr))

            frames.append(frame)

        threads.append({
            "id": symbolic_thread.thread_id,
            "crashed": thread_index == process_state.requesting_thread,
            "stacktrace": {"frames": frames},
        })

    symbolicate_frames_by_debug_id(frames_by_debug_id, project, used_metadata_ids=used_metadata_ids)

    return threads

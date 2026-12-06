from collections import defaultdict

import symalot

from .native import (
    _debug_file_batches, _loaded_debug_file_batch, get_native_debug_files, symbolicate_frames_by_debug_id,
)


class MinidumpProcessingError(ValueError):
    pass


def build_cfi_map_from_minidump_bytes(minidump_bytes, project, *, used_metadata_ids=None):
    try:
        modules = symalot.minidump_modules(minidump_bytes)
    except ValueError as e:
        raise MinidumpProcessingError(str(e)) from e

    module_ids_by_debug_id = defaultdict(set)
    for module in modules:
        if module.debug_id:
            debug_id = symalot.normalize_debug_id(module.debug_id)
            module_ids_by_debug_id[debug_id].add(module.debug_id)

    by_type = get_native_debug_files(project, module_ids_by_debug_id)
    frame_info_map = {}
    # Separate debug files can lack the unwind tables retained in the binary.
    for file_type in ("exe", "lib", "dbg"):
        metadata = {
            debug_id: item for debug_id, item in by_type[file_type].items() if debug_id in module_ids_by_debug_id
        }
        for batch in _debug_file_batches(metadata):
            with _loaded_debug_file_batch(batch):
                for item in batch:
                    if used_metadata_ids is not None:
                        used_metadata_ids.add(item.id)
                    cfi = symalot.generate_cfi(item.file.get_raw_data())
                    if cfi:
                        frame_info_map.update(dict.fromkeys(module_ids_by_debug_id.pop(item.debug_id), cfi))

    return frame_info_map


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

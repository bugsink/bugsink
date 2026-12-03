from collections import defaultdict
import logging
from zipfile import BadZipFile

import symalot

from files.models import File
from files.native import symbolicate_frames_by_debug_id
from issues.utils import get_values
from sentry.at_glitchtip_af9a700a8706.utils.safe import get_path


logger = logging.getLogger("bugsink.ingest")


def _address(value):
    if isinstance(value, str):
        try:
            value = int(value, 0)
        except ValueError:
            return None
    if type(value) is int and 0 <= value < 2 ** 64:
        return value
    return None


def _macho_images_by_address(event_data):
    images = get_path(event_data, "debug_meta", "images")
    images_by_address = {}
    if not isinstance(images, list):
        return images_by_address

    for image in images:
        if not isinstance(image, dict) or image.get("type") != "macho":
            continue
        image_addr = _address(image.get("image_addr"))
        image_size = _address(image.get("image_size"))
        debug_id = image.get("debug_id")
        if image_addr is None or not image_size or not isinstance(debug_id, str):
            continue
        try:
            debug_id = symalot.normalize_debug_id(debug_id)
        except ValueError:
            continue
        images_by_address[image_addr] = (image_size, debug_id)

    return images_by_address


def _iter_frames(event_data):
    for interface in ("exception", "threads"):
        entries = event_data.get(interface)
        if not isinstance(entries, (dict, list)):
            continue
        entries = get_values(entries)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            frames = get_path(entry, "stacktrace", "frames")
            if isinstance(frames, list):
                for index, frame in enumerate(reversed(frames)):
                    yield frame, index == 0


def symbolicate_apple_crash(event_data, project):
    used_metadata_ids = set()
    images_by_address = _macho_images_by_address(event_data)
    if not images_by_address:
        return used_metadata_ids

    frames_by_debug_id = defaultdict(list)
    for frame, is_context_frame in _iter_frames(event_data):
        if not isinstance(frame, dict) or frame.get("addr_mode") not in (None, "abs"):
            continue
        if frame.get("function") and frame.get("filename") and frame.get("lineno"):
            continue

        # Cocoa supplies the same load address on the frame and its debug image.
        image_addr = _address(frame.get("image_addr"))
        instruction = _address(frame.get("instruction_addr"))
        if image_addr not in images_by_address or instruction is None:
            continue
        image_size, debug_id = images_by_address[image_addr]
        offset = instruction - image_addr
        if not is_context_frame:
            # Older Cocoa frames contain return addresses. The previous byte is part of the call instruction.
            offset -= 1
        if 0 <= offset < image_size:
            frames_by_debug_id[debug_id].append((frame, offset))

    try:
        symbolicate_frames_by_debug_id(
            frames_by_debug_id, project, used_metadata_ids=used_metadata_ids, prefer_source=True,
        )
    except (ValueError, BadZipFile, NotImplementedError, File.DoesNotExist, FileNotFoundError):
        # An unreadable debug file must not discard the event it would have enriched.
        logger.warning("Could not read native debug information", exc_info=True)
    return used_metadata_ids

from hashlib import sha1
from io import BytesIO
import os
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED  # intentionally uses C-zlib to test compatibility with the Rust codec

import symalot
from django.test import tag
from django.utils._os import safe_join

from bugsink.app_settings import override_settings
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from bugsink.query_checks import count_query_locations
from projects.models import Project

from .minidump import build_cfi_map_from_minidump_bytes, event_threads_for_process_state, extract_dif_kind
from .native import (
    _debug_file_batches, _loaded_debug_file_batch, extract_source_context, read_source_lines,
    symbolicate_frames_by_debug_id,
)
from .models import File, FileMetadata, get_file_metadata_for_debug_ids
from .storage_registry import get_storage, override_object_storages
from .zip import open_zip_entry


class DifKindTests(TestCase):
    def test_source_bundle_kind_does_not_require_manifest(self):
        self.assertEqual("src", extract_dif_kind(b"SYSB\x02\x00\x00\x00"))

    def test_breakpad_debug_file_kind(self):
        debug_file = b"MODULE Linux x86_64 0123456789ABCDEF0123456789ABCDEF0 example\n"
        self.assertEqual("dbg", extract_dif_kind(debug_file))

    def test_source_bundle_cannot_be_used_as_debug_file(self):
        with self.assertRaisesRegex(ValueError, "Expected debug information, got a source bundle"):
            symalot.debug_file_kind(b"SYSB\x02\x00\x00\x00")


class SourceContextTests(TestCase):
    def source_bundle(self, source):
        bundle = BytesIO()
        with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("src/main.c", source)
        return bundle.getvalue()

    def test_source_context(self):
        source = b"""#include <stdio.h>

int main(void) {
    int *value = NULL;
    int result;

    puts("Reading value");
    result = *value;
    printf("Value: %d", result);

    puts("Done");
    return 0;
}

// End of program.
"""
        bundle = self.source_bundle(source)
        with ZipFile(BytesIO(bundle)) as zf:
            lines = read_source_lines(zf, "main.c")

        self.assertEqual((
            ["int main(void) {", "    int *value = NULL;", "    int result;", "", '    puts("Reading value");'],
            "    result = *value;",
            ['    printf("Value: %d", result);', "", '    puts("Done");', "    return 0;", "}"],
        ), extract_source_context(lines, 8))

    def test_source_at_size_limit_has_context(self):
        source = b"return 0;\n" * 100
        bundle = self.source_bundle(source)
        with override_settings(MAX_SOURCE_CONTEXT_FILE_SIZE=len(source)):
            with ZipFile(BytesIO(bundle)) as zf:
                lines = read_source_lines(zf, "main.c")
            self.assertEqual(([], "return 0;", []), extract_source_context(lines, 1, context=0))

    def test_oversized_source_has_no_context(self):
        source = b"return 0;\n" * 100
        bundle = self.source_bundle(source)
        self.assertLess(len(bundle), len(source) - 1)
        with override_settings(MAX_SOURCE_CONTEXT_FILE_SIZE=len(source) - 1):
            with ZipFile(BytesIO(bundle)) as zf:
                lines = read_source_lines(zf, "main.c")
            self.assertEqual(([], None, []), extract_source_context(lines, 1, context=0))


class MinidumpSymbolicationTests(TransactionTestCase):
    # LLM-generated; not deeply inspected, but they do seem to cover the main cases we care about.

    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name="test")
        self.main_debug_id = "0123456789ABCDEF0123456789ABCDEF0"
        self.worker_debug_id = "FEDCBA9876543210FEDCBA98765432100"

        self.store_file(self.main_debug_id, "dbg", b"""MODULE Linux x86_64 0123456789ABCDEF0123456789ABCDEF0 example
FILE 0 src/main.c
FUNC 10 10 0 main
10 10 6 0
FUNC 20 10 0 helper
20 10 2 0
""")
        self.store_file(self.worker_debug_id, "dbg", b"""MODULE Linux x86_64 FEDCBA9876543210FEDCBA98765432100 worker
FILE 0 src/worker.c
FUNC 10 10 0 worker
10 10 2 0
""")

        bundle = BytesIO()
        with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("src/main.c", """int helper(void) {
    return 42;
}

int main(void) {
    return helper();
}
""")
        self.store_file(self.main_debug_id, "src", bundle.getvalue())

        bundle = BytesIO()
        with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("src/worker.c", """void worker(void) {
    do_work();
}
""")
        self.store_file(self.worker_debug_id, "src", bundle.getvalue())

        # Only the already-unwound threads/modules are stand-ins; symbol lookup and source extraction are real.
        self.process_state = SimpleNamespace(
            modules=[
                SimpleNamespace(addr=0x1000, size=0x100, debug_id=self.main_debug_id),
                SimpleNamespace(addr=0x2000, size=0x100, debug_id=self.worker_debug_id),
            ],
            threads=[
                SimpleNamespace(thread_id=101, frames=[
                    SimpleNamespace(instruction=0x2010),
                    SimpleNamespace(instruction=0x1020),
                    SimpleNamespace(instruction=0x1010),
                ]),
                SimpleNamespace(thread_id=202, frames=[
                    SimpleNamespace(instruction=0x1010),
                    SimpleNamespace(instruction=0x3000),
                ]),
            ],
            requesting_thread=0,
        )

    def store_file(self, debug_id, file_type, data):
        # usedforsecurity=False: SHA-1 matches the upload protocol; here it only identifies test files.
        file = File.objects.create(
            checksum=sha1(data, usedforsecurity=False).hexdigest(), filename=file_type, size=len(data), data=data)
        FileMetadata.objects.create(
            project=self.project, debug_id=symalot.normalize_debug_id(debug_id),
            file_type=file_type, file=file)

    def test_symbolication_with_source_context(self):
        used_metadata_ids = set()
        # Two debug files and two source bundles: one metadata and one contents query for each kind.
        with self.assertNumQueries(4), count_query_locations("symbolication"):
            threads = event_threads_for_process_state(
                self.process_state, self.project, used_metadata_ids=used_metadata_ids)

        self.assertEqual([
            {"id": 101, "crashed": True, "stacktrace": {"frames": [
                {
                    "instruction_addr": "0x2010", "function": "worker", "filename": "src/worker.c", "lineno": 2,
                    "pre_context": ["void worker(void) {"], "context_line": "    do_work();", "post_context": ["}"],
                },
                {
                    "instruction_addr": "0x1020", "function": "helper", "filename": "src/main.c", "lineno": 2,
                    "pre_context": ["int helper(void) {"], "context_line": "    return 42;",
                    "post_context": ["}", "", "int main(void) {", "    return helper();", "}"],
                },
                {
                    "instruction_addr": "0x1010", "function": "main", "filename": "src/main.c", "lineno": 6,
                    "pre_context": ["int helper(void) {", "    return 42;", "}", "", "int main(void) {"],
                    "context_line": "    return helper();", "post_context": ["}"],
                },
            ]}},
            {"id": 202, "crashed": False, "stacktrace": {"frames": [
                {
                    "instruction_addr": "0x1010", "function": "main", "filename": "src/main.c", "lineno": 6,
                    "pre_context": ["int helper(void) {", "    return 42;", "}", "", "int main(void) {"],
                    "context_line": "    return helper();", "post_context": ["}"],
                },
                {"instruction_addr": "0x3000"},
            ]}},
        ], threads)
        self.assertEqual(set(FileMetadata.objects.values_list("id", flat=True)), used_metadata_ids)

    def test_symbolication_uses_a_binary_when_no_separate_debug_file_exists(self):
        for file_type in ("exe", "lib"):
            with self.subTest(file_type=file_type):
                FileMetadata.objects.exclude(file_type="src").update(file_type=file_type)

                threads = event_threads_for_process_state(self.process_state, self.project)

                frame = threads[0]["stacktrace"]["frames"][2]
                self.assertEqual("main", frame["function"])
                self.assertEqual("src/main.c", frame["filename"])
                self.assertEqual(6, frame["lineno"])

    def test_symbolication_without_debug_files(self):
        FileMetadata.objects.filter(file_type="dbg").delete()

        threads = event_threads_for_process_state(self.process_state, self.project)

        self.assertEqual([
            {"id": 101, "crashed": True, "stacktrace": {"frames": [
                {"instruction_addr": "0x2010"}, {"instruction_addr": "0x1020"}, {"instruction_addr": "0x1010"},
            ]}},
            {"id": 202, "crashed": False, "stacktrace": {"frames": [
                {"instruction_addr": "0x1010"}, {"instruction_addr": "0x3000"},
            ]}},
        ], threads)

    def test_symbolication_queries_grow_per_batch_not_per_file(self):
        modules = []
        for i in range(65):
            debug_id = f"{i + 1:032X}0"
            self.store_file(debug_id, "dbg", (
                f"MODULE Linux x86_64 {debug_id} module{i}\n"
                f"FILE 0 source{i}.c\nFUNC 10 10 0 function{i}\n10 10 1 0\n"
            ).encode())
            modules.append(SimpleNamespace(addr=0x1000 + i * 0x100, size=0x100, debug_id=debug_id))

        for count, queries in ((1, 3), (2, 3), (8, 3), (65, 4)):
            with self.subTest(files=count):
                self.process_state.modules = modules[:count]
                self.process_state.threads = [SimpleNamespace(thread_id=101, frames=[
                    SimpleNamespace(instruction=module.addr + 0x10) for module in modules[:count]
                ])]
                # Metadata for debug/source files, plus one contents query per batch of debug files.
                with self.assertNumQueries(queries), count_query_locations("symbolication"):
                    threads = event_threads_for_process_state(self.process_state, self.project)
                self.assertEqual([f"function{i}" for i in range(count)], [
                    frame["function"] for frame in threads[0]["stacktrace"]["frames"]])

    def test_debug_file_batches_bound_count_and_bytes(self):
        expected = event_threads_for_process_state(self.process_state, self.project)
        for limit in ("DEBUG_FILE_BATCH_SIZE", "DEBUG_FILE_BATCH_MAX_BYTES"):
            with self.subTest(limit=limit), patch(f"files.native.{limit}", 1):
                # Each of the four files gets its own batch, including files larger than the byte limit.
                with self.assertNumQueries(6), count_query_locations("symbolication"):
                    threads = event_threads_for_process_state(self.process_state, self.project)
                self.assertEqual(expected, threads)

    @patch("files.native.DEBUG_FILE_BATCH_SIZE", 1)
    def test_debug_file_contents_are_released_between_batches(self):
        metadata = get_file_metadata_for_debug_ids(
            self.project, [symalot.normalize_debug_id(self.main_debug_id),
                           symalot.normalize_debug_id(self.worker_debug_id)], "dbg", defer_file_data=True)
        for batch in _debug_file_batches(metadata):
            with _loaded_debug_file_batch(batch):
                loaded_files = [item.file for item in metadata.values() if "data" in item.file.__dict__]
                self.assertEqual([item.file for item in batch], loaded_files)
                with self.assertNumQueries(0):
                    self.assertTrue(batch[0].file.get_raw_data())
            # Keep the metadata alive, as the real caller does; it must not keep past batches' contents alive.
            self.assertTrue(all("data" not in item.file.__dict__ for item in metadata.values()))

    def test_batch_load_reports_a_file_deleted_after_lookup(self):
        debug_id = symalot.normalize_debug_id(self.main_debug_id)
        metadata = get_file_metadata_for_debug_ids(self.project, [debug_id], "dbg", defer_file_data=True)
        File.objects.filter(pk=metadata[debug_id].file_id).delete()

        with self.assertRaises(File.DoesNotExist), _loaded_debug_file_batch(list(metadata.values())):
            self.fail("A deleted file must not be loaded")

    def test_external_debug_files_do_not_load_database_contents(self):
        expected = event_threads_for_process_state(self.process_state, self.project)
        with tempfile.TemporaryDirectory() as path, override_object_storages({
            "file": {"local": {
                "STORAGE": "files.storage.ObjectFileStorage", "OPTIONS": {"basepath": path},
            }},
        }):
            # Mix external debug files with DB-backed source bundles.
            for file in File.objects.filter(metadatas__file_type="dbg"):
                with get_storage("file", "local").open(file.checksum, "wb") as f:
                    f.write(file.data)
                file.storage_backend = "local"
                file.data = b""
                file.save()
            # Only the source bundles need a database contents query.
            with self.assertNumQueries(3), count_query_locations("symbolication"):
                threads = event_threads_for_process_state(self.process_state, self.project)
            self.assertEqual(expected, threads)

    def test_symbolication_without_source_bundles(self):
        FileMetadata.objects.filter(file_type="src").delete()

        threads = event_threads_for_process_state(self.process_state, self.project)

        self.assertEqual([
            {"instruction_addr": "0x2010", "function": "worker", "filename": "src/worker.c", "lineno": 2},
            {"instruction_addr": "0x1020", "function": "helper", "filename": "src/main.c", "lineno": 2},
            {"instruction_addr": "0x1010", "function": "main", "filename": "src/main.c", "lineno": 6},
        ], threads[0]["stacktrace"]["frames"])

    def test_debug_file_is_parsed_once_for_frames_at_different_load_addresses(self):
        modules = list(self.process_state.modules)
        modules.append(SimpleNamespace(addr=0x4000, size=0x100, debug_id=self.main_debug_id))
        self.process_state.modules = modules
        self.process_state.threads = [SimpleNamespace(thread_id=101, frames=[
            SimpleNamespace(instruction=0x1010), SimpleNamespace(instruction=0x4020),
        ] * 100)]

        with patch("files.native.symalot.lookup_addresses", wraps=symalot.lookup_addresses) as parse:
            threads = event_threads_for_process_state(self.process_state, self.project)

        self.assertEqual(1, parse.call_count)
        self.assertEqual(["main", "helper"] * 100, [
            frame["function"] for frame in threads[0]["stacktrace"]["frames"]])

    def test_source_files_are_read_once_for_repeated_frames(self):
        with patch("files.native.open_zip_entry", wraps=open_zip_entry) as read_source:
            threads = event_threads_for_process_state(self.process_state, self.project)

        self.assertEqual(2, read_source.call_count)  # main.c and worker.c, regardless of the number of frames.
        self.assertEqual("    return helper();", threads[1]["stacktrace"]["frames"][0]["context_line"])

    def test_missing_debug_files_are_looked_up_together(self):
        FileMetadata.objects.all().delete()
        self.process_state.threads = [SimpleNamespace(thread_id=101, frames=[
            SimpleNamespace(instruction=0x1010), SimpleNamespace(instruction=0x2010),
        ] * 100)]

        # Look up all 200 frames together rather than repeating the search for each frame.
        with self.assertNumQueries(1):
            threads = event_threads_for_process_state(self.process_state, self.project)

        self.assertEqual(
            [{"instruction_addr": "0x1010"}, {"instruction_addr": "0x2010"}] * 100,
            threads[0]["stacktrace"]["frames"])

    def test_preferring_source_skips_a_symbol_only_location(self):
        frame = {"instruction_addr": "0x1010"}
        debug_id = symalot.normalize_debug_id(self.main_debug_id)
        locations = [
            SimpleNamespace(function_name="outlined function", filename=None, line=0),
            SimpleNamespace(function_name="main", filename="src/main.c", line=6),
        ]
        with patch("files.native.symalot.lookup_addresses", return_value=[locations]):
            symbolicate_frames_by_debug_id({debug_id: [(frame, 0x10)]}, self.project, prefer_source=True)

        self.assertEqual("main", frame["function"])
        self.assertEqual("src/main.c", frame["filename"])
        self.assertEqual("    return helper();", frame["context_line"])

    def test_cfi_is_prepared_once_for_repeated_modules(self):
        modules = list(self.process_state.modules) * 100
        self.process_state.modules = modules
        used_metadata_ids = set()

        with patch("files.minidump.symalot.minidump_modules",
                   return_value=self.process_state.modules):
            with patch("files.minidump.symalot.generate_cfi", wraps=symalot.generate_cfi) as parse:
                # Look up the two debug files together, then load their contents together.
                with self.assertNumQueries(2), count_query_locations("unwind information"):
                    build_cfi_map_from_minidump_bytes(b"", self.project, used_metadata_ids=used_metadata_ids)

        self.assertEqual(2, parse.call_count)
        self.assertEqual(
            set(FileMetadata.objects.filter(file_type="dbg").values_list("id", flat=True)),
            used_metadata_ids,
        )

    @tag("samples")
    def test_debug_file_provides_unwind_information(self):
        # Enough unwind info for this sample's crash() to recover its caller from the stack pointer.
        debug_id = "7B7D1968FF0D47AE4366E9C3A7E1B6750"
        self.store_file(debug_id, "dbg", b"""MODULE Linux x86_64 7B7D1968FF0D47AE4366E9C3A7E1B6750 null_read_av
STACK CFI INIT 2170 8 .cfa: $rsp 8 + .ra: .cfa -8 + ^
""")
        filename = safe_join(os.getenv("SAMPLES_DIR", "../event-samples"), "minidumps", "linux_null_read_av.dmp")
        with open(filename, "rb") as f:
            minidump_bytes = f.read()

        for file_type in ("dbg", "exe", "lib"):
            with self.subTest(file_type=file_type):
                FileMetadata.objects.filter(debug_id=symalot.normalize_debug_id(debug_id)).update(file_type=file_type)
                frame_infos = build_cfi_map_from_minidump_bytes(minidump_bytes, self.project)
                process_state = symalot.process_minidump(minidump_bytes, cfi=frame_infos)
                frames = process_state.threads[process_state.requesting_thread].frames

                self.assertEqual(0x402170, frames[0].instruction)
                self.assertEqual(0x401fce, frames[1].instruction)
                self.assertEqual("cfi", frames[1].trust)  # Recovered using the uploaded file.

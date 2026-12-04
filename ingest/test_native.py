from hashlib import sha1
from io import BytesIO
import json
from uuid import uuid4
from zipfile import ZipFile

from bugsink.app_settings import override_settings
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from compat.dsn import get_header_value
from events.models import Event
from files.models import File, FileMetadata
from projects.models import Project


class AppleCrashIngestTests(TransactionTestCase):
    @override_settings(FEATURE_MINIDUMPS=True)
    def test_envelope_symbolicates_the_exception_and_threads(self):
        project = Project.objects.create(name="inventory")
        debug_id = "01234567-89ab-cdef-0123-456789abcdef"

        # A small debug file exercises the real address lookup independently of the macOS SDK test.
        debug_file = b"""MODULE mac arm64 0123456789ABCDEF0123456789ABCDEF0 Inventory
FILE 0 /build/Inventory.swift
FUNC 10 10 0 reserveStock
10 10 2 0
FUNC 20 10 0 relaunch
20 10 4 0
"""
        bundle = BytesIO()
        with ZipFile(bundle, "w") as archive:
            archive.writestr(
                "files/build/Inventory.swift",
                'func reserveStock() {\n    fatalError("Out of stock")\n}\nfunc relaunch() {}\n',
            )
        for kind, contents in (("dbg", debug_file), ("src", bundle.getvalue())):
            file = File.objects.create(
                checksum=sha1(contents, usedforsecurity=False).hexdigest(),
                filename=kind, size=len(contents), data=contents,
            )
            FileMetadata.objects.create(project=project, debug_id=debug_id, file_type=kind, file=file)

        application_frame = {
            "image_addr": "0x100000000",
            "instruction_addr": "0x100000020",
            "in_app": True,
            "package": "/Applications/Inventory",
        }
        system_frame = {"instruction_addr": "0x300000020", "in_app": False, "package": "libswiftCore.dylib"}
        event_id = uuid4().hex
        data = {
            "event_id": event_id,
            "platform": "cocoa",
            "exception": {"values": [{
                "type": "EXC_BREAKPOINT",
                "value": "Native crash",
                "stacktrace": {"frames": [application_frame, system_frame]},
            }]},
            "threads": {"values": [{"id": 1, "stacktrace": {"frames": [application_frame]}}]},
            "debug_meta": {"images": [{
                "type": "macho", "debug_id": debug_id.upper(),
                "image_addr": "0x100000000", "image_size": 0x100, "code_file": application_frame["package"],
            }]},
        }
        envelope = "\n".join(map(json.dumps, ({"event_id": event_id}, {"type": "event"}, data)))
        response = self.client.post(
            f"/api/{project.id}/envelope/",
            content_type="application/x-sentry-envelope",
            headers={"X-Sentry-Auth": get_header_value(f"http://{project.sentry_key}@hostisignored/{project.id}")},
            data=envelope,
        )

        self.assertEqual(200, response.status_code, response.content)
        stored = Event.objects.get(event_id=event_id).get_parsed_data()
        exception = stored["exception"]["values"][0]
        self.assertEqual("EXC_BREAKPOINT", exception["type"])
        symbolicated, unmatched = exception["stacktrace"]["frames"]
        self.assertEqual("reserveStock", symbolicated["function"])
        self.assertEqual("/build/Inventory.swift", symbolicated["filename"])
        self.assertEqual(2, symbolicated["lineno"])
        self.assertEqual('    fatalError("Out of stock")', symbolicated["context_line"])
        self.assertEqual(application_frame["instruction_addr"], symbolicated["instruction_addr"])
        self.assertEqual(system_frame, unmatched)
        context_frame = stored["threads"]["values"][0]["stacktrace"]["frames"][0]
        self.assertEqual("relaunch", context_frame["function"])
        self.assertEqual(4, context_frame["lineno"])
        self.assertEqual(application_frame["instruction_addr"], context_frame["instruction_addr"])

from hashlib import sha1
from datetime import timedelta
from uuid import UUID, uuid4
import json
import gzip  # intentionally uses C-zlib to test compatibility with the Rust codec
import io
from io import BytesIO
import os
from glob import glob
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from zipfile import (  # intentionally uses C-zlib to test compatibility with the Rust codec
    ZipFile, ZIP_BZIP2, ZIP_DEFLATED, ZIP_STORED,
)

from django.test import tag
from django.test.utils import CaptureQueriesContext
from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, override_settings
from django.db import connection
from django.core.management.base import CommandError
from django.core.management import call_command
from django.utils import timezone
from unittest.mock import Mock, patch

from compat.dsn import get_header_value
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from bugsink.transaction import immediate_atomic
from projects.models import Project, ProjectMembership, ProjectRole
from events.models import Event
from events.utils import get_sourcemap_images
from bsmain.models import AuthToken
from bugsink.moreiterutils import batched
from bugsink.app_settings import override_settings as bugsink_override_settings
from bugsink.streams import MaxLengthExceeded

from .models import ArtifactBundleAssembly, Chunk, File, FileMetadata, get_file_metadata_for_debug_ids, _binary_to_bytes
from .minidump import event_threads_for_process_state
from .storage_registry import override_object_storages
from .tasks import (
    assemble_artifact_bundle, assemble_file, create_chunk, create_file_from_local_file, extract_zip_entry_to_file,
    find_in_code_debug_ids,
    process_artifact_bundle, vacuum_files_sync,
)
from .views import CHUNK_UPLOAD_SIZE, CHUNKS_PER_REQUEST


User = get_user_model()


def get_test_object_storages(basepath, use_for_write, object_kind="file"):
    return {
        object_kind: {
            "local": {
                "STORAGE": "files.storage.ObjectFileStorage",
                "OPTIONS": {
                    "basepath": basepath,
                },
                "USE_FOR_WRITE": use_for_write,
            },
        },
    }


class FilesTests(TransactionTestCase):
    # Integration-test of file-upload and does-it-render-sourcemaps

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='test', password='test')
        self.project = Project.objects.create(name="test")
        ProjectMembership.objects.create(project=self.project, user=self.user, accepted=True)
        self.client.force_login(self.user)
        self.auth_token = AuthToken.objects.create(debug_files_upload=True)
        self.token_headers = {"Authorization": f"Bearer {self.auth_token.token}"}

    @bugsink_override_settings(API_LOG_UNIMPLEMENTED_CALLS=True)
    def test_api_catch_all_logs_multipart_upload(self):
        upload = BytesIO(b"file contents")
        upload.name = "example.txt"
        with self.assertLogs("bugsink.api", level="INFO") as logs:
            response = self.client.post("/api/unimplemented/", {"file": upload, "description": "example"})

        self.assertEqual(404, response.status_code)
        self.assertIn("POST:   {'description': 'example'}", logs.output[0])
        self.assertIn("FILES:  ['example.txt']", logs.output[0])

    @bugsink_override_settings(API_LOG_UNIMPLEMENTED_CALLS=True)
    def test_api_catch_all_rejects_oversized_multipart_upload(self):
        response = self.client.post("/api/unimplemented/", {"file": BytesIO(b"x" * 1_000_001)})

        self.assertEqual(413, response.status_code)

    def test_auth_no_header(self):
        response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers={})
        self.assertEqual(401, response.status_code)
        self.assertEqual({"error": "Authorization header not found"}, response.json())

    def test_auth_empty_header(self):
        response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers={"Authorization": ""})
        self.assertEqual(401, response.status_code)
        self.assertEqual({"error": "Authorization header not found"}, response.json())

    def test_auth_overfull_header(self):
        response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers={"Authorization": "Bearer a b"})
        self.assertEqual(401, response.status_code)
        self.assertEqual({"error": "Expecting 'Authorization: Bearer abc123...' but got 'Bearer a b'"}, response.json())

    def test_auth_wrong_token(self):
        response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers={"Authorization": "Bearer xxx"})
        self.assertEqual(401, response.status_code)
        self.assertEqual({"error": "Invalid token"}, response.json())

    def test_auth_revoked_token(self):
        self.auth_token.revoke()

        response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers=self.token_headers)

        self.assertEqual(401, response.status_code)
        self.assertEqual({"error": "Invalid token"}, response.json())

    def test_project_bound_token_can_upload_a_projectless_chunk(self):
        token = AuthToken.objects.create(
            is_project_bound=True,
            project=self.project,
            debug_files_upload=True,
        )
        data = b"projectless chunk"
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        upload = BytesIO(data)
        upload.name = checksum

        response = self.client.post(
            "/api/0/organizations/anyorg/chunk-upload/",
            data={"file": upload},
            headers={"Authorization": f"Bearer {token.token}"},
        )

        self.assertEqual(200, response.status_code)
        self.assertTrue(Chunk.objects.filter(checksum=checksum).exists())

    def test_user_bound_installation_token_can_upload_a_projectless_chunk(self):
        token = AuthToken.objects.create(
            is_user_bound=True,
            user=self.user,
            debug_files_upload=True,
        )
        data = b"user-bound projectless chunk"
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        upload = BytesIO(data)
        upload.name = checksum

        response = self.client.post(
            "/api/0/organizations/anyorg/chunk-upload/",
            data={"file": upload},
            headers={"Authorization": f"Bearer {token.token}"},
        )

        self.assertEqual(200, response.status_code)
        self.assertTrue(Chunk.objects.filter(checksum=checksum).exists())

    def test_user_and_project_bound_token_needs_project_admin_for_chunk_upload(self):
        token = AuthToken.objects.create(
            is_user_bound=True,
            user=self.user,
            is_project_bound=True,
            project=self.project,
            debug_files_upload=True,
        )
        headers = {"Authorization": f"Bearer {token.token}"}

        denied_response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers=headers)
        membership = ProjectMembership.objects.get(project=self.project, user=self.user)
        membership.role = ProjectRole.ADMIN
        membership.save(update_fields=["role"])
        allowed_response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers=headers)

        self.assertEqual(403, denied_response.status_code)
        self.assertEqual(
            {"error": "The user bound to this token does not administer this project."},
            denied_response.json(),
        )
        self.assertEqual(200, allowed_response.status_code)

    def test_project_bound_token_can_assemble_only_for_its_project(self):
        other_project = Project.objects.create(name="Other project")
        token = AuthToken.objects.create(
            is_project_bound=True,
            project=self.project,
            debug_files_upload=True,
        )
        headers = {"Authorization": f"Bearer {token.token}"}
        checksum = "a" * 40
        Chunk.objects.create(checksum=checksum, size=0, data=b"")

        with patch("files.views.assemble_artifact_bundle.delay") as delay:
            own_response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({"checksum": checksum, "chunks": [checksum], "projects": [self.project.slug]}),
                content_type="application/json",
                headers=headers,
            )
            delay.assert_called_once_with(checksum, [checksum], [self.project.id])
            delay.reset_mock()

            foreign_response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({"checksum": checksum, "chunks": [checksum], "projects": [other_project.slug]}),
                content_type="application/json",
                headers=headers,
            )
            mixed_response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({
                    "checksum": checksum,
                    "chunks": [checksum],
                    "projects": [self.project.slug, other_project.slug],
                }),
                content_type="application/json",
                headers=headers,
            )
            unknown_response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({"checksum": checksum, "chunks": [checksum], "projects": ["missing-project"]}),
                content_type="application/json",
                headers=headers,
            )

        self.assertEqual(200, own_response.status_code)
        self.assertEqual(403, foreign_response.status_code)
        self.assertEqual(
            {"error": "This token is not allowed to access this project."},
            foreign_response.json(),
        )
        self.assertEqual(403, mixed_response.status_code)
        self.assertEqual(400, unknown_response.status_code)
        self.assertIn("Unknown project(s): missing-project", unknown_response.json()["error"])
        delay.assert_not_called()

    def test_installation_token_can_assemble_for_multiple_projects(self):
        other_project = Project.objects.create(name="Other project")
        checksum = "a" * 40
        chunk = Chunk.objects.create(checksum=checksum, size=0, data=b"")
        old = timezone.now() - timedelta(days=2)
        Chunk.objects.filter(id=chunk.id).update(created_at=old)

        with patch("files.views.assemble_artifact_bundle.delay") as delay:
            response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({
                    "checksum": checksum,
                    "chunks": [checksum],
                    "projects": [self.project.slug, other_project.slug],
                }),
                content_type="application/json",
                headers=self.token_headers,
            )

        self.assertEqual(200, response.status_code)
        delay.assert_called_once_with(checksum, [checksum], [self.project.id, other_project.id])
        chunk.refresh_from_db()
        self.assertGreater(chunk.created_at, old)

    def test_user_bound_token_must_administer_every_artifact_project(self):
        other_project = Project.objects.create(name="Other project")
        membership = ProjectMembership.objects.get(project=self.project, user=self.user)
        membership.role = ProjectRole.ADMIN
        membership.save(update_fields=["role"])
        token = AuthToken.objects.create(
            is_user_bound=True,
            user=self.user,
            debug_files_upload=True,
        )
        headers = {"Authorization": f"Bearer {token.token}"}
        checksum = "a" * 40
        Chunk.objects.create(checksum=checksum, size=0, data=b"")

        with patch("files.views.assemble_artifact_bundle.delay") as delay:
            own_response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({"checksum": checksum, "chunks": [checksum], "projects": [self.project.slug]}),
                content_type="application/json",
                headers=headers,
            )
            delay.assert_called_once_with(checksum, [checksum], [self.project.id])
            delay.reset_mock()

            mixed_response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps({
                    "checksum": checksum,
                    "chunks": [checksum],
                    "projects": [self.project.slug, other_project.slug],
                }),
                content_type="application/json",
                headers=headers,
            )

        self.assertEqual(200, own_response.status_code)
        self.assertEqual(403, mixed_response.status_code)
        self.assertEqual(
            {"error": "The user bound to this token does not administer this project."},
            mixed_response.json(),
        )
        delay.assert_not_called()

    def test_difs_assemble_rejects_an_existing_foreign_project(self):
        other_project = Project.objects.create(name="Other project")
        token = AuthToken.objects.create(
            is_project_bound=True,
            project=self.project,
            debug_files_upload=True,
        )

        response = self.client.post(
            f"/api/0/projects/anyorg/{other_project.slug}/files/difs/assemble/",
            "{}",
            content_type="application/json",
            headers={"Authorization": f"Bearer {token.token}"},
        )
        unknown_response = self.client.post(
            "/api/0/projects/anyorg/missing-project/files/difs/assemble/",
            "{}",
            content_type="application/json",
            headers={"Authorization": f"Bearer {token.token}"},
        )

        self.assertEqual(403, response.status_code)
        self.assertEqual(
            {"error": "This token is not allowed to access this project."},
            response.json(),
        )
        self.assertEqual(404, unknown_response.status_code)
        self.assertEqual({"detail": "Project not found: missing-project"}, unknown_response.json())

    def test_user_bound_token_needs_project_admin_for_difs_assemble(self):
        token = AuthToken.objects.create(
            is_user_bound=True,
            user=self.user,
            debug_files_upload=True,
        )
        headers = {"Authorization": f"Bearer {token.token}"}
        url = f"/api/0/projects/anyorg/{self.project.slug}/files/difs/assemble/"

        denied_response = self.client.post(url, "{}", content_type="application/json", headers=headers)
        membership = ProjectMembership.objects.get(project=self.project, user=self.user)
        membership.role = ProjectRole.ADMIN
        membership.save(update_fields=["role"])
        allowed_response = self.client.post(url, "{}", content_type="application/json", headers=headers)

        self.assertEqual(403, denied_response.status_code)
        self.assertEqual(
            {"error": "The user bound to this token does not administer this project."},
            denied_response.json(),
        )
        self.assertEqual(200, allowed_response.status_code)

    def test_chunk_upload_settings_use_real_limits(self):
        with bugsink_override_settings(MAX_FILE_SIZE=1234, BASE_URL="https://bugsink.example.com"):
            response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers=self.token_headers)

        self.assertEqual(200, response.status_code)
        self.assertEqual(CHUNK_UPLOAD_SIZE, response.json()["chunkSize"])
        self.assertEqual(CHUNK_UPLOAD_SIZE, response.json()["maxRequestSize"])
        self.assertEqual(CHUNKS_PER_REQUEST, response.json()["chunksPerRequest"])
        self.assertEqual(1234, response.json()["maxFileSize"])
        self.assertEqual(
            "https://bugsink.example.com/api/0/organizations/anyorg/chunk-upload/", response.json()["url"])

    def test_chunk_upload_settings_use_upload_base_url(self):
        with bugsink_override_settings(
                BASE_URL="https://bugsink.example.com", UPLOAD_BASE_URL="https://uploads.example.com/bugsink/"):
            response = self.client.get("/api/0/organizations/anyorg/chunk-upload/", headers=self.token_headers)

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            "https://uploads.example.com/bugsink/api/0/organizations/anyorg/chunk-upload/", response.json()["url"])

    def test_chunk_upload_rejects_excess_chunks_before_storing_any(self):
        for fields in (("file", "file"), ("file_gzip", "file_gzip"), ("file", "file_gzip")):
            with self.subTest(fields=fields):
                uploads = {}
                for i, field in enumerate(fields):
                    data = f"chunk {i}".encode()
                    upload = BytesIO(gzip.compress(data) if field == "file_gzip" else data)
                    upload.name = sha1(data, usedforsecurity=False).hexdigest()
                    uploads.setdefault(field, []).append(upload)

                response = self.client.post(
                    "/api/0/organizations/anyorg/chunk-upload/", uploads, headers=self.token_headers)

                self.assertEqual(413, response.status_code)
                self.assertIn("chunksPerRequest", response.json()["error"])
                self.assertFalse(Chunk.objects.exists())

    def test_chunk_upload_rejects_plain_chunk_larger_than_advertised(self):
        data = b"x" * (CHUNK_UPLOAD_SIZE + 1)
        upload = BytesIO(data)
        upload.name = sha1(data, usedforsecurity=False).hexdigest()

        response = self.client.post(
            "/api/0/organizations/anyorg/chunk-upload/",
            data={"file": upload},
            headers=self.token_headers,
        )

        self.assertEqual(413, response.status_code)
        self.assertIn("chunk upload size", response.json()["error"])

    def test_chunk_upload_rejects_gzipped_chunk_larger_than_advertised_after_decompression(self):
        data = b"x" * (CHUNK_UPLOAD_SIZE + 1)
        upload = BytesIO(gzip.compress(data))
        upload.name = sha1(data, usedforsecurity=False).hexdigest()

        response = self.client.post(
            "/api/0/organizations/anyorg/chunk-upload/",
            data={"file_gzip": upload},
            headers=self.token_headers,
        )

        self.assertEqual(413, response.status_code)
        self.assertIn("chunk upload size", response.json()["error"])

    def test_chunk_upload_with_concatenated_gzip_members(self):
        data = b"hello world"
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        upload = BytesIO(gzip.compress(data[:5]) + gzip.compress(data[5:]))
        upload.name = checksum

        response = self.client.post(
            "/api/0/organizations/anyorg/chunk-upload/",
            data={"file_gzip": upload},
            headers=self.token_headers,
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(data, _binary_to_bytes(Chunk.objects.get(checksum=checksum).data))

    def test_assemble_file_to_object_storage(self):
        data = b"hello world"
        checksum = sha1(data, usedforsecurity=False).hexdigest()

        with tempfile.TemporaryDirectory() as tempdir, bugsink_override_settings(MAX_FILE_SIZE=len(data)):
            with override_object_storages(get_test_object_storages(tempdir, use_for_write=True)):
                Chunk.objects.create(checksum=checksum, size=len(data), data=data)

                file, created = assemble_file(checksum, [checksum], filename="hello.txt")

                self.assertTrue(created)
                self.assertEqual("local", file.storage_backend)
                self.assertEqual(data, file.get_raw_data())
                self.assertEqual(data, Path(tempdir, checksum).read_bytes())
                self.assertTrue(Chunk.objects.filter(checksum=checksum).exists())

    def test_create_file_from_local_file_does_not_read_existing_file(self):
        checksum = "a" * 40
        existing_file = File.objects.create(checksum=checksum, filename="existing", size=8, data=b"existing")
        local_file = Mock()

        file, created = create_file_from_local_file(checksum, "new", 3, local_file)

        self.assertFalse(created)
        self.assertEqual(existing_file.id, file.id)
        self.assertIn("data", file.get_deferred_fields())
        local_file.read.assert_not_called()

    def test_open_for_read_works_for_db_and_object_storage(self):
        data = b"hello world"
        checksum = sha1(data, usedforsecurity=False).hexdigest()

        file = File.objects.create(checksum=checksum, filename="hello.txt", size=len(data), data=data)
        with file.open_for_read() as f:
            self.assertEqual(data, f.read())

        with tempfile.TemporaryDirectory() as tempdir:
            with override_object_storages(get_test_object_storages(tempdir, use_for_write=True)):
                call_command("migrate_to_current_objectstorage", "file", stdout=io.StringIO())

                file.refresh_from_db()
                with file.open_for_read() as f:
                    self.assertEqual(data, f.read())

    def test_assemble_file_rejects_oversized_file_before_loading_chunks(self):
        # LLM-generated; not deeply inspected, but it does seem to cover the main case we care about.
        chunk_a = b"hello "
        chunk_b = b"world"
        checksum = sha1(chunk_a + chunk_b + chunk_a, usedforsecurity=False).hexdigest()

        Chunk.objects.create(checksum=sha1(chunk_a, usedforsecurity=False).hexdigest(), size=len(chunk_a), data=chunk_a)
        Chunk.objects.create(checksum=sha1(chunk_b, usedforsecurity=False).hexdigest(), size=len(chunk_b), data=chunk_b)

        with bugsink_override_settings(MAX_FILE_SIZE=len(chunk_a + chunk_b + chunk_a) - 1):
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaisesMessage(ValueError, "MAX_FILE_SIZE"):
                    assemble_file(
                        checksum,
                        [
                            sha1(chunk_a, usedforsecurity=False).hexdigest(),
                            sha1(chunk_b, usedforsecurity=False).hexdigest(),
                            sha1(chunk_a, usedforsecurity=False).hexdigest(),
                        ],
                        filename="hello.txt",
                    )

        # Reject based on stored sizes; selecting the chunk contents would already allocate too much memory.
        data_column = f'{connection.ops.quote_name("files_chunk")}.{connection.ops.quote_name("data")}'
        for query in queries:
            self.assertNotIn(data_column, query["sql"])

    def create_artifact_bundle(self, files, *, compression=ZIP_STORED):
        manifest = {"files": {name: metadata for name, (contents, metadata) in files.items()}}
        bundle = BytesIO()
        with ZipFile(bundle, "w", compression=compression) as bundle_zip:
            bundle_zip.writestr("manifest.json", json.dumps(manifest))
            for name, (contents, metadata) in files.items():
                bundle_zip.writestr(name, contents)
        contents = bundle.getvalue()
        checksum = sha1(contents, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=checksum, size=len(contents), data=contents)
        return checksum

    def test_artifact_bundle_does_not_register_files_after_its_project_is_deleted(self):
        contents = b"example source"
        checksum = self.create_artifact_bundle({
            "source.js": (contents, {"type": "source", "headers": {"debug-id": str(uuid4())}}),
        })
        ArtifactBundleAssembly.objects.create(project=self.project, checksum=checksum)

        def delete_project_during_extraction(*args, **kwargs):
            result = extract_zip_entry_to_file(*args, **kwargs)
            with immediate_atomic():
                self.project.delete_deferred()
            return result

        # Leave the project marked for deletion while its cleanup task waits to run.
        with patch("projects.models.delete_project_deps.delay"):
            with patch("files.tasks.extract_zip_entry_to_file", delete_project_during_extraction):
                assemble_artifact_bundle(checksum, [checksum], [self.project.pk])

        self.project.refresh_from_db()
        self.assertTrue(self.project.is_deleted)
        self.assertFalse(FileMetadata.objects.filter(project=self.project).exists())
        self.assertFalse(File.objects.filter(checksum=sha1(contents, usedforsecurity=False).hexdigest()).exists())

    def test_artifact_bundle_still_registers_files_for_projects_not_deleted_during_extraction(self):
        other_project = Project.objects.create(name="Keep me")
        contents = b"shared source"
        debug_id = uuid4()
        checksum = self.create_artifact_bundle({
            "source.js": (contents, {"type": "source", "headers": {"debug-id": str(debug_id)}}),
        })
        for project in (self.project, other_project):
            ArtifactBundleAssembly.objects.create(project=project, checksum=checksum)

        def delete_project_during_extraction(*args, **kwargs):
            result = extract_zip_entry_to_file(*args, **kwargs)
            with immediate_atomic():
                self.project.delete_deferred()
            return result

        with patch("projects.models.delete_project_deps.delay"):
            with patch("files.tasks.extract_zip_entry_to_file", delete_project_during_extraction):
                assemble_artifact_bundle(checksum, [checksum], [self.project.pk, other_project.pk])

        metadata = FileMetadata.objects.get(debug_id=debug_id)
        self.assertEqual(other_project.pk, metadata.project_id)
        self.assertEqual(contents, metadata.file.get_raw_data())
        self.assertEqual(
            "ok", ArtifactBundleAssembly.objects.get(project=other_project, checksum=checksum).state)

    @patch("files.tasks.FILE_BULK_BATCH_SIZE", 2)
    def test_artifact_bundle_reuses_files_and_metadata(self):
        other_project = Project.objects.create(name="other")
        for use_storage in (False, True):
            with self.subTest(use_storage=use_storage), tempfile.TemporaryDirectory() as tempdir:
                with override_object_storages(get_test_object_storages(tempdir, use_for_write=use_storage)):
                    debug_ids = [str(uuid4()) for _ in range(3)]
                    manifests = [
                        {"type": "source", "headers": {"debug-id": str(debug_id)}} for debug_id in debug_ids
                    ]
                    existing_contents = f"existing-{use_storage}".encode()
                    existing_file = File.objects.create(
                        checksum=sha1(existing_contents, usedforsecurity=False).hexdigest(),
                        filename="original.js", size=len(existing_contents), data=existing_contents,
                    )
                    existing_metadata = FileMetadata.objects.create(
                        project=self.project, debug_id=debug_ids[0], file_type="source", file=existing_file, data="{}",
                    )
                    shared_contents = f"shared-{use_storage}".encode()
                    files = {
                        "first.js": (shared_contents, manifests[0]),
                        "duplicate-mapping.js": (f"different-{use_storage}".encode(), manifests[0]),
                        "shared.js": (shared_contents, manifests[1]),
                        "existing.js": (existing_contents, manifests[2]),
                        "no-debug-id.js": (f"no-debug-id-{use_storage}".encode(), {"type": "source"}),
                    }
                    checksum = self.create_artifact_bundle(files)
                    for _ in range(2):
                        with self.assertLogs("bugsink.api", level="WARNING"):
                            process_artifact_bundle(checksum, [checksum], [self.project.id, other_project.id])

                        shared_file = File.objects.get(
                            checksum=sha1(shared_contents, usedforsecurity=False).hexdigest())
                        self.assertEqual("first.js", shared_file.filename)
                        self.assertEqual("local" if use_storage else None, shared_file.storage_backend)
                        expected = {
                            (self.project.id, debug_ids[0]): existing_file.id,
                            (other_project.id, debug_ids[0]): shared_file.id,
                            (self.project.id, debug_ids[1]): shared_file.id,
                            (other_project.id, debug_ids[1]): shared_file.id,
                            (self.project.id, debug_ids[2]): existing_file.id,
                            (other_project.id, debug_ids[2]): existing_file.id,
                        }
                        metadata = FileMetadata.objects.filter(debug_id__in=debug_ids)
                        self.assertEqual(expected, {
                            (project_id, debug_id): file_id
                            for project_id, debug_id, file_id in metadata.values_list(
                                "project_id", "debug_id", "file_id")
                        })
                        self.assertEqual(
                            existing_metadata.id, metadata.get(project=self.project, debug_id=debug_ids[0]).id)
                        for contents, manifest_entry in files.values():
                            file = File.objects.get(checksum=sha1(contents, usedforsecurity=False).hexdigest())
                            self.assertEqual(contents, file.get_raw_data())
                        existing_file.refresh_from_db()
                        self.assertEqual("original.js", existing_file.filename)
                        self.assertIsNone(existing_file.storage_backend)

    def test_artifact_bundle_reupload_renews_file_retention(self):
        for use_storage in (False, True):
            with self.subTest(use_storage=use_storage), tempfile.TemporaryDirectory() as tempdir:
                with override_object_storages(get_test_object_storages(tempdir, use_for_write=use_storage)):
                    contents = f"reuploaded-{use_storage}".encode()
                    debug_id = uuid4()
                    checksum = self.create_artifact_bundle({
                        "source.js": (contents, {"type": "source", "headers": {"debug-id": str(debug_id)}}),
                    })
                    process_artifact_bundle(checksum, [checksum], [self.project.id])
                    metadata = FileMetadata.objects.get(project=self.project, debug_id=debug_id)
                    file = metadata.file
                    old = timezone.now() - timedelta(days=91)
                    File.objects.filter(id=file.id).update(accessed_at=old)
                    stale_file = File.objects.create(
                        checksum=sha1(f"stale-{use_storage}".encode(), usedforsecurity=False).hexdigest(),
                        filename="stale.js", size=5, data=b"stale",
                    )
                    File.objects.filter(id=stale_file.id).update(accessed_at=old)

                    reuploaded_at = timezone.now()
                    process_artifact_bundle(checksum, [checksum], [self.project.id])
                    vacuum_files_sync(file_max_days=90)

                    renewed = File.objects.get(id=file.id)
                    self.assertGreaterEqual(renewed.accessed_at, reuploaded_at)
                    self.assertEqual(file.created_at, renewed.created_at)
                    self.assertEqual(contents, renewed.get_raw_data())
                    self.assertTrue(FileMetadata.objects.filter(id=metadata.id, file=renewed).exists())
                    self.assertFalse(File.objects.filter(id=stale_file.id).exists())

    def test_artifact_bundle_queries_do_not_grow_per_file(self):
        for use_storage in (False, True):
            with self.subTest(use_storage=use_storage), tempfile.TemporaryDirectory() as tempdir:
                with override_object_storages(get_test_object_storages(tempdir, use_for_write=use_storage)):
                    query_counts = []
                    for count in (5, 25, 65):
                        files = {
                            f"{i}.js": (
                                f"contents-{use_storage}-{count}-{i}".encode(),
                                {"type": "source", "headers": {"debug-id": str(uuid4())}},
                            )
                            for i in range(count)
                        }
                        checksum = self.create_artifact_bundle(files)
                        with CaptureQueriesContext(connection) as queries:
                            process_artifact_bundle(checksum, [checksum], [self.project.id])
                        query_counts.append(len(queries))
                    self.assertEqual(query_counts[0], query_counts[1])
                    self.assertGreater(query_counts[2], query_counts[1])

    @patch("files.tasks.FILE_BULK_MAX_BYTES", 4096)
    def test_artifact_bundle_byte_batches_only_apply_to_db_contents(self):
        for use_storage in (False, True):
            with self.subTest(use_storage=use_storage), tempfile.TemporaryDirectory() as tempdir:
                with override_object_storages(get_test_object_storages(tempdir, use_for_write=use_storage)):
                    query_counts = []
                    for size in (100, 3000, 5000):
                        files = {
                            f"{i}.js": (
                                f"contents-{use_storage}-{size}-{i}".encode().ljust(size, b"x"),
                                {"type": "source", "headers": {"debug-id": str(uuid4())}},
                            )
                            for i in range(4)
                        }
                        checksum = self.create_artifact_bundle(files)
                        with CaptureQueriesContext(connection) as queries:
                            process_artifact_bundle(checksum, [checksum], [self.project.id])
                        query_counts.append(len(queries))
                        for contents, manifest_entry in files.values():
                            file = File.objects.get(checksum=sha1(contents, usedforsecurity=False).hexdigest())
                            self.assertEqual(contents, file.get_raw_data())
                    if use_storage:
                        self.assertEqual([query_counts[0]] * 3, query_counts)
                    else:
                        self.assertGreater(query_counts[1], query_counts[0])
                        self.assertEqual(query_counts[1], query_counts[2])

    @patch("files.tasks.FILE_BULK_BATCH_SIZE", 1)
    def test_artifact_bundle_metadata_failure_rolls_back_all_extracted_files(self):
        checksum = self.create_artifact_bundle({
            "valid.js": (b"valid", {"type": "source", "headers": {"debug-id": str(uuid4())}}),
            "invalid.js": (b"invalid", {"type": "source", "headers": {"debug-id": "invalid"}}),
        })
        with self.assertRaises(ValueError):
            process_artifact_bundle(checksum, [checksum], [self.project.id])
        self.assertFalse(FileMetadata.objects.exists())
        self.assertEqual([checksum], list(File.objects.values_list("checksum", flat=True)))

    def test_artifact_bundle_closes_and_cleans_up_temp_files(self):
        named_temporary_file = tempfile.NamedTemporaryFile
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                temp_files = []

                def create_temp_file(*args, **kwargs):
                    self.assertTrue(all(file.closed for file in temp_files))
                    file = named_temporary_file(*args, **kwargs)
                    temp_files.append(file)
                    return file

                checksum = self.create_artifact_bundle({
                    f"{i}.js": (
                        f"contents-{invalid}-{i}".encode(),
                        {"type": "source", "headers": {"debug-id": (
                            "invalid" if invalid and i == 2 else str(uuid4()))}},
                    )
                    for i in range(3)
                })
                with patch("files.tasks.tempfile.NamedTemporaryFile", side_effect=create_temp_file):
                    if invalid:
                        with self.assertRaises(ValueError):
                            process_artifact_bundle(checksum, [checksum], [self.project.id])
                    else:
                        process_artifact_bundle(checksum, [checksum], [self.project.id])
                self.assertEqual(3, len(temp_files))
                self.assertTrue(all(file.closed for file in temp_files))
                self.assertFalse(any(os.path.exists(file.name) for file in temp_files))

    def test_artifact_bundle_scans_debug_ids_outside_the_write_transaction(self):
        debug_id, other_debug_id = uuid4(), uuid4()
        contents = f'e._sentryDebugIds["stack"] = "{other_debug_id}";'.encode()
        checksum = self.create_artifact_bundle({
            "app.min.js": (contents, {"type": "minified_source", "headers": {"debug-id": str(debug_id)}}),
        })

        def scan(local_file):
            self.assertFalse(connection.in_atomic_block)
            return find_in_code_debug_ids(local_file)

        with patch("files.tasks.find_in_code_debug_ids", side_effect=scan):
            with self.assertLogs("bugsink.api", level="WARNING") as logs:
                process_artifact_bundle(checksum, [checksum], [self.project.id])
        self.assertIn(f"Uploaded as {debug_id}, but also found: {other_debug_id}.", logs.output[0])
        metadata = FileMetadata.objects.get(project=self.project, debug_id=debug_id, file_type="minified_source")
        self.assertEqual(contents, metadata.file.get_raw_data())

    def test_in_code_debug_id_assignment_across_read_boundary(self):
        debug_id = str(uuid4())
        with tempfile.TemporaryFile() as source:
            source.write(b" " * (64 * 1024 - 5))
            source.write(f'e._sentryDebugIds[stack]\n= "{debug_id}"'.encode())
            self.assertEqual(find_in_code_debug_ids(source), {debug_id})

    def test_artifact_bundle_rejects_overlong_file_type(self):
        checksum = self.create_artifact_bundle({
            "source.js": (b"contents", {"type": "x" * 256, "headers": {"debug-id": str(uuid4())}}),
        })
        with self.assertRaisesMessage(ValueError, "Artifact file type is too long"):
            process_artifact_bundle(checksum, [checksum], [self.project.id])
        self.assertFalse(FileMetadata.objects.exists())

    def test_artifact_bundle_rejects_bzip2_manifest(self):
        bundle = BytesIO()
        with ZipFile(bundle, "w", compression=ZIP_BZIP2) as zf:
            zf.writestr("manifest.json", b'{"files": {}}')

        data = bundle.getvalue()
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=checksum, size=len(data), data=data)

        with self.assertRaisesMessage(NotImplementedError, "Unsupported ZIP compression method"):
            process_artifact_bundle(checksum, [checksum], [self.project.id])

    def test_artifact_bundle_rejects_oversized_manifest(self):
        bundle = BytesIO()
        with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as zf:
            with zf.open("manifest.json", "w") as manifest:
                manifest.write(b'{"files": {}, "padding": "')
                for _ in range(100):
                    manifest.write(b"x" * (1024 * 1024))
                manifest.write(b'"}')

        data = bundle.getvalue()
        self.assertLess(len(data), 1024 * 1024)  # A small upload that expands to over 100 MiB of valid JSON.
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=checksum, size=len(data), data=data)

        with self.assertRaisesMessage(MaxLengthExceeded, "MAX_MANIFEST_SIZE: 52428800"):
            process_artifact_bundle(checksum, [checksum], [self.project.id])

        with bugsink_override_settings(MAX_FILE_SIZE=1024 * 1024):
            with self.assertRaisesMessage(MaxLengthExceeded, "MAX_FILE_SIZE: 1048576"):
                process_artifact_bundle(checksum, [checksum], [self.project.id])

        with bugsink_override_settings(MAX_FILE_SIZE=50 * 1024 * 1024):
            with self.assertRaisesMessage(MaxLengthExceeded, "MAX_FILE_SIZE: 52428800"):
                process_artifact_bundle(checksum, [checksum], [self.project.id])

    def test_artifact_bundle_rejects_extracted_file_larger_than_max_file_size(self):
        bundle = BytesIO()
        with tempfile.TemporaryDirectory() as tempdir:
            extracted_data = b"0" * 1000
            manifest = {
                "files": {
                    "~/app.min.js": {
                        "url": "~/app.min.js",
                        "type": "minified_source",
                        "headers": {"debug-id": "12345678-1234-5678-1234-567812345678"},
                    },
                },
            }

            with bugsink_override_settings(MAX_FILE_SIZE=900, KEEP_ARTIFACT_BUNDLES=False):
                with override_object_storages(get_test_object_storages(tempdir, use_for_write=True)):
                    with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as zf:
                        zf.writestr("manifest.json", json.dumps(manifest))
                        zf.writestr("~/app.min.js", extracted_data)

                    bundle_data = bundle.getvalue()
                    checksum = sha1(bundle_data, usedforsecurity=False).hexdigest()
                    upload = BytesIO(gzip.compress(bundle_data))
                    upload.name = checksum

                    response = self.client.post(
                        "/api/0/organizations/anyorg/chunk-upload/",
                        data={"file_gzip": upload},
                        headers=self.token_headers,
                    )
                    self.assertEqual(200, response.status_code)

                    response = self.client.post(
                        "/api/0/organizations/anyorg/artifactbundle/assemble/",
                        json.dumps({"checksum": checksum, "chunks": [checksum], "projects": [self.project.slug]}),
                        content_type="application/json",
                        headers=self.token_headers,
                    )
                    self.assertEqual(200, response.status_code)

                    response = self.client.post(
                        "/api/0/organizations/anyorg/artifactbundle/assemble/",
                        json.dumps({"checksum": checksum, "chunks": [checksum], "projects": [self.project.slug]}),
                        content_type="application/json",
                        headers=self.token_headers,
                    )
                    self.assertEqual("error", response.json()["state"])
                    self.assertIn("MAX_FILE_SIZE", response.json()["detail"])

    def test_artifact_bundle_limits_total_extracted_size(self):
        files = {
            "first.js": (b"a" * 1024, {"type": "source", "headers": {"debug-id": str(uuid4())}}),
            "second.js": (b"b" * 1024, {"type": "source", "headers": {"debug-id": str(uuid4())}}),
        }
        checksum = self.create_artifact_bundle(files, compression=ZIP_DEFLATED)
        total_size = sum(len(contents) for contents, metadata in files.values())

        with bugsink_override_settings(MAX_FILE_SIZE=total_size - 1):
            with self.assertRaisesMessage(MaxLengthExceeded, "total extracted size"):
                process_artifact_bundle(checksum, [checksum], [self.project.id])
        self.assertFalse(FileMetadata.objects.exists())
        self.assertEqual([checksum], list(File.objects.values_list("checksum", flat=True)))

        with bugsink_override_settings(MAX_FILE_SIZE=total_size):
            process_artifact_bundle(checksum, [checksum], [self.project.id])
        self.assertEqual(2, FileMetadata.objects.filter(project=self.project).count())

    def test_artifact_bundle_assemble_does_not_use_checksum_as_temp_filename(self):
        data = b"hello world"
        real_checksum = sha1(data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=real_checksum, size=len(data), data=data)

        with tempfile.TemporaryDirectory() as tempdir:
            probe_path = Path(tempdir, f"probe-{uuid4().hex}.txt")

            try:
                self.client.post(
                    "/api/0/organizations/anyorg/artifactbundle/assemble/",
                    json.dumps({
                        "checksum": str(probe_path),
                        "chunks": [real_checksum],
                        "projects": [self.project.slug],
                    }),
                    content_type="application/json",
                    headers=self.token_headers,
                )
            except Exception:
                pass  # we don't care about the details of failure, we just care about the probe file not being created

            self.assertFalse(probe_path.exists())

    def test_assemble_file_does_not_use_checksum_as_temp_filename(self):
        data = b"hello world"
        real_checksum = sha1(data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=real_checksum, size=len(data), data=data)

        with tempfile.TemporaryDirectory() as tempdir:
            probe_path = Path(tempdir, f"probe-{uuid4().hex}.txt")

            try:
                assemble_file(str(probe_path), [real_checksum], filename="hello.txt")
            except Exception:
                pass  # we don't care about the details of failure, we just care about the probe file not being created

            self.assertFalse(probe_path.exists())

    def test_migrate_file_to_and_from_object_storage(self):
        data = b"hello world"
        checksum = sha1(data, usedforsecurity=False).hexdigest()

        file = File.objects.create(checksum=checksum, filename="hello.txt", size=len(data), data=data)

        with tempfile.TemporaryDirectory() as tempdir:
            with override_object_storages(get_test_object_storages(tempdir, use_for_write=True)):
                call_command("migrate_to_current_objectstorage", "file", stdout=io.StringIO())

                file.refresh_from_db()
                self.assertEqual("local", file.storage_backend)
                self.assertEqual(b"", file.data)
                self.assertEqual(data, Path(tempdir, checksum).read_bytes())
                self.assertEqual(data, file.get_raw_data())

            with override_object_storages(get_test_object_storages(tempdir, use_for_write=False)):
                call_command("migrate_to_current_objectstorage", "file", stdout=io.StringIO())

                file.refresh_from_db()
                self.assertIsNone(file.storage_backend)
                self.assertEqual(data, file.get_raw_data())

    def test_migrate_file_hard_fails_when_source_storage_is_missing(self):
        checksum = "a" * 40
        file = File.objects.create(
            checksum=checksum,
            filename="hello.txt",
            size=0,
            data=b"",
            storage_backend="missing",
        )

        with self.assertRaisesMessage(
            CommandError,
            "Cannot migrate file objects; Unknown storages found for file: missing",
        ):
            call_command("migrate_to_current_objectstorage", "file", stdout=io.StringIO())

        file.refresh_from_db()
        self.assertEqual("missing", file.storage_backend)
        self.assertEqual(b"", file.data)

    def test_migrate_file_does_not_delete_source_before_commit(self):
        data = b"hello world"
        checksum = sha1(data, usedforsecurity=False).hexdigest()

        file = File.objects.create(
            checksum=checksum,
            filename="hello.txt",
            size=len(data),
            data=b"",
            storage_backend="source",
        )

        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as target_dir:
            Path(source_dir, checksum).write_bytes(data)
            storages = {
                "file": {
                    "source": {
                        "STORAGE": "files.storage.ObjectFileStorage",
                        "OPTIONS": {"basepath": source_dir},
                    },
                    "target": {
                        "STORAGE": "files.storage.ObjectFileStorage",
                        "OPTIONS": {"basepath": target_dir},
                        "USE_FOR_WRITE": True,
                    },
                },
            }

            with override_object_storages(storages):
                with patch.object(File, "save", autospec=True, side_effect=Exception("boom")):
                    with self.assertRaisesMessage(Exception, "boom"):
                        call_command("migrate_to_current_objectstorage", "file", stdout=io.StringIO())

            file.refresh_from_db()
            self.assertEqual("source", file.storage_backend)
            self.assertTrue(Path(source_dir, checksum).exists())
            self.assertEqual(data, Path(source_dir, checksum).read_bytes())

    def test_cleanup_objectstorage_deletes_orphans(self):
        live_checksum = "a" * 40
        orphan_checksum = "b" * 40

        with tempfile.TemporaryDirectory() as tempdir:
            Path(tempdir, live_checksum).write_bytes(b"live")
            Path(tempdir, orphan_checksum).write_bytes(b"orphan")

            File.objects.create(
                checksum=live_checksum,
                filename="live.txt",
                size=4,
                data=b"",
                storage_backend="local",
            )

            with override_object_storages(get_test_object_storages(tempdir, use_for_write=False)):
                call_command("cleanup_objectstorage", "file", "local", stdout=io.StringIO())

            self.assertTrue(Path(tempdir, live_checksum).exists())
            self.assertFalse(Path(tempdir, orphan_checksum).exists())

    def test_external_file_cleanup_happens_after_commit(self):
        checksum = "a" * 40

        with tempfile.TemporaryDirectory() as tempdir:
            Path(tempdir, checksum).write_bytes(b"live")

            with override_object_storages(get_test_object_storages(tempdir, use_for_write=False)):
                file = File.objects.create(
                    checksum=checksum,
                    filename="live.txt",
                    size=4,
                    data=b"",
                    storage_backend="local",
                )

                with patch("files.models._cleanup_objects_on_storage") as cleanup:
                    with immediate_atomic():
                        file.delete()
                        cleanup.assert_not_called()

                    cleanup.assert_called_once_with([("file", checksum, "local")])

    def test_external_file_queryset_cleanup_is_not_run_on_rollback(self):
        checksum = "a" * 40

        with tempfile.TemporaryDirectory() as tempdir:
            Path(tempdir, checksum).write_bytes(b"live")

            with override_object_storages(get_test_object_storages(tempdir, use_for_write=False)):
                File.objects.create(
                    checksum=checksum,
                    filename="live.txt",
                    size=4,
                    data=b"",
                    storage_backend="local",
                )

                with patch("files.models._cleanup_objects_on_storage") as cleanup:
                    with self.assertRaises(Exception):
                        with immediate_atomic():
                            File.objects.filter(checksum=checksum).delete()
                            raise Exception("rollback")

                    cleanup.assert_not_called()

                self.assertTrue(File.objects.filter(checksum=checksum).exists())
                self.assertTrue(Path(tempdir, checksum).exists())

    def test_artifact_debug_ids_are_normalized_for_upload_and_lookup(self):
        debug_id = "abcdefab-1234-5678-1234-567812345678"
        bundle = BytesIO()
        with ZipFile(bundle, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"files": {
                "app.js.map": {"type": "source_map", "headers": {"debug-id": debug_id.replace("-", "").upper()}},
            }}))
            zf.writestr("app.js.map", "{}")
        data = bundle.getvalue()
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=checksum, size=len(data), data=data)
        process_artifact_bundle(checksum, [checksum], [self.project.pk])

        self.assertEqual(debug_id, FileMetadata.objects.get().debug_id)
        event_data = {"debug_meta": {"images": [{
            "type": "sourcemap", "debug_id": debug_id.upper(), "code_file": "app.js",
        }]}}
        self.assertEqual([("app.js", f"{debug_id}  (uploaded)")], get_sourcemap_images(event_data, self.project))

    def test_get_file_metadata_for_debug_ids_only_uses_the_requested_project(self):
        scoped_debug_id = str(uuid4())
        other_debug_id = str(uuid4())
        other_project = Project.objects.create(name="other")
        file = File.objects.create(checksum="a" * 40, filename="scoped.js.map", size=0)
        other_file = File.objects.create(checksum="b" * 40, filename="other.js.map", size=0)

        scoped_metadata = FileMetadata.objects.create(
            project=self.project,
            debug_id=scoped_debug_id,
            file_type="source_map",
            file=file,
        )
        for debug_id in (scoped_debug_id, other_debug_id):
            FileMetadata.objects.create(
                project=other_project, debug_id=debug_id, file_type="source_map", file=other_file)

        result = get_file_metadata_for_debug_ids(
            self.project,
            [scoped_debug_id, other_debug_id],
            "source_map",
        )

        self.assertEqual({scoped_debug_id: scoped_metadata}, result)

    @patch("files.tasks.extract_dif_kind")
    def test_difs_assemble_stores_project_scoped_metadata(self, mock_extract_dif_kind):
        files = {}
        for name in ("debug-file", "other-debug-file"):
            data = name.encode()
            checksum = sha1(data, usedforsecurity=False).hexdigest()
            Chunk.objects.create(checksum=checksum, size=len(data), data=data)
            files[checksum] = {"chunks": [checksum], "debug_id": str(uuid4()), "name": name}
        mock_extract_dif_kind.return_value = "dbg"

        response = self.client.post(
            f"/api/0/projects/anyorg/{self.project.slug}/files/difs/assemble/",
            json.dumps(files),
            content_type="application/json",
            headers=self.token_headers,
        )

        self.assertEqual(200, response.status_code)
        for info in files.values():
            metadata = FileMetadata.objects.get(debug_id=info["debug_id"], file_type="dbg")
            self.assertEqual(self.project, metadata.project)
            self.assertEqual(info["name"], metadata.file.filename)

    def test_difs_assemble_source_bundle(self):
        debug_id = uuid4()
        bundle = BytesIO()
        bundle.write(b"SYSB\x02\x00\x00\x00")
        with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps({
                "debug_id": str(debug_id),
                "files": {"files/src/main.c": {"type": "source", "path": "/src/main.c"}},
            }))
            zf.writestr("files/src/main.c", b"int main(void) { return 0; }\n")

        data = bundle.getvalue()
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=checksum, size=len(data), data=data)

        response = self.client.post(
            f"/api/0/projects/anyorg/{self.project.slug}/files/difs/assemble/",
            json.dumps({
                checksum: {"chunks": [checksum], "debug_id": str(debug_id), "name": "example.src.zip"},
            }),
            content_type="application/json",
            headers=self.token_headers,
        )

        self.assertEqual(200, response.status_code)
        metadata = FileMetadata.objects.get(debug_id=debug_id, file_type="src")
        self.assertEqual(self.project, metadata.project)
        self.assertEqual(data, metadata.file.get_raw_data())

    @patch("files.native.extract_source_context")
    @patch("files.native.symalot.lookup_addresses")
    @patch("files.minidump.symalot.normalize_debug_id")
    def test_minidump_symbolication_uses_project_scoped_debug_files(
        self,
        mock_normalize_debug_id,
        mock_lookup_addresses,
        mock_extract_source_context,
    ):
        debug_id = uuid4()
        other_project = Project.objects.create(name="other")
        dbg_file = File.objects.create(checksum="d" * 40, filename="debug-file", size=0, data=b"debug")
        bundle = BytesIO()
        with ZipFile(bundle, "w") as zf:
            zf.writestr("other.c", "source")
        src_file = File.objects.create(checksum="e" * 40, filename="source-bundle", size=0, data=bundle.getvalue())

        FileMetadata.objects.create(project=other_project, debug_id=debug_id, file_type="dbg", file=dbg_file)
        FileMetadata.objects.create(project=other_project, debug_id=debug_id, file_type="src", file=src_file)

        line_info = SimpleNamespace(function_name="otherFunction", filename="other.c", line=7)
        mock_normalize_debug_id.return_value = str(debug_id)
        mock_lookup_addresses.return_value = [[line_info]]
        mock_extract_source_context.return_value = (["pre"], "context", ["post"])

        module = SimpleNamespace(addr=1000, size=100, debug_id="breakpad-debug-id")
        frame = SimpleNamespace(instruction=1010)
        thread = SimpleNamespace(thread_id=1, frames=[frame])
        process_state = SimpleNamespace(
            modules=[module],
            threads=[thread],
            requesting_thread=0,
        )

        # Positive case: the debug files work for the project they were uploaded to.
        threads = event_threads_for_process_state(process_state, other_project)
        rendered_frame = threads[0]["stacktrace"]["frames"][0]
        self.assertEqual("otherFunction", rendered_frame["function"])
        self.assertEqual("other.c", rendered_frame["filename"])
        self.assertEqual(7, rendered_frame["lineno"])
        self.assertEqual("context", rendered_frame["context_line"])

        # Negative case: the same debug ID does not resolve across project boundaries.
        mock_lookup_addresses.reset_mock()
        mock_extract_source_context.reset_mock()

        threads = event_threads_for_process_state(process_state, self.project)
        rendered_frame = threads[0]["stacktrace"]["frames"][0]
        self.assertEqual({"instruction_addr": "0x3f2"}, rendered_frame)
        mock_lookup_addresses.assert_not_called()
        mock_extract_source_context.assert_not_called()

    @tag("samples")
    def test_assemble_artifact_bundle(self):
        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")
        event_samples = [SAMPLES_DIR + fn for fn in [
            "/bugsink/uglifyjs-minified-sourcemaps-in-bundle.json",
            "/bugsink/uglifyjs-minified-sourcemaps-in-bundle-multi-file.json",
            ]]

        artifact_bundles = glob(SAMPLES_DIR + "/*/artifact_bundles/*.zip")

        if len(artifact_bundles) != 2:
            raise Exception(f"Not all artifact bundles found in {SAMPLES_DIR}; I insist on having some to test with.")

        for filename in artifact_bundles:
            with open(filename, 'rb') as f:
                data = f.read()

            checksum = os.path.basename(filename).split(".")[0]

            gzipped_file = BytesIO(gzip.compress(data))
            gzipped_file.name = checksum

            # 1. chunk-upload
            response = self.client.post(
                "/api/0/organizations/anyorg/chunk-upload/",
                data={"file_gzip": gzipped_file},
                headers=self.token_headers,
            )

            self.assertEqual(
                200, response.status_code, "Error in %s: %s" % (
                    filename, response.content if response.status_code != 302 else response.url))

            # 2. artifactbundle/assemble
            data = {
                "checksum": checksum,
                "chunks": [
                    checksum,  # single-chunk upload, so this works
                ],
                "projects": [
                    self.project.slug
                ]
            }

            response = self.client.post(
                "/api/0/organizations/anyorg/artifactbundle/assemble/",
                json.dumps(data),
                content_type="application/json",
                headers=self.token_headers,
            )

            self.assertEqual(
                200, response.status_code, "Error in %s: %s" % (
                    filename, response.content if response.status_code != 302 else response.url))

        sentry_auth_header = get_header_value(f"http://{ self.project.sentry_key }@hostisignored/{ self.project.id }")
        for filename in event_samples:
            # minimal assertions on correctness in this loop; this will be caught by our general sample-testing
            with open(filename) as f:
                data = json.loads(f.read())

            response = self.client.post(
                f"/api/{ self.project.id }/store/",
                json.dumps(data),
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
            )
            self.assertEqual(
                200, response.status_code, "Error in %s: %s" % (
                    filename, response.content if response.status_code != 302 else response.url))

        for event_id, key_phrase in [
                ("af4d4093e2d548bea61683abecb8ee95", '<span class="font-bold">captureException.js</span> in <span class="font-bold">foo</span> line <span class="font-bold">15:5</span>'),  # noqa
                ("ed483af389554d9cac475049ed9f560f", '<span class="font-bold">captureException.js</span> in <span class="font-bold">foo</span> line <span class="font-bold">10:5</span>'),  # noqa
                    ]:

            event = Event.objects.get(event_id=event_id)

            url = f'/issues/issue/{ event.issue.id }/event/{ event.id }/'
            try:
                response = self.client.get(url)

                self.assertEqual(
                    200, response.status_code, response.content if response.status_code != 302 else response.url)

                self.assertTrue(key_phrase in response.content.decode('utf-8'))

            except Exception as e:
                # we want to know _which_ event failed, hence the raise-from-e here
                raise AssertionError("Error rendering event %s" % event.event_id) from e

    @tag("samples")
    def test_assemble_artifact_bundle_small_chunks(self):
        # Copy-paste of test_assemble_artifact_bundle, but checking _only_ that bundle assembly works with small chunks.
        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")

        filename = SAMPLES_DIR + "/bugsink/artifact_bundles/51a5a327666cf1d11e23adfd55c3becad27ae769.zip"
        with open(filename, 'rb') as f:
            all_data = f.read()

        seen_checksums = []
        for data in batched(all_data, len(all_data) // 10):
            data = bytes(data)
            checksum = sha1(data).hexdigest()

            gzipped_file = BytesIO(gzip.compress(data))
            gzipped_file.name = checksum

            # 1. chunk-upload
            response = self.client.post(
                "/api/0/organizations/anyorg/chunk-upload/",
                data={"file_gzip": gzipped_file},
                headers=self.token_headers,
            )

            self.assertEqual(
                200, response.status_code, "Error in %s: %s" % (
                    filename, response.content if response.status_code != 302 else response.url))

            seen_checksums.append(checksum)

        checksum = os.path.basename(filename).split(".")[0]

        # 2. artifactbundle/assemble
        data = {
            "checksum": checksum,
            "chunks": seen_checksums,
            "projects": [
                self.project.slug
            ]
        }

        response = self.client.post(
            "/api/0/organizations/anyorg/artifactbundle/assemble/",
            json.dumps(data),
            content_type="application/json",
            headers=self.token_headers,
        )

        self.assertEqual(
            200, response.status_code, "Error in %s: %s" % (
                filename, response.content if response.status_code != 302 else response.url))


class ChunkStorageTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.TemporaryDirectory()
        self.chunk_path = Path(self.tempdir.name, "chunks")
        self.chunk_path.mkdir()
        storages = get_test_object_storages(self.chunk_path, True, object_kind="chunk")
        storages.update(get_test_object_storages(Path(self.tempdir.name, "files"), True))
        self.storage_override = override_object_storages(storages)
        self.storage_override.__enter__()

    def tearDown(self):
        self.storage_override.__exit__(None, None, None)
        self.tempdir.cleanup()
        super().tearDown()

    def test_chunk_upload_to_object_storage(self):
        token = AuthToken.objects.create(debug_files_upload=True)
        for field in ("file", "file_gzip"):
            with self.subTest(field=field):
                data = field.encode() + b" chunk contents"
                checksum = sha1(data, usedforsecurity=False).hexdigest()
                for _ in range(2):
                    upload = BytesIO(gzip.compress(data) if field == "file_gzip" else data)
                    upload.name = checksum
                    response = self.client.post(
                        "/api/0/organizations/anyorg/chunk-upload/",
                        data={field: upload},
                        headers={"Authorization": f"Bearer {token.token}"},
                    )
                    self.assertEqual(200, response.status_code)

                chunk = Chunk.objects.get(checksum=checksum)
                self.assertEqual("local", chunk.storage_backend)
                self.assertEqual(b"", chunk.data)
                self.assertEqual(len(data), chunk.size)
                self.assertEqual(data, chunk.get_raw_data())
                self.assertEqual(data, (self.chunk_path / checksum).read_bytes())

    def test_assemble_file_from_db_and_object_storage_chunks(self):
        old_data, new_data = b"old chunk", b"new chunk"
        old_checksum = sha1(old_data, usedforsecurity=False).hexdigest()
        new_checksum = sha1(new_data, usedforsecurity=False).hexdigest()
        Chunk.objects.create(checksum=old_checksum, size=len(old_data), data=old_data)
        data = new_data + old_data + new_data
        checksum = sha1(data, usedforsecurity=False).hexdigest()

        create_chunk(new_checksum, new_data)
        file, created = assemble_file(
            checksum, [new_checksum, old_checksum, new_checksum], filename="mixed.txt")

        self.assertTrue(created)
        self.assertEqual("local", file.storage_backend)
        self.assertEqual(data, file.get_raw_data())
        self.assertEqual(2, Chunk.objects.count())

    def test_create_chunk_does_not_rewrite_existing_db_chunk(self):
        data = b"existing"
        checksum = sha1(data, usedforsecurity=False).hexdigest()
        existing = Chunk.objects.create(checksum=checksum, size=len(data), data=data)

        chunk, created = create_chunk(checksum, data)

        self.assertFalse(created)
        self.assertEqual(existing.id, chunk.id)
        self.assertIsNone(chunk.storage_backend)
        self.assertEqual(data, chunk.get_raw_data())
        self.assertEqual([], list(self.chunk_path.iterdir()))

    def test_failed_chunk_storage_write_rolls_back_chunk(self):
        with patch("files.tasks.write_to_storage", side_effect=OSError("write failed")):
            with self.assertRaisesMessage(OSError, "write failed"):
                create_chunk("a" * 40, b"chunk")

        self.assertFalse(Chunk.objects.exists())

    def test_external_chunk_cleanup_expires_old_chunks_and_keeps_recent_chunks(self):
        old, _ = create_chunk("a" * 40, b"old")
        recent, _ = create_chunk("b" * 40, b"recent")
        Chunk.objects.filter(id=old.id).update(created_at=timezone.now() - timedelta(days=2))

        vacuum_files_sync()

        self.assertFalse(Chunk.objects.filter(id=old.id).exists())
        self.assertFalse((self.chunk_path / old.checksum).exists())
        self.assertEqual(b"recent", recent.get_raw_data())

    def test_external_chunk_instance_cleanup_waits_for_commit(self):
        chunk, _ = create_chunk("a" * 40, b"chunk")
        path = self.chunk_path / chunk.checksum

        with immediate_atomic():
            chunk.delete()
            self.assertTrue(path.exists())

        self.assertFalse(path.exists())

    def test_external_chunk_queryset_cleanup_is_not_run_on_rollback(self):
        chunk, _ = create_chunk("a" * 40, b"chunk")

        with self.assertRaisesMessage(ValueError, "rollback"):
            with immediate_atomic():
                Chunk.objects.filter(id=chunk.id).delete()
                raise ValueError("rollback")

        self.assertTrue(Chunk.objects.filter(id=chunk.id).exists())
        self.assertEqual(b"chunk", chunk.get_raw_data())


class EnterContextMixin:
    # https://docs.python.org/3.11/library/unittest.html#unittest.TestCase.enterContext but we support 3.10 too
    def enterContext(self, cm):
        result = cm.__enter__()

        def _exit(exc_type=None, exc=None, tb=None):
            cm.__exit__(exc_type, exc, tb)

        self.addCleanup(_exit)
        return result


class SentryCLITest(EnterContextMixin, LiveServerTestCase):
    # Test uploads with the actual Rust sentry-cli and JavaScript sentry client, including assembly and metadata.

    def setUp(self):
        super().setUp()
        auth = AuthToken.objects.create(description="test token", debug_files_upload=True)
        self.token = auth.token
        self.project = Project.objects.create(name="test")

        self.enterContext(bugsink_override_settings(
            BASE_URL="http://unreachable.invalid", UPLOAD_BASE_URL=self.live_server_url))

        # propagate exceptions so that we get the errors "from inside the server" instead of just sentry-cli reporting
        # about a 500 error (the setting just makes it end up on the output, it does not actually "escape" in such a
        # way that it fails the test itself (but sentry-cli will fail so we get both).
        self.enterContext(override_settings(DEBUG_PROPAGATE_EXCEPTIONS=True))
        self.tempdir = self.enterContext(tempfile.TemporaryDirectory())

    def _run(self, args, expect_success=True):
        sp = subprocess.run(
            args,
            cwd=self.tempdir,
            env={
                "SENTRY_AUTH_TOKEN": self.token,
                "HOME": str(self.tempdir),  # avoid reading any config from the user's real home dir
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # merge stderr into stdout so we can see it in test failures
        )
        output = sp.stdout.decode('utf-8')
        if expect_success and sp.returncode != 0:
            raise Exception(f"Command {args} failed with output:\n{output}")
        if not expect_success and sp.returncode == 0:
            raise Exception(f"Command {args} unexpectedly succeeded with output:\n{output}")
        return output

    def test_sentry_cli_upload(self):
        # Test-the-test (these things should live in your env, as per requirements.development.txt)
        sentry_cli = shutil.which("sentry-cli")
        identity = shutil.which("identity-sourcemap")
        assert sentry_cli, "sentry-cli not found on PATH (venv?)"
        assert identity, "identity-sourcemap not found on PATH (pip install ecma426)"

        ptempdir = Path(self.tempdir)
        js_path = ptempdir / "captureException.js"
        map_path = ptempdir / "captureException.js.map"

        js_path.write_text(MINIMAL_JS, encoding="utf-8")

        # generate sourcemap with identity-sourcemap
        self._run([identity, str(js_path)])
        assert map_path.exists(), "identity-sourcemap did not produce captureException.js.map"

        # sentry-cli sourcemaps inject
        self._run([sentry_cli, "sourcemaps", "inject", str(js_path), str(map_path)])

        injected_js = js_path.read_text(encoding="utf-8")
        assert "debugId=" in injected_js, injected_js[-500:]

        sourcemap = json.loads(map_path.read_text(encoding="utf-8"))
        debug_id = sourcemap.get("debugId") or sourcemap.get("debug_id")
        assert debug_id is not None, sourcemap.keys()

        # sentry-cli sourcemaps upload
        self._run([
            sentry_cli,
            "--log-level=debug",
            "--url",
            self.live_server_url,
            "sourcemaps",
            "--org",
            "bugsinkhasnoorgs",
            "--project",
            self.project.slug,
            "upload",
            str(map_path),
        ])

        self.assertEqual(2, File.objects.count())
        self.assertTrue(File.objects.filter(filename="captureException.js.map").exists())
        self.assertTrue(File.objects.filter(filename__endswith=".zip").exists())

        self.assertEqual(
            str(UUID(debug_id)),
            FileMetadata.objects.get(file__filename="captureException.js.map").debug_id)
        self.assertEqual(self.project, FileMetadata.objects.get(file__filename="captureException.js.map").project)

        # sentry-cli sourcemaps upload with bogus project
        output = self._run([
            sentry_cli,
            "--log-level=debug",
            "--url",
            self.live_server_url,
            "sourcemaps",
            "--org",
            "bugsinkhasnoorgs",
            "--project",
            "intentionallynonexistentproject",
            "upload",
            str(map_path),
        ], expect_success=False)
        self.assertIn("Unknown project(s): intentionallynonexistentproject", output)

        # sentry-cli sourcemaps upload with multiple projects
        other_project = Project.objects.create(name="other")
        self._run([
            sentry_cli,
            "--log-level=debug",
            "--url",
            self.live_server_url,
            "sourcemaps",
            "--org",
            "bugsinkhasnoorgs",
            "--project",
            self.project.slug,
            "--project",
            other_project.slug,
            "upload",
            str(map_path),
        ])

        self.assertEqual(
            {self.project.id, other_project.id},
            set(
                FileMetadata.objects
                .filter(file__filename="captureException.js.map")
                .values_list("project", flat=True)
            ),
        )

    @tag("non-python-deps")
    def test_sentry_js_upload(self):
        node = shutil.which("node")
        sentry = shutil.which("sentry")
        identity = shutil.which("identity-sourcemap")
        assert node and sentry, "Install Node.js and the JavaScript sentry client as described in CONTRIBUTING.md"
        assert identity, "identity-sourcemap not found on PATH (pip install ecma426)"

        js_path = Path(self.tempdir) / "captureException.js"
        map_path = js_path.with_suffix(".js.map")
        js_path.write_text(MINIMAL_JS, encoding="utf-8")
        self._run([identity, str(js_path)])

        # Use the same SDK entry point as @sentry/bundler-plugins, rather than the Rust CLI wrapper.
        sdk_path = Path(sentry).resolve().with_name("index.cjs")
        self._run([node, "--eval", """
            const { createSentrySDK } = require(process.argv[1]);
            const sdk = createSentrySDK({
                url: process.argv[2], org: 'bugsinkhasnoorgs', project: process.argv[3],
                token: process.env.SENTRY_AUTH_TOKEN,
            });
            (async () => {
                await sdk.sourcemap.inject({ directory: process.cwd() });
                await sdk.sourcemap.upload({ directory: process.cwd() });
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(sdk_path), self.live_server_url, self.project.slug])

        sourcemap = json.loads(map_path.read_text(encoding="utf-8"))
        debug_id = sourcemap.get("debugId") or sourcemap.get("debug_id")
        self.assertIsNotNone(debug_id)
        self.assertEqual(3, File.objects.count())
        self.assertTrue(File.objects.filter(filename="captureException.js").exists())
        self.assertTrue(File.objects.filter(filename__endswith=".zip").exists())
        metadata = FileMetadata.objects.get(file__filename="captureException.js.map")
        self.assertEqual(str(UUID(debug_id)), metadata.debug_id)
        self.assertEqual(self.project, metadata.project)


MINIMAL_JS = """\
function bar() {
Sentry.captureException(new Error("Test Error"));
}

function foo() {
bar();
}

function captureException() {
foo();
}
"""

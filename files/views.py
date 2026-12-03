import json
from hashlib import sha1
from zlib_rust.gzip import GzipFile
from io import BytesIO
import logging
import symalot

from django.http import JsonResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth.decorators import user_passes_test
from django.http import Http404
from django.utils import timezone
from django.utils.http import content_disposition_header
from rest_framework.exceptions import PermissionDenied

from sentry.assemble import ChunkFileState

from bugsink.app_settings import get_settings
from bugsink.api_capabilities import required_capability
from bugsink.api_authorization import enforce_project_boundness, enforce_user_boundness_for_project
from bugsink.authentication import get_token_for_authentication
from bugsink.transaction import durable_atomic, immediate_atomic, delay_on_commit
from bugsink.query_checks import ignore_n_plus_one
from bugsink.utils import assert_
from bugsink.streams import handle_request_content_encoding, copy_stream_limited, MaxLengthExceeded
from projects.models import Project

from .models import ASSEMBLY_ERROR_MAX_AGE, ArtifactBundleAssembly, Chunk, DifAssembly, File
from .tasks import assemble_artifact_bundle, assemble_dif, create_chunk

logger = logging.getLogger("bugsink.api")


_KIBIBYTE = 1024
_MEBIBYTE = 1024 * _KIBIBYTE
CHUNK_UPLOAD_SIZE = 2 * _MEBIBYTE
CHUNKS_PER_REQUEST = 1
PROJECT_REQUIRED_MESSAGE = (
    "Starting with Bugsink 2.2.0, sourcemap uploads must name existing Bugsink project slugs. "
    "Use sentry-cli --project <project-slug>."
)


def get_chunk_upload_settings(request, organization_slug):
    # Sentry / Sentry-CLI has a whole bunch of logic surrounding URLs. Replicating all of that doesn't make it past
    # Bugsink's cost/benefit-analysis. We return an absolute URL because some upload clients require it (#612).
    # UPLOAD_BASE_URL explicitly selects a different address when upload clients cannot reach BASE_URL.
    #
    # https://github.com/getsentry/sentry/pull/7095/files <= upload-url-prefix: introduced, but rationale not explained
    #
    # 2 more starting points for the whole "relative" idea
    # * https://github.com/getsentry/sentry-cli/issues/839
    # * https://github.com/getsentry/sentry/pull/29347
    base_url = get_settings().UPLOAD_BASE_URL or get_settings().BASE_URL
    url = base_url + "/api/0/organizations/" + organization_slug + "/chunk-upload/"

    return JsonResponse({
        "url": url,

        # We pick a "somewhat arbitrary" value between 1MiB and 16MiB to balance between "works reliably" and "lower
        # overhead", erring on the "works reliably" side of that spectrum. There's really no lower bound technically,
        # I've played with 32-byte requests.
        # note: sentry-cli <= v2.39.1 requires a power of 2 here.
        # chunkSize == maxRequestSize per the comments on `chunksPerRequest: 1`.
        "chunkSize": CHUNK_UPLOAD_SIZE,
        "maxRequestSize": CHUNK_UPLOAD_SIZE,

        # The limit here is _actually storing this_. For now "just picking a high limit" assuming that we'll have decent
        # storage (#151) for the files eventually.
        "maxFileSize": get_settings().MAX_FILE_SIZE,

        # In our current setup increasing concurrency doesn't help (single-writer architecture) while coming at the cost
        # of potential reliability issues. Current codebase has works just fine with it _in principle_ (tested by
        # setting concurrency=10, chunkSize=32, maxRequestSize=32 and adding a sleep(random(..)) in chunk_upload (right
        # before return, and seeing that sentry-cli fires a bunch of things in parallel and artifact_bundle_assemble as
        # a final step.
        "concurrency": 1,

        # There _may_ be good reasons to support multiple chunks per request, but I haven't found a reason to
        # distinguish between chunkSize and maxRequestSize yet, so I'd rather keep them synced for easier reasoning.
        # Current codebase has been observed to work just fine with it though (tested w/ chunkSize=32 and
        # chunksPerRequest=100 and seeing sentry-cli do a single request with many small chunks).
        "chunksPerRequest": CHUNKS_PER_REQUEST,

        "hashAlgorithm": "sha1",
        "compression": ["gzip"],

        "accept": [
            # I don't claim to fully understand how the sentry-cli switches based on these advertised capabilities, but
            # the list below works for now. Any understanding that I did gain is documented.
            # for a full list of types we _could_ accept, see src/sentry/api/endpoints/chunk.py
            #

            # If the below is off, sentry-cli complains "A release slug is required". Because release-less artifacts are
            # actually the simpler thing, that's undesirable. Other consequences of turning it on have not been charted
            # yet.
            "release_files",

            # on second reading I would say: this is "actual source code", but I did not check yet and "don't touch it"
            # (even though we don't actually have an implementation for sources yet)
            "sources",

            # https://github.com/getsentry/sentry/discussions/46967
            # artifact_bundles is a concept originating from sentry that uses debug_ids to link maps & sources. Despite
            # it being relatively new, it's my _first_ target for getting sourcemaps to work, because it's actually the
            # most simple and reliable thing (uuid, bidirectional mapping)
            "artifact_bundles",

            # AFAIU the only thing _v2 would signify is the ability to "Implement de-duplication with chunking in the
            # assemble endpoint for artifact bundles (#51224)". Which is needlessly complex from my point of view.
            # "artifact_bundles_v2",

            # the rest of the options are below:
            "debug_files",
            # "release_files",
            # "pdbs",
            # "bcsymbolmaps",
            # "il2cpp",
            # "portablepdbs",
            # "artifact_bundles",
            # "proguard",
        ]
    })


def requires_auth_token(capability, methods):
    """Require an API token with the given capability for the declared HTTP methods."""

    def decorator(view_function):
        # Returning {"error": "..."} with status 401 preserves the existing API response shape; plain Django has no
        # authentication exception which produces that response for us.
        def first_require_auth_token(request, *args, **kwargs):
            header_value = request.META.get("HTTP_AUTHORIZATION")
            if not header_value:
                return JsonResponse({"error": "Authorization header not found"}, status=401)

            header_values = header_value.split()

            if len(header_values) != 2:
                return JsonResponse(
                    {"error": "Expecting 'Authorization: Bearer abc123...' but got '%s'" % header_value}, status=401)

            the_word_bearer, token = header_values

            token = get_token_for_authentication(token)
            if token is None:
                return JsonResponse({"error": "Invalid token"}, status=401)
            if capability not in token.capabilities:
                return JsonResponse(
                    {"error": "This token does not have the required capability: %s." % capability}, status=403)

            # Resource-specific user-bound checks are the responsibility of the view, which receives the token here.
            request.auth_token = token
            try:
                return view_function(request, *args, **kwargs)
            except PermissionDenied as error:
                return JsonResponse({"error": error.detail}, status=403)

        first_require_auth_token.__name__ = view_function.__name__
        view = required_capability(capability, methods=methods)(first_require_auth_token)
        view._required_capability_enforcer = requires_auth_token  # used in tests only
        return view

    return decorator


def get_artifact_bundle_projects(data):
    project_slugs = data.get("projects") or []
    if not isinstance(project_slugs, list):
        return None, PROJECT_REQUIRED_MESSAGE

    if not project_slugs:
        return None, PROJECT_REQUIRED_MESSAGE

    projects = list(Project.objects.filter(slug__in=project_slugs, is_deleted=False))
    projects_by_slug = {project.slug: project for project in projects}
    unknown_slugs = sorted(set(project_slugs) - set(projects_by_slug))
    if unknown_slugs:
        return None, PROJECT_REQUIRED_MESSAGE + " Unknown project(s): %s." % ", ".join(unknown_slugs)

    return [projects_by_slug[slug] for slug in dict.fromkeys(project_slugs)], None


def get_and_renew_available_chunk_checksums(checksums):
    now = timezone.now()

    with immediate_atomic():
        chunks = Chunk.objects.filter(checksum__in=checksums)
        available_checksums = set(chunks.values_list("checksum", flat=True))
        chunks.update(created_at=now)  # mis-abuse created_at as updated_at to avoid adding a field for little gain

    return available_checksums


@csrf_exempt
@requires_auth_token("debug-files:upload", methods=["GET", "POST"])
def chunk_upload(request, organization_slug):
    # Bugsink has a single-organization model; we simply ignore organization_slug
    # Chunks are projectless until assembly, so project boundness is enforced only when a project is supplied there.
    if request.auth_token.is_user_bound and request.auth_token.is_project_bound:
        enforce_user_boundness_for_project(
            request.auth_token,
            "debug-files:upload",
            request.auth_token.project,
        )

    if request.method == "GET":
        # a GET at this endpoint returns a dict of settings that the CLI takes into account when uploading
        return get_chunk_upload_settings(request, organization_slug)

    assert_(CHUNKS_PER_REQUEST == 1, "The upload handler processes at most one chunk.")
    plain_chunks = request.FILES.getlist("file")
    gzip_chunks = request.FILES.getlist("file_gzip")
    chunk_count = len(plain_chunks) + len(gzip_chunks)
    if chunk_count > CHUNKS_PER_REQUEST:
        return JsonResponse({"error": f"Too many chunks; chunksPerRequest is {CHUNKS_PER_REQUEST}."}, status=413)

    # POST: upload (full-size) "chunks" and store them as Chunk objects; file.name whould be the sha1 of the content.
    try:
        # "file" and "file_gzip" are both possible multi-value keys for uploading (with associated semantics each)
        if plain_chunks:
            chunk = plain_chunks[0]
            output_stream = BytesIO()
            copy_stream_limited(
                chunk,
                output_stream,
                max_bytes=CHUNK_UPLOAD_SIZE,
                reason=f"chunk upload size: {CHUNK_UPLOAD_SIZE}",
            )
            data = output_stream.getvalue()

            # usedforsecurity=False: sha1 is not used cryptographically, and it's part of the protocol, so we use it
            # as is.
            if sha1(data, usedforsecurity=False).hexdigest() != chunk.name:
                raise Exception("checksum mismatch")

            create_chunk(chunk.name, data)

        elif gzip_chunks:
            chunk = gzip_chunks[0]
            output_stream = BytesIO()
            with GzipFile(fileobj=chunk, mode="rb") as gzip_stream:
                copy_stream_limited(
                    gzip_stream,
                    output_stream,
                    max_bytes=CHUNK_UPLOAD_SIZE,
                    reason=f"chunk upload size: {CHUNK_UPLOAD_SIZE}",
                )
            data = output_stream.getvalue()

            if sha1(data, usedforsecurity=False).hexdigest() != chunk.name:
                raise Exception("checksum mismatch")

            create_chunk(chunk.name, data)
    except MaxLengthExceeded as e:
        return JsonResponse({"error": str(e)}, status=413)

    return HttpResponse()


@csrf_exempt  # we're in API context here; this could potentially be pulled up to a higher level though
@requires_auth_token("debug-files:upload", methods=["POST"])
def artifact_bundle_assemble(request, organization_slug):
    # Bugsink has a single-organization model; we simply ignore organization_slug

    # NOTE a JSON-schema for this endpoint is available under Apache 2 license (2 year anniversary rule) at
    # https://github.com/getsentry/sentry/blob/8df7543848b4/src/sentry/api/endpoints/organization_artifactbundle_assemble.py#L24
    # (not worth the trouble of extracting right now, since our /sentry dir contains BSD-3 licensed code (2019 version)

    data = json.loads(request.body)
    checksum = data["checksum"]
    chunk_checksums = data["chunks"]
    projects, error = get_artifact_bundle_projects(data)
    if error is not None:
        logger.warning("Rejected artifact bundle: project slug is missing or does not match an existing project.")
        return JsonResponse({"error": error}, status=400)

    # Deferred per-project authorization queries: K3 in bugsink/query_check_notes.md.
    with ignore_n_plus_one():
        for project in projects:
            enforce_project_boundness(request.auth_token, project)
            enforce_user_boundness_for_project(request.auth_token, "debug-files:upload", project)

    # sentry-cli >= 3.x calls this endpoint before uploading chunks (to learn which ones are missing), then uploads
    # only the missing chunks, and then polls this endpoint again. We must return the actual missing chunks; returning
    # an empty list causes sentry-cli 3.x to skip uploading, and the subsequent assembly fails with a KeyError.

    available_checksums = get_and_renew_available_chunk_checksums(chunk_checksums)
    missing_chunks = [c for c in chunk_checksums if c not in available_checksums]
    if missing_chunks:
        return JsonResponse({"state": ChunkFileState.NOT_FOUND, "missingChunks": missing_chunks})

    with immediate_atomic():
        ArtifactBundleAssembly.objects.filter(
            project__in=projects, checksum=checksum,
            state=ChunkFileState.ERROR, error_at__lt=timezone.now() - ASSEMBLY_ERROR_MAX_AGE,
        ).delete()
        assemblies = []
        new_project_ids = []
        # Deferred per-project assembly lookups: K2 in bugsink/query_check_notes.md.
        with ignore_n_plus_one():
            for project in projects:
                assembly, created = ArtifactBundleAssembly.objects.get_or_create(
                    project=project,
                    checksum=checksum,
                )
                assemblies.append(assembly)
                if created:
                    new_project_ids.append(project.id)

        if new_project_ids:
            delay_on_commit(assemble_artifact_bundle, checksum, chunk_checksums, new_project_ids)

    if any(assembly.state == ChunkFileState.ERROR for assembly in assemblies):
        assembly = next(assembly for assembly in assemblies if assembly.state == ChunkFileState.ERROR)
    elif any(assembly.state == ChunkFileState.CREATED for assembly in assemblies):
        assembly = next(assembly for assembly in assemblies if assembly.state == ChunkFileState.CREATED)
    elif any(assembly.state == ChunkFileState.ASSEMBLING for assembly in assemblies):
        assembly = next(assembly for assembly in assemblies if assembly.state == ChunkFileState.ASSEMBLING)
    else:
        assembly = assemblies[0]

    response = {"state": assembly.state, "missingChunks": []}
    if assembly.detail:
        response["detail"] = assembly.detail
    return JsonResponse(response)


@csrf_exempt  # we're in API context here; this could potentially be pulled up to a higher level though
@requires_auth_token("debug-files:upload", methods=["POST"])
def difs_assemble(request, organization_slug, project_slug):
    if not get_settings().FEATURE_MINIDUMPS:
        return JsonResponse({"detail": "minidumps not enabled"}, status=404)

    project = Project.objects.filter(slug=project_slug, is_deleted=False).first()
    if project is None:
        return JsonResponse({"detail": "Project not found: %s" % project_slug}, status=404)
    enforce_project_boundness(request.auth_token, project)
    enforce_user_boundness_for_project(request.auth_token, "debug-files:upload", project)

    data = json.loads(request.body)
    try:
        # TODO : .get implies "no debug_id", but in that case it's useless
        debug_ids = {
            checksum: symalot.normalize_debug_id(info["debug_id"]) if info.get("debug_id") is not None else None
            for checksum, info in data.items()
        }
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"detail": "Invalid debug ID"}, status=400)

    file_checksums = set(data.keys())

    # Use values_list("checksum") so this existence check doesn't load File.data into memory.
    existing_files = set(File.objects.filter(checksum__in=file_checksums).values_list("checksum", flat=True))
    with immediate_atomic():
        DifAssembly.objects.filter(
            project=project, checksum__in=file_checksums,
            state=ChunkFileState.ERROR, error_at__lt=timezone.now() - ASSEMBLY_ERROR_MAX_AGE,
        ).delete()
        assemblies = {
            (assembly.checksum, assembly.debug_id): assembly
            for assembly in DifAssembly.objects.filter(project=project, checksum__in=file_checksums)
        }

    all_requested_chunks = {
        chunk
        for file_info in data.values()
        for chunk in file_info.get("chunks", [])
    }

    available_chunks = get_and_renew_available_chunk_checksums(all_requested_chunks)

    response = {}

    for file_checksum, file_info in data.items():
        debug_id = debug_ids[file_checksum]
        assembly = assemblies.get((file_checksum, debug_id))
        file_chunks = file_info.get("chunks", [])

        if assembly is None and file_checksum not in existing_files:

            # the sentry-cli sends an empty "chunks" list when just polling for file existence; since we already handled
            # the case of existing files above, we can simply return NOT_FOUND here.
            if not file_chunks:
                response[file_checksum] = {
                    "state": ChunkFileState.NOT_FOUND,
                    "missingChunks": [],
                }
                continue

            missing_chunks = [c for c in file_chunks if c not in available_chunks]
            if missing_chunks:
                response[file_checksum] = {
                    "state": ChunkFileState.NOT_FOUND,
                    "missingChunks": missing_chunks,
                }
                continue

        if assembly is None:
            # If a post-commit .delay() raises, later callbacks in that commit are skipped.
            # Commit per file so those skipped calls can't leave other files marked as assembling.
            with immediate_atomic():
                with ignore_n_plus_one():
                    assembly, created = DifAssembly.objects.get_or_create(
                        project=project, checksum=file_checksum, debug_id=debug_id)
                if created:
                    delay_on_commit(assemble_dif, assembly.pk, file_chunks, file_info["name"])

        response[file_checksum] = {
            "state": assembly.state,
            "missingChunks": [],
        }
        if assembly.detail:
            response[file_checksum]["detail"] = assembly.detail

    return JsonResponse(response)


@user_passes_test(lambda u: u.is_superuser)
@durable_atomic
def download_file(request, checksum):
    file = File.objects.get(checksum=checksum)
    response = HttpResponse(file.get_raw_data(), content_type="application/octet-stream")
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=file.filename)
    return response


# Note: the below 2 views are not strictly "files" API views, but since the idea of "API Compatibility beyond ingest"
# is basically files-only (and the views below are about API compatibility), they live here.

@csrf_exempt
def api_catch_all(request, subpath):
    # This is a catch-all for unimplemented API endpoints. It logs the request details and raises a 404 (if
    # API_LOG_UNIMPLEMENTED_CALLS is set).

    # the existance of this view (and the associated URL pattern) has the effect of `APPEND_SLASH=False` for our API
    # endpoints, which is a good thing: for API enpoints you generally don't want this kind of magic (explicit breakage
    # is desirable for APIs, and redirects don't even work for POST/PUT data)
    MAX_API_CATCH_ALL_SIZE = 1_000_000  # security and usability meet at this value (or below)
    handle_request_content_encoding(request, MAX_API_CATCH_ALL_SIZE)

    if not get_settings().API_LOG_UNIMPLEMENTED_CALLS:
        raise Http404("Unimplemented API endpoint: /api/" + subpath)

    lines = [
        "Unimplemented API usage:",
        f"  Path:   /api/{subpath}",
        f"  Method: {request.method}",
    ]

    interesting_meta_keys = ["CONTENT_TYPE", "CONTENT_LENGTH", "HTTP_TRANSFER_ENCODING"]
    interesting_headers = {
        k: request.META[k] for k in interesting_meta_keys if k in request.META
    }

    if interesting_headers:
        lines.append("  Headers:")
        for k, v in interesting_headers.items():
            lines.append(f"    {k}: {v}")

    if request.GET:
        lines.append(f"  GET:    {request.GET.dict()}")

    content_type = request.META.get("CONTENT_TYPE", "")
    if content_type == "application/x-www-form-urlencoded" or content_type.startswith("multipart/form-data"):
        try:
            if request.POST:
                lines.append(f"  POST:   {request.POST.dict()}")
            if request.FILES:
                lines.append(f"  FILES:  {[f.name for f in request.FILES.values()]}")
        except MaxLengthExceeded as e:
            return JsonResponse({"detail": str(e)}, status=413)

    else:
        shown_pretty = False
        body = request.read(MAX_API_CATCH_ALL_SIZE)
        decoded = body.decode("utf-8", errors="replace").strip()

        if content_type == "application/json":
            try:
                parsed = json.loads(decoded)
                pretty = json.dumps(parsed, indent=2)
                lines.append("  JSON body:")
                lines.extend(f"    {line}" for line in pretty.splitlines())
                shown_pretty = True
            except json.JSONDecodeError:
                pass

        if not shown_pretty:
            lines.append("  Body:")
            lines.append(f"    {body}")

    logger.info("\n".join(lines))
    raise Http404("Unimplemented API endpoint: /api/" + subpath)


@csrf_exempt
@requires_auth_token("debug-files:upload", methods=["GET"])
def api_root(request):
    # the results of this endpoint mimick what Sentry does for the GET on the /api/0/ path; we simply did a request on
    # their endpoint and hardcoded the result below.

    # This endpoint has some use in that sentry-cli uses it to check for token validity in the `login` flow (see #97)

    # Bugsink currently only has Bugsink-wide tokens (superuser tokens) which best map to "org" tokens. Sentry's
    # org-tokens "currently have a limited set of scopes", in particular they _only_ support 'org:ci' which maps to
    # "Source Map Upload, Release Creation", which is exactly what we allow too.

    # Returning the below for valid tokens makes sentry-cli say "Valid org token", which is great. And our failure for
    # "@requires_auth_token" makes it say "Invalid token" which is also great.
    return JsonResponse({
        "version": "0",
        "auth": {
            "scopes": ["org:ci"]},
        "user": None,
    })

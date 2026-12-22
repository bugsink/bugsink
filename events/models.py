import json
import uuid

from django.db import models
from django.db.utils import IntegrityError
from django.utils.functional import cached_property

from projects.models import Project
from compat.timestamp import parse_timestamp
from bugsink.transaction import delay_on_commit

from issues.utils import get_title_for_exception_type_and_value, LOG_MESSAGE_TYPE

from .retention import get_random_irrelevance
from .storage_registry import get_write_storage, get_storage

from .tasks import delete_event_deps


class Level(models.TextChoices):
    FATAL = "fatal"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    DEBUG = "debug"


def maybe_empty(s):
    return "" if not s else s


def _is_duplicate_event(error):
    diag = getattr(error.__cause__, "diag", None)
    if diag is not None:  # PostgreSQL
        return (diag.sqlstate == "23505" and diag.table_name == "events_event"
                and (diag.constraint_name or "").startswith("events_event_project_id_event_id_"))

    if error.args == ("UNIQUE constraint failed: events_event.project_id, events_event.event_id",):  # SQLite
        return True

    if len(error.args) == 2 and error.args[0] == 1062:  # MySQL / MariaDB duplicate entry
        # The last quoted field is the key name. MySQL includes the table, MariaDB omits it.
        fields = error.args[1].rsplit("'", 2)
        key = "events_event_project_id_event_id_fb2c29a3_uniq"
        return len(fields) == 3 and fields[1] in (key, "events_event." + key)

    return False


def write_to_storage(event_id, parsed_data):
    """
    event_id means event.id, i.e. the internal one. This saves us from thinking about the security implications of
    using an externally provided ID across storage backends.
    """
    # NOTE: we write to the storage backend in the middle of our transaction. In any case, writing before commit is
    # good, because it means we always have event-data for Event objects. In principle this leaves "dangling" data
    # behind; we take that as the better of two evils. I thought briefly about at least pushing the write to near the
    # end of the transaction, but [a] Django has no before_commit hook and [b] most validation actually happens as part
    # of the commit anyway, so it wouldn't help much.
    with get_write_storage().open(event_id, "w") as f:
        json.dump(parsed_data, f)


class Event(models.Model):
    # TODO now that the Tag models are introduced, an number of the below fields are actually already stored as tags.
    # At some point we should decide whether to proceed with "just as tags" or "just in the event table". Will depend on
    # findings about performance (and how generic our solution with tags really is).

    # Lines quotes with ">" are from the following to resources:
    # https://develop.sentry.dev/sdk/event-payloads/ (supposedly more human-readable)
    # https://develop.sentry.dev/sdk/event-payloads/types/ (more up-to-date and complete)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, help_text="Bugsink-internal")

    ingested_at = models.DateTimeField(blank=False, null=False)
    digested_at = models.DateTimeField(db_index=True, blank=False, null=False)  # index for installationwide quota-check
    remote_addr = models.GenericIPAddressField(blank=True, null=True, default=None)

    issue = models.ForeignKey("issues.Issue", blank=False, null=False, on_delete=models.DO_NOTHING)
    grouping = models.ForeignKey("issues.Grouping", blank=False, null=False, on_delete=models.DO_NOTHING)

    # The docs say:
    # > Required. Hexadecimal string representing a uuid4 value. The length is exactly 32 characters. Dashes are not
    # > allowed. Has to be lowercase.
    # But event.schema.json has this anyOf [..] null and only speaks of "it is strongly recommended to generate that
    # uuid4 clientside". In any case, we just rely on the envelope's event_id (required per the envelope spec).
    # Not a primary key: events may be duplicated across projects. (this may actually be a historical mistake, this
    # literally stems from the very first version of the Event model. Presumably anticipating forwarding across projects
    # or similar. One way out of this (and similar notes in issues/views.py) would be introducing a unique index on
    # event_id, but (obviously) not without some migration path.
    event_id = models.UUIDField(primary_key=False, null=False, editable=False, help_text="As per the sent data")
    project = models.ForeignKey(Project, blank=False, null=False, on_delete=models.DO_NOTHING)

    data = models.TextField(blank=False, null=False)

    # > Indicates when the event was created in the Sentry SDK. The format is either a string as defined in RFC 3339 or
    # > a numeric (integer or float) value representing the number of seconds that have elapsed since the Unix epoch.
    timestamp = models.DateTimeField(db_index=True, blank=False, null=False)

    # > A string representing the platform the SDK is submitting from. [..]
    # (the list of supported platforms is ~700 items long, and since we don't actually depend on this value to be any
    # item from that list, we don't force it to be one of them)
    platform = models.CharField(max_length=64, blank=False, null=False)

    # > ### Optional Attributes

    # > The record severity. Defaults to error. The value needs to be one on the supported level string values.
    level = models.CharField(max_length=len("warning"), blank=True, null=False, choices=Level.choices)

    # > The name of the logger which created the record.
    # max_length was deduced from current (late 2023) Sentry's Group model
    logger = models.CharField(max_length=64, blank=True, null=False, default="")  # , db_index=True)

    # > The name of the transaction which caused this exception. For example, in a web app, this might be the route name
    # max_length was deduced from current (late 2023) Sentry's code ("based on the maximum for transactions in relay")
    transaction = models.CharField(max_length=200, blank=True, null=False, default="")

    # Identifies the host from which the event was recorded.
    # https://stackoverflow.com/a/28918017/ says "Code should deal with hostnames up to 255 bytes long;"
    server_name = models.CharField(max_length=255, blank=True, null=False, default="")

    # > The release version of the application. Release versions must be unique across all projects in your
    # > organization. This value can be the git SHA for the given project, or a product identifier with a semantic
    # > version (suggested format my-project-name@1.0.0).
    # max_length was deduced from current (late 2023) Sentry's Transaction model
    release = models.CharField(max_length=250, blank=True, null=False, default="")

    # > Distributions are used to disambiguate build or deployment variants of the same release of an application. For
    # > example, the dist can be the build number of an Xcode build or the version code of an Android build.
    # max_length was deduced from current (late 2023) Sentry's ArtifactBundleFlatFileIndex model
    dist = models.CharField(max_length=64, blank=True, null=False, default="")

    # > The environment name, such as production or staging. The default value should be production.
    # max_length was deduced from current (late 2023) Sentry's GroupRelease model
    environment = models.CharField(max_length=64, blank=True, null=False, default="")

    # > Information about the Sentry SDK that generated this event.
    # max_length: In current (late 2023) Sentry this is implemented as an Interface (data TextField) so no real max
    sdk_name = models.CharField(max_length=255, blank=True, null=False, default="")
    sdk_version = models.CharField(max_length=255, blank=True, null=False, default="")

    # denormalized/cached fields:
    calculated_type = models.CharField(max_length=128, blank=True, null=False, default="")
    calculated_value = models.TextField(max_length=1024, blank=True, null=False, default="")
    # transaction = models.CharField(max_length=200, blank=True, null=False, default="")  defined first-class above
    last_frame_filename = models.CharField(max_length=255, blank=True, null=False, default="")
    last_frame_module = models.CharField(max_length=255, blank=True, null=False, default="")
    last_frame_function = models.CharField(max_length=255, blank=True, null=False, default="")

    # 1-based, because this is mostly for human consumption, and using 0-based internally when we don't actually do
    # anything with this value other than showing it to humans is super-confusing. Sorry Dijkstra!
    digest_order = models.PositiveIntegerField(blank=False, null=False)
    project_digest_order = models.PositiveIntegerField(null=True)

    # irrelevance_for_retention is set on-ingest based on the number of available events for an issue; it is combined
    # with age-based-irrelevance to determine which events will be evicted when retention quota are met.
    irrelevance_for_retention = models.PositiveIntegerField(blank=False, null=False)
    never_evict = models.BooleanField(blank=False, null=False, default=False)

    storage_backend = models.CharField(max_length=255, blank=True, null=True, default=None, editable=False)

    # The following list of attributes are mentioned in the docs but are not attrs on our model (because we don't need
    # them to be [yet]):
    #
    # > Optional. A map or list of tags for this event. Each tag must be less than 200 characters.
    # tags =   # implemented in tags/models.py
    #
    # > A list of relevant modules and their versions.
    # modules =
    #
    # > An arbitrary mapping of additional metadata to store with the event.
    # extra =
    #
    # > A list of strings used to dictate the deduplication of this event.
    # fingerprint
    #
    # (This one is mentioned on https://develop.sentry.dev/sdk/event-payloads/request/)
    # request =

    class Meta:
        unique_together = [
            ("project", "event_id"),  # our main uniqueness constraint as per digestion.
            ("issue", "digest_order"),  # uniqueness, but also: index for sorting (navigation through events per issue)
        ]
        indexes = [
            models.Index(fields=["project", "never_evict", "digested_at", "irrelevance_for_retention"]),  # eviction
            models.Index(fields=["issue", "digested_at"]),  # issue-based check_for_thresholds
            models.Index(fields=["project", "digested_at"]),  # project-wide quota check
            models.Index(fields=["digested_at", "digest_order"]),  # check_for_thresholds, see #322
        ]

    def get_raw_data(self):
        if self.storage_backend is None:
            return self.data

        storage = get_storage(self.storage_backend)
        with storage.open(self.id, "r") as f:
            return f.read()

    def get_parsed_data(self):
        if self.storage_backend is None:
            return json.loads(self.data)

        storage = get_storage(self.storage_backend)
        with storage.open(self.id, "r") as f:
            return json.load(f)

    def get_absolute_url(self):
        return f"/issues/issue/{ self.issue_id }/event/{ self.id }/"

    def get_raw_link(self):
        # for the admin
        return "/events/event/%s/raw/" % self.id

    def get_download_link(self):
        # for the admin
        return "/events/event/%s/download/" % self.id

    def title(self):
        return get_title_for_exception_type_and_value(self.calculated_type, self.calculated_value)

    def is_log_message(self):
        # Ingest derives calculated_type from this event's payload.
        return self.calculated_type == LOG_MESSAGE_TYPE

    @classmethod
    def from_ingested(cls, event_metadata, digested_at, digest_order, project_digest_order, stored_event_count, issue,
                      grouping, parsed_data, denormalized_fields):

        # 'from_ingested' may be a bit of a misnomer... the full 'from_ingested' is done in 'digest_event_atomically'.
        # below at least puts the parsed_data in the right place, and does some of the basic object set up (FKs to other
        # objects etc).

        irrelevance_for_retention = get_random_irrelevance(stored_event_count)

        write_storage = get_write_storage()

        # A note on truncation (max_length): the fields we truncate here are directly from the SDK, so they "should have
        # been" truncated already. But we err on the side of caution: this is the kind of SDK error that we can, and
        # just want to, paper over (it's not worth dropping the event for).
        try:
            event = cls.objects.create(
                event_id=event_metadata["event_id"],  # the metadata is the envelope's event_id, which takes precedence
                project_id=event_metadata["project_id"],
                issue=issue,
                grouping=grouping,
                ingested_at=event_metadata["ingested_at"],
                digested_at=digested_at,
                data=json.dumps(parsed_data) if write_storage is None else "",
                storage_backend=None if write_storage is None else write_storage.name,

                timestamp=parse_timestamp(parsed_data.get("timestamp", event_metadata["ingested_at"])),
                platform=(parsed_data.get("platform") or "other")[:64],

                level=maybe_empty(parsed_data.get("level", "")),
                logger=maybe_empty(parsed_data.get("logger", ""))[:64],
                # transaction=maybe_empty(parsed_data.get("transaction", "")), part of denormalized_fields

                server_name=maybe_empty(parsed_data.get("server_name", ""))[:255],
                release=str(maybe_empty(parsed_data.get("release", "")))[:250],
                dist=maybe_empty(parsed_data.get("dist", ""))[:64],

                environment=maybe_empty(parsed_data.get("environment", ""))[:64],

                sdk_name=maybe_empty(parsed_data.get("sdk", {}).get("name", ""))[:255],
                sdk_version=maybe_empty(parsed_data.get("sdk", {}).get("version", ""))[:255],

                # just getting from the dict would be more precise, since we always add this info, but doing the .get()
                # allows for backwards compatability (digesting events for which the info was not added on-ingest) so
                # we'll take the defensive approach "for now" (until most everyone is on >= 1.7.4)
                remote_addr=event_metadata.get("remote_addr"),

                digest_order=digest_order,
                project_digest_order=project_digest_order,
                irrelevance_for_retention=irrelevance_for_retention,

                **denormalized_fields,
            )
            created = True

            if write_storage is not None:
                write_to_storage(event.id, parsed_data)

            return event, created
        except IntegrityError as e:
            if not _is_duplicate_event(e):
                raise

            return None, False

    @cached_property
    def get_tags(self):
        return list(
            self.tags.all().select_related("value", "value__key").order_by("value__key__key")
        )

    def delete_deferred(self):
        """Schedules deletion of all related objects"""
        # NOTE: for such a small closure, I couldn't be bothered to have an .is_deleted field and deal with it. (the
        # idea being that the deletion will be relatively quick anyway). We still need "something" though, since we've
        # set DO_NOTHING everywhere. An alternative would be the "full inline", i.e. delete everything right in the
        # request w/o any delay. That diverges even more from the approach for Issue/Project, making such things a
        # "design decision needed". Maybe if we get more `delete_deferred` impls. we'll have a bit more info to figure
        # out if we can harmonize on (e.g.) 2 approaches.
        delay_on_commit(delete_event_deps, str(self.project_id), str(self.id))


class InstallationEventCountsPerHour(models.Model):
    bucket = models.DateTimeField(unique=True)  # unique index supports installation usage range sums
    count = models.PositiveIntegerField(default=0)


class ProjectEventCountsPerHour(models.Model):
    project = models.ForeignKey(Project, blank=False, null=False, on_delete=models.DO_NOTHING)
    bucket = models.DateTimeField(db_index=True)  # bucket-only index supports broad 90-day cleanup
    count = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = [("project", "bucket")]  # unique index supports project usage charts and range sums


class IssueEventCountsPerHour(models.Model):
    project = models.ForeignKey(Project, blank=False, null=False, on_delete=models.DO_NOTHING)
    issue = models.ForeignKey("issues.Issue", blank=False, null=False, on_delete=models.DO_NOTHING)
    bucket = models.DateTimeField(db_index=True)  # bucket-only index supports broad 90-day cleanup
    count = models.PositiveIntegerField(default=0)
    digest_order = models.PositiveIntegerField(null=True)  # event's digest_order for the last event; for click-through

    class Meta:
        unique_together = [("issue", "bucket")]
        indexes = [
            models.Index(fields=["project", "bucket"]),  # batched issue-list sparklines for a project
        ]

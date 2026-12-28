from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from bugsink.app_settings import override_settings
from ingest.management.commands.vacuum_ingest_dir import vacuum_ingest_dir_sync


class VacuumIngestDirTestCase(TestCase):
    def test_only_removes_files_with_exact_ingest_names(self):
        with TemporaryDirectory() as directory, override_settings(INGEST_STORE_BASE_DIR=directory):
            names = ["a" * 32, "b" * 32 + ".dmp"]
            for name in names + [name + "\n" for name in names]:
                path = Path(directory, name)  # nosec B380: all filenames are test literals
                path.touch()
                os.utime(path, (0, 0))

            vacuum_ingest_dir_sync(stdout=StringIO(), stderr=StringIO())

            self.assertEqual({p.name for p in Path(directory).iterdir()}, {name + "\n" for name in names})

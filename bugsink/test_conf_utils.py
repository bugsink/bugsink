import os
import runpy
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from .conf_utils import apply_log_level, parse_database_url, parse_log_level


class ParseDatabaseUrlTestCase(TestCase):

    def test_postgres_basic(self):
        result = parse_database_url("postgresql://user:secret@localhost/bugsink")
        self.assertEqual(result["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(result["USER"], "user")
        self.assertEqual(result["PASSWORD"], "secret")
        self.assertEqual(result["NAME"], "bugsink")
        self.assertEqual(result["HOST"], "localhost")
        self.assertEqual(result["PORT"], "5432")

    def test_postgres_scheme_alias(self):
        result = parse_database_url("postgres://user:secret@localhost/bugsink")
        self.assertEqual(result["ENGINE"], "django.db.backends.postgresql")

    def test_postgres_explicit_port(self):
        result = parse_database_url("postgresql://user:secret@db.example.com:5433/bugsink")
        self.assertEqual(result["HOST"], "db.example.com")
        self.assertEqual(result["PORT"], 5433)

    def test_postgres_percent_encoded_password(self):
        # @ and : in a password must be percent-encoded in the URL
        result = parse_database_url("postgresql://admin_usr_bugsink:p%40ss%3Aword@postgres.example.com:5432/bugsink")
        self.assertEqual(result["USER"], "admin_usr_bugsink")
        self.assertEqual(result["PASSWORD"], "p@ss:word")
        self.assertEqual(result["NAME"], "bugsink")

    def test_postgres_percent_encoded_username(self):
        result = parse_database_url("postgresql://u%2Bser:secret@localhost/bugsink")
        self.assertEqual(result["USER"], "u+ser")

    def test_postgres_double_encoded_percent(self):
        # %2525 in the URL -> %25 after one round of decoding -> the literal string %25
        result = parse_database_url("postgresql://user:p%2525word@localhost/bugsink")
        self.assertEqual(result["PASSWORD"], "p%25word")

    def test_postgres_percent_encoded_dbname(self):
        result = parse_database_url("postgresql://user:secret@localhost/bug%2Fsink")
        self.assertEqual(result["NAME"], "bug/sink")

    def test_postgres_no_credentials(self):
        result = parse_database_url("postgresql://localhost/bugsink")
        self.assertIsNone(result["USER"])
        self.assertIsNone(result["PASSWORD"])

    def test_mysql_basic(self):
        result = parse_database_url("mysql://user:secret@localhost/bugsink")
        self.assertEqual(result["ENGINE"], "django.db.backends.mysql")
        self.assertEqual(result["USER"], "user")
        self.assertEqual(result["PASSWORD"], "secret")
        self.assertEqual(result["NAME"], "bugsink")
        self.assertEqual(result["PORT"], "3306")

    def test_mysql_percent_encoded_password(self):
        result = parse_database_url("mysql://user:p%40ss%3Aword@localhost/bugsink")
        self.assertEqual(result["PASSWORD"], "p@ss:word")

    def test_mysql_percent_encoded_username(self):
        result = parse_database_url("mysql://u%2Bser:secret@localhost/bugsink")
        self.assertEqual(result["USER"], "u+ser")

    def test_mysql_percent_encoded_dbname(self):
        result = parse_database_url("mysql://user:secret@localhost/bug%2Fsink")
        self.assertEqual(result["NAME"], "bug/sink")

    def test_mysql_explicit_port(self):
        result = parse_database_url("mysql://user:secret@localhost:3307/bugsink")
        self.assertEqual(result["PORT"], 3307)

    def test_unsupported_scheme_raises(self):
        with self.assertRaises(ValueError) as cm:
            parse_database_url("sqlite:///path/to/db.sqlite3")
        self.assertIn("sqlite", str(cm.exception))


class LogLevelConfigTestCase(TestCase):

    def test_parse_log_level_valid(self):
        self.assertEqual(parse_log_level("DEBUG"), "DEBUG")
        self.assertEqual(parse_log_level("info"), "INFO")
        self.assertEqual(parse_log_level(" Warning "), "WARNING")
        self.assertEqual(parse_log_level("error"), "ERROR")
        self.assertEqual(parse_log_level("CRITICAL"), "CRITICAL")

    def test_parse_log_level_empty_defaults_to_info(self):
        self.assertEqual(parse_log_level(None), "INFO")
        self.assertEqual(parse_log_level(""), "INFO")

    def test_parse_log_level_invalid_raises(self):
        with self.assertRaises(ValueError):
            parse_log_level("VERBOSE")

    def test_apply_log_level(self):
        from bugsink.settings.default import LOGGING

        logging_cfg = deepcopy(LOGGING)
        logging_cfg["loggers"]["bugsink.email"]["level"] = "WARNING"
        apply_log_level(logging_cfg, "warning")

        self.assertEqual(logging_cfg["handlers"]["console"]["level"], "WARNING")
        self.assertEqual(logging_cfg["handlers"]["snappea"]["level"], "WARNING")
        self.assertEqual(logging_cfg["loggers"]["bugsink"]["level"], "WARNING")
        self.assertEqual(logging_cfg["loggers"]["snappea"]["level"], "WARNING")
        self.assertEqual(logging_cfg["loggers"]["django"]["level"], "WARNING")
        self.assertEqual(logging_cfg["loggers"]["bugsink.email"]["level"], "WARNING")

        apply_log_level(logging_cfg, "ERROR")
        self.assertEqual(logging_cfg["loggers"]["bugsink.email"]["level"], "ERROR")

    def test_gunicorn_docker_conf_log_level(self):
        conf_path = Path(__file__).resolve().parent / "gunicorn.docker.conf.py"

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOG_LEVEL", None)
            ns = runpy.run_path(str(conf_path))
            self.assertEqual(ns["loglevel"], "info")
            self.assertEqual(ns["accesslog"], "-")

        with patch.dict(os.environ, {"LOG_LEVEL": "WARNING"}):
            ns = runpy.run_path(str(conf_path))
            self.assertEqual(ns["loglevel"], "warning")
            self.assertIsNone(ns["accesslog"])

        with patch.dict(os.environ, {"LOG_LEVEL": "debug"}):
            ns = runpy.run_path(str(conf_path))
            self.assertEqual(ns["loglevel"], "debug")
            self.assertEqual(ns["accesslog"], "-")

    def test_docker_template_log_level(self):
        template_path = Path(__file__).resolve().parent / "conf_templates" / "docker.py.template"

        with patch.dict(os.environ, {"LOG_LEVEL": "WARNING"}):
            ns = runpy.run_path(str(template_path))
            logging_cfg = ns["LOGGING"]
            self.assertEqual(ns["LOG_LEVEL"], "WARNING")
            self.assertEqual(logging_cfg["handlers"]["console"]["level"], "WARNING")
            self.assertEqual(logging_cfg["handlers"]["snappea"]["level"], "WARNING")
            self.assertEqual(logging_cfg["loggers"]["bugsink"]["level"], "WARNING")
            self.assertEqual(logging_cfg["loggers"]["snappea"]["level"], "WARNING")
            self.assertEqual(logging_cfg["loggers"]["django"]["level"], "WARNING")

        with patch.dict(os.environ, {"LOG_LEVEL": "INVALID"}):
            with self.assertRaises(ValueError):
                runpy.run_path(str(template_path))

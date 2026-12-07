# gunicorn config file for Docker deployments
import multiprocessing
import os

from bugsink.conf_utils import parse_log_level

control_socket_disable = True
workers = min(multiprocessing.cpu_count(), 4)

_log_level = parse_log_level(os.getenv("LOG_LEVEL", "INFO"))
loglevel = _log_level.lower()
accesslog = "-" if _log_level in ("DEBUG", "INFO") else None

"""Keep SQLite maintenance tests inside the test worker's process tree."""

from tests._fixtures.sqlite_holders import isolate_sqlite_process_file_scan  # registers the autouse fixture

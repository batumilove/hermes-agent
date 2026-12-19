"""Keep SQLite maintenance tests inside the test worker's process tree."""

from types import SimpleNamespace

import pytest

from persistence.sqlite._state import holders


@pytest.fixture(autouse=True)
def isolate_sqlite_process_file_scan(monkeypatch):
    # On macOS psutil stats each open path before returning it, so enumerating
    # the whole host touches unrelated real profiles. The temporary stores are
    # private to this worker and its children. Keep their actual descriptors.
    psutil = holders.psutil
    if psutil is None or not psutil.MACOS:
        return

    def child_processes(attrs):
        for child in psutil.Process().children(recursive=True):
            try:
                yield SimpleNamespace(info=child.as_dict(attrs=attrs))
            except psutil.NoSuchProcess:
                continue

    monkeypatch.setattr(holders, "psutil", SimpleNamespace(Process=psutil.Process, process_iter=child_processes))

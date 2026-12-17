"""`hermes update --backup` refuses a full zip above ``updates.max_full_backup_gb``.

The zip is the update's longest phase and holds the update fence the whole time (one 764 GB
install: 65 min at ~12 MB/s, every agent cron fire under that fence booked FAILED). The quick
snapshot is taken first and is unaffected; the cap is a config knob, so a small install never
sees it and a large one can opt in deliberately.
"""
from __future__ import annotations

import types

import pytest

from hermes_cli import update_cmd_maint as maint


@pytest.fixture
def zip_stub(monkeypatch):
    calls = []
    monkeypatch.setattr("hermes_cli.backup.create_pre_update_backup", lambda keep: calls.append(keep) or None)
    monkeypatch.setattr(maint, "_load_updates_cfg", dict)
    return calls


@pytest.mark.parametrize("cap_gb,size_gb,refused", [
    (50.0, 764.0, True),   # the incident: 764 GB under a 50 GB cap
    (50.0, 12.0, False),   # a normal install never sees the cap
    (0.0, 764.0, False),   # 0 disables the cap
    (1000.0, 764.0, False),  # an explicit opt-in
])
def test_full_backup_refused_above_cap(zip_stub, monkeypatch, capsys, cap_gb, size_gb, refused):
    monkeypatch.setattr(maint, "_full_backup_cap_gb", lambda: cap_gb)
    monkeypatch.setattr(maint, "_estimate_full_backup_bytes", lambda stop_after=None: int(size_gb * 1024 ** 3))

    maint._run_full_backup()
    out = capsys.readouterr().out

    assert bool(zip_stub) is (not refused)
    assert ("exceeds updates.max_full_backup_gb" in out) is refused
    if refused:
        assert "quick snapshot above is the recovery point" in out


@pytest.mark.parametrize("cfg,expected", [
    ({}, maint._FULL_BACKUP_DEFAULT_CAP_GB),
    ({"max_full_backup_gb": 120}, 120.0),
    ({"max_full_backup_gb": "0"}, 0.0),
    ({"max_full_backup_gb": -5}, 0.0),
    ({"max_full_backup_gb": "lots"}, maint._FULL_BACKUP_DEFAULT_CAP_GB),
])
def test_full_backup_cap_reads_config(monkeypatch, cfg, expected):
    monkeypatch.setattr(maint, "_load_updates_cfg", lambda: cfg)
    assert maint._full_backup_cap_gb() == expected


def test_estimate_sums_the_zip_walk(monkeypatch, tmp_path):
    (tmp_path / "a").write_bytes(b"x" * 10)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b").write_bytes(b"y" * 7)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("hermes_cli.backup._iter_backup_files",
                        lambda home, out: [(tmp_path / "a", "a"), (tmp_path / "d" / "b", "d/b")])
    assert maint._estimate_full_backup_bytes() == 17


def test_estimate_stops_once_past_the_cap(monkeypatch, tmp_path):
    pulled = []

    class _File:
        def __init__(self, gb):
            self.gb = gb

        def stat(self):
            return types.SimpleNamespace(st_size=int(self.gb * 1024 ** 3))

    def files(home, out):
        for i in range(100):
            pulled.append(i)
            yield _File(20), f"f{i}"

    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("hermes_cli.backup._iter_backup_files", files)
    cap = 50 * 1024 ** 3
    total = maint._estimate_full_backup_bytes(stop_after=cap)
    assert total == 60 * 1024 ** 3   # a lower bound past the cap, not the full 2 TB
    assert pulled == [0, 1, 2]       # the walk stopped; the other 97 entries were never statted

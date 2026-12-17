"""Protect archive accounting, not report wording or markup."""
from scripts.ci.cache_report import _bytes, parse_cache_log


def test_cache_accounting() -> None:
    log = """##[group]Run actions/cache@fixture
##[endgroup]
Cache hit for: hit
Received 0 of 100 (0.0%), 0.0 MBs/sec
Received 100 of 100 (100.0%), 1.0 MBs/sec
Cache restored from key: hit
##[group]Run actions/cache@fixture
##[endgroup]
Cache not found for input keys: miss
Post job cleanup.
Sent 0 of 200 (0.0%), 0.0 MBs/sec
Sent 200 of 200 (100.0%), 1.0 MBs/sec
Cache saved with key: miss
##[group]Run actions/cache@fixture
##[endgroup]
Cache hit for: failed
Received 80 of 80 (100.0%), 1.0 MBs/sec
##[warning]Failed to restore: tar failed
Post job cleanup.
Sent 90 of 90 (100.0%), 1.0 MBs/sec
##[group]Run actions/cache@fixture
##[endgroup]
Cache hit for: unknown
Cache restored from key: unknown
"""
    entries = parse_cache_log(log)
    assert [(e["restore_status"], e["restored_bytes"], e["save_status"], e["saved_bytes"])
            for e in entries] == [
        ("exact", 100, "not-attempted", None),
        ("miss", None, "saved", 200),
        ("failed", None, "unknown", None),
        ("exact", None, "not-attempted", None),
    ]


def test_restore_key_marker_is_not_a_key_substring() -> None:
    log = """##[group]Run actions/cache@fixture
##[endgroup]
Cache hit for: linux-restore-key-primary
Cache restored from key: linux-restore-key-primary
##[group]Run actions/cache@fixture
  key: linux-restore-key-primary
##[endgroup]
Cache hit for: linux-restore-key-primary
Cache restored from key: linux-restore-key-primary
##[group]Run actions/cache@fixture
  key: linux-primary
  restore-keys: linux-restore-key
##[endgroup]
Cache hit for restore-key: linux-restore-key
Cache restored from key: linux-restore-key
##[group]Run actions/cache@fixture
##[endgroup]
Cache hit for restore-key: linux-restore-key
Cache restored from key: linux-restore-key
"""
    entries = parse_cache_log(log)
    assert [(e["restore_status"], e["requested_key"], e["matched_key"]) for e in entries] == [
        ("exact", "linux-restore-key-primary", "linux-restore-key-primary"),
        ("exact", "linux-restore-key-primary", "linux-restore-key-primary"),
        ("fallback", "linux-primary", "linux-restore-key"),
        ("fallback", None, "linux-restore-key"),
    ]


def test_bytes_kib_range() -> None:
    assert _bytes(1024) == "1.00 KiB"
    assert _bytes(-1024, signed=True) == "-1.00 KiB"
    assert _bytes(1536, signed=True) == "+1.50 KiB"
    assert _bytes(-512 * 1024) == "-512.00 KiB"
    assert _bytes(1024 * 1024 - 1) == "1024.00 KiB"
    assert _bytes(1024 * 1024) == "1.00 MiB"
    assert _bytes(-1024 * 1024, signed=True) == "-1.00 MiB"
    assert _bytes(1023) == "1,023 B"
    assert _bytes(-1023, signed=True) == "-1,023 B"
    assert _bytes(None) == "unknown"


def test_render_cache_html_with_null_and_step_job_urls() -> None:
    from scripts.ci.cache_report import render_cache_html

    def entry(index, job_url):
        return {"job": "build", "name": "Cache linux", "identity": f"Cache linux #{index}",
                "step_number": 4, "job_url": job_url, "restore_status": "miss",
                "restore_warnings": [], "warnings": []}

    html = render_cache_html(
        {"cache_data": {"entries": [entry(1, None), entry(2, "https://example.com/jobs/7")]}}, None)
    assert "<td>unavailable</td>" in html
    assert '<a href="https://example.com/jobs/7#step:4:1">view step</a>' in html

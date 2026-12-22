"""Worker scopes leave the launcher's cgroup but should retain its finite swap ceiling."""
from gateway import systemd_scope as scope
import pytest


@pytest.mark.parametrize("limit", ["0", "2147483648", "max", "invalid", None])
def test_transient_worker_and_probe_keep_launcher_swap_policy(tmp_path, monkeypatch, limit):
    group = tmp_path / "launcher"
    group.mkdir()
    if limit is not None:
        (group / "memory.swap.max").write_text(limit + "\n")
    original = scope.Path.read_text

    def read(path, **kwargs):
        if str(path) == "/proc/self/cgroup":
            return "0::/launcher\n"
        if str(path) == "/sys/fs/cgroup/launcher/memory.swap.max":
            return original(group / "memory.swap.max", **kwargs)
        return original(path, **kwargs)

    monkeypatch.setattr(scope.Path, "read_text", read)
    monkeypatch.setattr(scope, "_worker_memory_max_bytes", lambda: 4 * 1024**3)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    worker = scope._build_systemd_scope_argv(["true"], unit_suffix="cron-1")
    probe = scope._systemd_scope_argv("systemd-run", "probe", "true")
    expected = [f"MemorySwapMax={limit}"] if limit and limit.isdigit() else []
    for argv in (worker, probe):
        assert [arg for arg in argv if arg.startswith("MemorySwapMax=")] == expected
        assert argv.count("MemoryMax=4294967296") == 1
        assert argv[-2:] == ["--", "true"]
    foreground = scope._build_systemd_scope_argv(["true"], unit_suffix="t", prefix="hermes-fg", memory_max=False)
    assert not any(arg.startswith(("MemoryMax=", "MemorySwapMax=")) for arg in foreground)


@pytest.mark.platforms("linux")
def test_swap_property_rejection_preserves_isolation(monkeypatch):
    from subprocess import CompletedProcess

    probes = []

    def probe(argv, **kwargs):
        probes.append(argv)
        if "--expand-environment=no" in argv:
            return CompletedProcess(argv, 1, stderr=b"unknown option expand-environment")
        if "MemorySwapMax=1024" in argv:
            return CompletedProcess(argv, 1, stderr=b"unknown property MemorySwapMax")
        return CompletedProcess(argv, 0, stdout=b"1000\n")

    monkeypatch.setattr(scope, "_SYSTEMD_SCOPE_AVAILABLE", None)
    monkeypatch.setattr(scope, "_SYSTEMD_SCOPE_PROBED_AT", 0.0)
    monkeypatch.setattr(scope, "_OOM_PREFERENCE_PREFIX", [])
    monkeypatch.setattr(scope, "_SYSTEMD_SWAP_SUPPORTED", True)
    monkeypatch.setattr(scope, "_SYSTEMD_RUN_NO_EXPAND", True)
    monkeypatch.setattr(scope, "_launcher_swap_max_bytes", lambda: 1024)
    monkeypatch.setattr("shutil.which", {"systemd-run": "/usr/bin/systemd-run", "choom": "/usr/bin/choom"}.get)
    monkeypatch.setattr("subprocess.run", probe)
    assert scope._systemd_run_user_scope_available()
    # Only the OOM score probe may be retried. Drop each rejected option
    # independently, without losing RAM isolation or replaying a worker.
    assert [("--expand-environment=no" in args, "MemorySwapMax=1024" in args) for args in probes] == [
        (True, True), (False, True), (False, False),
    ]
    payloads = [args[args.index("--") + 1:] for args in probes]
    assert payloads[0] == payloads[1] == payloads[2]
    assert "/proc/self/oom_score_adj" in payloads[0][-1]
    worker = scope._build_systemd_scope_argv(["true"], unit_suffix="job")
    assert worker[worker.index("--") + 1:] == ["/usr/bin/choom", "-n", "1000", "--", "true"]
    assert any(arg.startswith("MemoryMax=") for arg in worker)
    assert not any(arg.startswith("MemorySwapMax=") for arg in worker)

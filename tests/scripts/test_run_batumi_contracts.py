import argparse
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from scripts.run_batumi_contracts import ContractError, load_contracts, main


def test_repository_contract_manifest_is_valid():
    contracts = load_contracts(
        Path(__file__).resolve().parents[2] / ".github" / "batumi-contracts.yaml"
    )
    assert {contract["id"] for contract in contracts} >= {
        "cli-and-config",
        "state-and-sqlite",
        "plugins",
        "telegram",
        "cron",
        "gateway-lifecycle",
        "terminal-backends",
        "update-and-rollback",
    }
    update_contract = next(
        contract for contract in contracts if contract["id"] == "update-and-rollback"
    )
    assert update_contract["serial"] is True


def test_contract_manifest_rejects_duplicate_ids(tmp_path, monkeypatch):
    test_file = tmp_path / "test_ok.py"
    test_file.write_text("def test_ok(): pass\n", encoding="utf-8")
    manifest = tmp_path / "contracts.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "contracts": [
                    {"id": "same", "rationale": "one", "tests": [str(test_file)]},
                    {"id": "same", "rationale": "two", "tests": [str(test_file)]},
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("scripts.run_batumi_contracts.ROOT", Path("/"))

    with pytest.raises(ContractError, match="duplicate contract id"):
        load_contracts(manifest)


def test_list_can_select_one_contract(capsys):
    assert main(["--contract", "cron", "--list"]) == 0
    assert capsys.readouterr().out == "cron\n"


@pytest.mark.parametrize("outcomes", [(3,), (0, 1), (0, 0, 2), (0, 0, 0, 0)])
def test_locked_suites_require_verified_checkouts_and_stop_on_failure(monkeypatch, tmp_path, outcomes):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    run = MagicMock(side_effect=[MagicMock(returncode=code) for code in outcomes])
    monkeypatch.setattr("scripts.run_batumi_contracts.subprocess.run", run)

    assert main(["--locked-components", "-j", "2"]) == outcomes[-1]

    verify, *suites = run.call_args_list
    command = verify.args[0]
    assert "--verify-only" in command
    cache = Path(command[command.index("--cache-dir") + 1])
    assert not cache.parent.exists()
    assert len(suites) == len(outcomes) - 1
    expected = ("hermes-extensions/plugins/batumi-insights/tests",
                "hermes-ops/tests/bounded-restart", "hermes-ops/tests/gateway-diagnostics")
    for call, suite in zip(suites, expected):
        assert Path(call.args[0][1]) == cache / suite
        assert call.args[0][-2:] == ["-j", "2"]
        assert Path(call.kwargs["env"]["HERMES_HOME"]).parent == cache.parent
        assert Path(call.kwargs["env"]["HERMES_RUNTIME_DIR"]).parent == cache.parent


@pytest.mark.parametrize("worker_args", [[], ["-j", "4"], ["--jobs=4"], ["-j4"],
                                       ["-j", "4", "--", "-k", "selected"]])
def test_serial_contract_uses_single_worker(tmp_path, monkeypatch, worker_args):
    test_file = tmp_path / "test_ok.py"
    test_file.write_text("def test_ok(): pass\n", encoding="utf-8")
    manifest = tmp_path / "contracts.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "contracts": [
                    {
                        "id": "docker",
                        "rationale": "avoid competing image builds",
                        "serial": True,
                        "tests": [str(test_file)],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr("scripts.run_batumi_contracts.ROOT", Path("/"))
    monkeypatch.setattr("scripts.run_batumi_contracts.subprocess.run", run)

    assert main(["--manifest", str(manifest), *worker_args]) == 0
    command = run.call_args.args[0]
    parser = argparse.ArgumentParser()
    parser.add_argument("-j", "--jobs", type=int)
    options = command[1:]
    if "--" in options:
        separator = options.index("--")
        assert options[separator + 1:] == ["-k", "selected"]
        options = options[:separator]
    parsed, _ = parser.parse_known_args(options)
    assert parsed.jobs == 1, "caller worker options overrode the serial contract"

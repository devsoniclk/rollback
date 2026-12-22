import json
import sys
import tempfile
from pathlib import Path
import pytest
from rollback.core import RollbackSession
from rollback.invariants import (
    InvariantGate,
    InvariantRule,
    InvariantType,
    InvariantViolationError,
)


def test_invariant_rule_serialization() -> None:
    rule = InvariantRule(
        name="no-secret",
        rule_type=InvariantType.REGEX_PROHIBIT,
        target_pattern=r"API_KEY\s*=\s*['\"][^'\"]+['\"]",
        severity="error",
        file_glob="*.py",
        description="Prevent hardcoded API keys",
    )
    d = rule.to_dict()
    assert d["name"] == "no-secret"
    assert d["rule_type"] == "regex_prohibit"

    deserialized = InvariantRule.from_dict(d)
    assert deserialized.name == rule.name
    assert deserialized.rule_type == InvariantType.REGEX_PROHIBIT
    assert deserialized.target_pattern == rule.target_pattern


def test_invariant_gate_rule_management() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        gate = InvariantGate(tmpdir)
        rule = InvariantRule(
            name="test-rule",
            rule_type=InvariantType.COMMAND,
            target_pattern=f'"{sys.executable}" -c "import sys; sys.exit(0)"',
        )
        gate.add_rule(rule)
        assert len(gate.list_rules()) == 1
        assert gate.get_rule("test-rule") == rule

        gate.save_rules()
        assert (Path(tmpdir) / ".rollback" / "invariants.json").exists()

        gate2 = InvariantGate(tmpdir)
        loaded = gate2.load_rules()
        assert len(loaded) == 1
        assert loaded[0].name == "test-rule"

        assert gate2.remove_rule("test-rule") is True
        assert len(gate2.list_rules()) == 0


def test_invariant_command_evaluation() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        gate = InvariantGate(tmpdir)
        # Passing command
        gate.add_rule(
            InvariantRule(
                name="pass-cmd",
                rule_type=InvariantType.COMMAND,
                target_pattern=f'"{sys.executable}" -c "import sys; sys.exit(0)"',
            )
        )
        rep = gate.evaluate(strict=False)
        assert rep.passed is True
        assert rep.passed_rules == 1
        assert rep.failed_rules == 0

        # Failing command
        gate.add_rule(
            InvariantRule(
                name="fail-cmd",
                rule_type=InvariantType.COMMAND,
                target_pattern=f'"{sys.executable}" -c "import sys; sys.exit(2)"',
            )
        )
        rep2 = gate.evaluate(strict=False)
        assert rep2.passed is False
        assert rep2.passed_rules == 1
        assert rep2.failed_rules == 1
        assert len(rep2.violations) == 1
        assert rep2.violations[0].rule_name == "fail-cmd"

        with pytest.raises(InvariantViolationError):
            gate.evaluate(strict=True)


def test_invariant_regex_rules() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        gate = InvariantGate(tmpdir)
        py_file = Path(tmpdir) / "app.py"
        py_file.write_text("SECRET_KEY = 'super_secret'\n")

        # Prohibited pattern violated
        gate.add_rule(
            InvariantRule(
                name="no-secret",
                rule_type=InvariantType.REGEX_PROHIBIT,
                target_pattern=r"SECRET_KEY",
                file_glob="*.py",
            )
        )
        rep = gate.evaluate(strict=False)
        assert rep.passed is False
        assert any(v.rule_name == "no-secret" for v in rep.violations)

        # Required pattern
        gate.add_rule(
            InvariantRule(
                name="require-license",
                rule_type=InvariantType.REGEX_REQUIRE,
                target_pattern=r"SPDX-License-Identifier",
                file_glob="*.py",
            )
        )
        rep2 = gate.evaluate(strict=False)
        assert rep2.passed is False
        assert any(v.rule_name == "require-license" for v in rep2.violations)

        # Satisfy required pattern and remove prohibited
        py_file.write_text("# SPDX-License-Identifier: Apache-2.0\nSAFE_CONFIG = 1\n")
        rep3 = gate.evaluate(strict=False)
        assert rep3.passed is True


def test_invariant_file_size_rules() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        gate = InvariantGate(tmpdir)
        doc = Path(tmpdir) / "data.bin"
        doc.write_bytes(b"x" * 500)

        gate.add_rule(
            InvariantRule(
                name="max-size",
                rule_type=InvariantType.FILE_SIZE_MAX,
                target_pattern="",
                file_glob="*.bin",
                threshold_value=300,
            )
        )
        gate.add_rule(
            InvariantRule(
                name="min-size",
                rule_type=InvariantType.FILE_SIZE_MIN,
                target_pattern="",
                file_glob="*.bin",
                threshold_value=1000,
            )
        )
        rep = gate.evaluate(strict=False)
        assert rep.passed is False
        assert rep.failed_rules == 2


def test_session_invariant_gate_integration() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        session = RollbackSession(tmpdir)
        session.create_checkpoint("init")
        assert session.invariant_gate is not None
        rep = session.assert_invariants(strict=False)
        assert rep.passed is True
        assert rep.total_rules == 0


def test_unreadable_rules_file_fails_closed(tmp_path):
    config = tmp_path / ".rollback" / "invariants.json"
    config.parent.mkdir()
    # A trailing comma makes the whole file invalid JSON.
    config.write_text('{"rules": [{"name": "no_eval", "rule_type": "regex_prohibit", "target_pattern": "eval",}]}')

    with pytest.raises(ValueError, match="Cannot read invariant rules"):
        InvariantGate(tmp_path)
    with pytest.raises(ValueError, match="Cannot read invariant rules"):
        RollbackSession(root_dir=str(tmp_path)).assert_invariants(strict=True)


def test_cli_invariant_commands_refuse_a_broken_rules_file(tmp_path):
    import subprocess

    config = tmp_path / ".rollback" / "invariants.json"
    config.parent.mkdir()
    broken = '{"rules": [{"name": "no_eval", "rule_type": "regex_prohibit",}]}'
    config.write_text(broken)
    repo_root = Path(__file__).parent.parent
    for args in (["test", "--strict"], ["add", "--name", "x", "--pattern", "y"]):
        res = subprocess.run(
            [sys.executable, "-m", "rollback.cli", "invariant", *args, "--root", str(tmp_path)],
            cwd=str(repo_root), capture_output=True, text=True, env={"PYTHONPATH": str(repo_root)},
        )
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert "Cannot read invariant rules" in res.stdout
    # The broken file was not saved over.
    assert config.read_text() == broken


def test_cli_strict_invariant_test_lists_violations(tmp_path):
    import json
    import subprocess

    (tmp_path / "app.py").write_text("eval('1')\n")
    gate = InvariantGate(tmp_path)
    gate.add_rule(InvariantRule(
        name="no_eval", rule_type=InvariantType.REGEX_PROHIBIT,
        target_pattern=r"\beval\(", file_glob="*.py",
    ))
    gate.save_rules()
    repo_root = Path(__file__).parent.parent

    def run(*extra):
        return subprocess.run(
            [sys.executable, "-m", "rollback.cli", "invariant", "test", "--strict", *extra,
             "--root", str(tmp_path)],
            cwd=str(repo_root), capture_output=True, text=True, env={"PYTHONPATH": str(repo_root)},
        )

    res = run()
    assert res.returncode == 1
    assert "Invariant Verification [FAILED]: 0/1" in res.stdout
    assert "no_eval in app.py" in res.stdout

    res = run("--json")
    assert res.returncode == 1
    report = json.loads(res.stdout)
    assert report["violations"][0]["rule_name"] == "no_eval"


@pytest.mark.parametrize("rule_type", ["regex_forbid", "Command", 5, None])
def test_unknown_rule_type_is_refused_not_run_as_a_command(tmp_path, rule_type):
    config = tmp_path / ".rollback" / "invariants.json"
    config.parent.mkdir()
    # A misspelled regex rule whose pattern would also be a shell command.
    config.write_text(json.dumps({"rules": [{
        "name": "no_prints", "rule_type": rule_type,
        "target_pattern": "touch PWNED", "file_glob": "*.py",
    }]}))

    with pytest.raises(ValueError, match="Unknown invariant rule type"):
        InvariantGate(tmp_path)
    with pytest.raises(ValueError, match="Cannot read invariant rules"):
        RollbackSession(root_dir=str(tmp_path)).assert_invariants(strict=False)
    assert not (tmp_path / "PWNED").exists()


def test_rule_without_a_type_is_still_a_command():
    rule = InvariantRule.from_dict({"name": "tests", "target_pattern": "true"})
    assert rule.rule_type == InvariantType.COMMAND


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_file_rules_skip_dangling_and_outside_symlinks(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n")
    (ws / "dangling.py").symlink_to(ws / "missing.py")
    outside = tmp_path / "secret.txt"
    outside.write_text("API_KEY=abc\n" * 100)
    (ws / "leak.txt").symlink_to(outside)
    (ws / "alias.py").symlink_to(ws / "app.py")

    gate = InvariantGate(ws)
    gate.add_rule(InvariantRule(
        name="small", rule_type=InvariantType.FILE_SIZE_MAX,
        target_pattern="", file_glob="*", threshold_value=100,
    ))
    gate.add_rule(InvariantRule(
        name="no_keys", rule_type=InvariantType.REGEX_PROHIBIT,
        target_pattern="API_KEY", file_glob="*",
    ))
    gate.add_rule(InvariantRule(
        name="has_x", rule_type=InvariantType.REGEX_REQUIRE,
        target_pattern=r"x = 1", file_glob="*.py",
    ))
    report = gate.evaluate()
    assert report.passed, report.to_dict()
    assert report.passed_rules == 3

    # A link inside the workspace is still checked.
    (ws / "big.bin").write_bytes(b"0" * 200)
    (ws / "big_alias.bin").symlink_to(ws / "big.bin")
    report = gate.evaluate()
    flagged = {v.file_path for v in report.violations}
    assert flagged == {"big.bin", "big_alias.bin"}

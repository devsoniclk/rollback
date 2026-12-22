import pytest
from pathlib import Path
from rollback.security import SecurityPolicy, SecurityViolationError
from rollback.core import RollbackSession


def test_security_policy_path_traversal(tmp_path: Path):
    policy = SecurityPolicy(allowed_root=tmp_path)
    
    # Valid relative and absolute paths within root
    valid_file = tmp_path / "valid.txt"
    valid_file.write_text("ok")
    assert policy.validate_target_path("valid.txt") == valid_file.resolve()
    assert policy.validate_target_path(valid_file) == valid_file.resolve()

    # Traversal outside root should raise SecurityViolationError
    with pytest.raises(SecurityViolationError, match="Path traversal detected"):
        policy.validate_target_path("../outside.txt")

    with pytest.raises(SecurityViolationError, match="Path traversal detected"):
        policy.validate_target_path(tmp_path.parent / "escape.txt")


def test_security_policy_protected_patterns(tmp_path: Path):
    policy = SecurityPolicy(allowed_root=tmp_path)
    
    with pytest.raises(SecurityViolationError, match="matches protected sensitive pattern"):
        policy.validate_target_path(".env")

    with pytest.raises(SecurityViolationError, match="matches protected sensitive pattern"):
        policy.validate_target_path("secrets.key")

    with pytest.raises(SecurityViolationError, match="matches protected sensitive pattern"):
        policy.validate_target_path("config/id_rsa.pub")


def test_session_with_security_policy_blocks_traversal(tmp_path: Path):
    policy = SecurityPolicy(allowed_root=tmp_path)
    session = RollbackSession(root_dir=str(tmp_path), security_policy=policy)

    with pytest.raises(SecurityViolationError):
        session.scan_workspace(target_files=["../../etc/passwd"])


@pytest.mark.parametrize("name", [".ENV", ".Env.local", "Server.PEM", "ID_RSA", "deploy/Prod.KEY", "AWS_Credentials.json"])
def test_protected_patterns_ignore_case(tmp_path: Path, name: str):
    policy = SecurityPolicy(allowed_root=tmp_path)
    assert policy.is_protected(name)
    with pytest.raises(SecurityViolationError, match="matches protected sensitive pattern"):
        policy.validate_target_path(name)


def test_unprotected_names_still_allowed(tmp_path: Path):
    policy = SecurityPolicy(allowed_root=tmp_path)
    for name in ("README.md", "environment.py", "keys.py"):
        assert not policy.is_protected(name)


def test_revert_with_policy_ignores_untouched_protected_files(tmp_path: Path):
    policy = SecurityPolicy(allowed_root=tmp_path)
    session = RollbackSession(root_dir=str(tmp_path), security_policy=policy)
    (tmp_path / ".env").write_text("SECRET=1\n")
    app = tmp_path / "app.py"
    app.write_text("x = 1\n")
    cp = session.checkpoint("clean")

    app.write_text("x = 2\n")
    actions = session.revert(cp.id)
    assert actions == {"app.py": "restored"}
    assert app.read_text() == "x = 1\n"
    assert (tmp_path / ".env").read_text() == "SECRET=1\n"


def test_revert_with_policy_still_refuses_to_rewrite_protected_files(tmp_path: Path):
    policy = SecurityPolicy(allowed_root=tmp_path)
    session = RollbackSession(root_dir=str(tmp_path), security_policy=policy)
    env = tmp_path / ".env"
    env.write_text("SECRET=1\n")
    cp = session.checkpoint("clean")

    env.write_text("SECRET=2\n")
    with pytest.raises(SecurityViolationError):
        session.revert(cp.id)
    assert env.read_text() == "SECRET=2\n"

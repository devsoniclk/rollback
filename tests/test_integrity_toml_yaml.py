"""TOML and YAML checks must accept valid files and reject broken ones,
both with a real parser available and with the structural fallback alone."""

import pytest

from rollback import integrity
from rollback.integrity import IntegrityGate

VALID_TOML = {
    "apostrophe_in_basic_string": 'name = "it\'s fine"\n',
    "header_with_comment": "[tool.ruff] # lint settings\nline-length = 100\n",
    "array_of_tables": "[[bin]]\nname = 'a'\n\n[[bin]]\nname = 'b'\n",
    "multi_line_array": 'deps = [\n  "pytest>=7",\n  ["nested", "pair"],\n]\n[next]\nx = 1\n',
    "multiline_basic": 'text = """\nShe said "hi" and \'bye\'\n"""\n',
    "multiline_literal": "pattern = '''\nC:\\path\\with 'quotes'\n'''\n",
    "comment_with_quote": "x = 1 # don't worry\n",
    "escaped_quote": 'q = "a \\" b"\n',
}

INVALID_TOML = {
    "unclosed_header": ("[package\nname = 'x'\n", "Unclosed table header"),
    "junk_after_header": ("[package] name = 'x'\n", "Unclosed table header"),
    "unclosed_basic": ('name = "rollback\n', "Unclosed quote"),
    "unclosed_literal": ("name = 'rollback\n", "Unclosed quote"),
    "unclosed_multiline": ('text = """\nnever closed\n', "Unclosed multiline"),
}

VALID_YAML = {
    "apostrophe_in_plain": "title: it's done\nnote: don't panic\n",
    "quote_inside_plain": 'msg: say "hi" now\n',
    "escaped_single": "q: 'it''s'\n",
    "comment_with_quote": "a: 1  # isn't counted\n",
    "tab_inside_value": "a: \"x\ty\"\n",
    "block_scalar": "script: |\n  echo \"it's\n  done\nnext: 1\n",
    "flow_seq": "tags: ['a', \"b\", c]\n",
    "multi_doc": "a: 1\n---\nb: 2\n",
}

INVALID_YAML = {
    "unclosed_double": 'name: "rollback\nother: 1\n',
    "unclosed_single": "- 'oops\n- fine\n",
}


@pytest.fixture(params=["parser", "fallback"])
def mode(request, monkeypatch):
    if request.param == "parser":
        if integrity._toml_parser is None and integrity._yaml_parser is None:
            pytest.skip("no TOML or YAML parser installed")
    else:
        monkeypatch.setattr(integrity, "_toml_parser", None)
        monkeypatch.setattr(integrity, "_yaml_parser", None)
    return request.param


@pytest.mark.parametrize("name", sorted(VALID_TOML))
def test_valid_toml_accepted(mode, name):
    res = IntegrityGate.check_content(VALID_TOML[name], "pyproject.toml")
    assert res.valid, res.error_message


@pytest.mark.parametrize("name", sorted(INVALID_TOML))
def test_invalid_toml_rejected(mode, name):
    content, message = INVALID_TOML[name]
    res = IntegrityGate.check_content(content, "pyproject.toml")
    assert not res.valid
    assert message in res.error_message
    assert res.line is not None


@pytest.mark.parametrize("name", sorted(VALID_YAML))
def test_valid_yaml_accepted(mode, name):
    res = IntegrityGate.check_content(VALID_YAML[name], "config.yaml")
    assert res.valid, res.error_message


@pytest.mark.parametrize("name", sorted(INVALID_YAML))
def test_invalid_yaml_rejected(mode, name):
    if mode == "parser" and integrity._yaml_parser is None:
        pytest.skip("PyYAML not installed")
    res = IntegrityGate.check_content(INVALID_YAML[name], "config.yml")
    assert not res.valid
    assert res.line is not None


def test_tab_indentation_rejected_even_with_parser():
    res = IntegrityGate.check_content("services:\n\tweb: 8080\n", "deploy.yaml")
    assert not res.valid
    assert "Tab character" in res.error_message
    assert res.line == 2


@pytest.mark.skipif(integrity._toml_parser is None, reason="needs tomllib or tomli")
def test_toml_parser_catches_what_the_scan_cannot():
    res = IntegrityGate.check_content("a = 1\na = 2\n", "dup.toml")
    assert not res.valid
    assert res.error_message.startswith("TOML parse error")
    assert res.line == 2
    assert res.snippet == "a = 2"


@pytest.mark.skipif(integrity._yaml_parser is None, reason="needs PyYAML")
def test_yaml_parser_catches_bad_mapping():
    res = IntegrityGate.check_content("a: 1\n b: 2\n", "bad.yaml")
    assert not res.valid
    assert res.error_message.startswith("YAML parse error")
    assert res.line == 2

from __future__ import annotations

import ast
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Union

try:  # Python 3.11+
    import tomllib as _toml_parser
except ImportError:  # pragma: no cover - depends on interpreter
    try:
        import tomli as _toml_parser  # type: ignore[no-redef]
    except ImportError:
        _toml_parser = None

try:
    import yaml as _yaml_parser  # PyYAML is optional
except ImportError:  # pragma: no cover - depends on environment
    _yaml_parser = None

_TOML_POS = re.compile(r"\(at line (\d+), column (\d+)\)")


class IntegrityError(Exception):
    """Raised when an integrity check fails in strict mode."""
    pass


@dataclass
class FileIntegrityResult:
    path: str
    valid: bool
    language: str
    error_message: Optional[str] = None
    line: Optional[int] = None
    column: Optional[int] = None
    snippet: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "valid": self.valid,
            "language": self.language,
            "error_message": self.error_message,
            "line": self.line,
            "column": self.column,
            "snippet": self.snippet,
        }


@dataclass
class IntegrityReport:
    files_checked: int
    passed_count: int
    failed_count: int
    is_clean: bool
    results: List[FileIntegrityResult] = field(default_factory=list)

    @property
    def failures(self) -> List[FileIntegrityResult]:
        return [r for r in self.results if not r.valid]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "files_checked": self.files_checked,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "is_clean": self.is_clean,
            "failures": [f.to_dict() for f in self.failures],
            "results": [r.to_dict() for r in self.results],
        }


class IntegrityGate:
    """
    Autonomous code syntax and structural integrity gate.
    Validates code files before or after agent modifications to prevent corrupt,
    unparseable, or syntax-broken code from poisoning checkpoints.
    """

    EXTENSIONS = {
        ".py": "python",
        ".json": "json",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".toml": "toml",
        ".js": "javascript",
        ".jsx": "javascript",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".md": "markdown",
    }

    @classmethod
    def detect_language(cls, filename: str) -> Optional[str]:
        ext = Path(filename).suffix.lower()
        return cls.EXTENSIONS.get(ext)

    @classmethod
    def check_python(cls, content: str, filename: str = "<string>") -> FileIntegrityResult:
        try:
            ast.parse(content, filename=filename)
            return FileIntegrityResult(path=filename, valid=True, language="python")
        except SyntaxError as e:
            snippet = e.text.strip() if e.text else None
            return FileIntegrityResult(
                path=filename,
                valid=False,
                language="python",
                error_message=f"{e.msg} at line {e.lineno}",
                line=e.lineno,
                column=e.offset,
                snippet=snippet,
            )

    @classmethod
    def check_json(cls, content: str, filename: str = "<string>") -> FileIntegrityResult:
        try:
            json.loads(content)
            return FileIntegrityResult(path=filename, valid=True, language="json")
        except json.JSONDecodeError as e:
            lines = content.splitlines()
            snippet = lines[e.lineno - 1] if 0 < e.lineno <= len(lines) else None
            return FileIntegrityResult(
                path=filename,
                valid=False,
                language="json",
                error_message=f"{e.msg} at line {e.lineno}, column {e.colno}",
                line=e.lineno,
                column=e.colno,
                snippet=snippet,
            )

    @staticmethod
    def _line_at(content: str, line: Optional[int]) -> Optional[str]:
        lines = content.splitlines()
        if line and 0 < line <= len(lines):
            return lines[line - 1]
        return None

    @classmethod
    def check_yaml(cls, content: str, filename: str = "<string>") -> FileIntegrityResult:
        """
        YAML validation. Tab indentation is always rejected first. When PyYAML is
        installed every document in the file is then parsed with its safe loader;
        without it, a scan for quoted scalars left open on their line stands in.
        """
        structural = cls._check_yaml_fallback(content, filename, check_quotes=_yaml_parser is None)
        if not structural.valid or _yaml_parser is None:
            return structural
        try:
            for _ in _yaml_parser.safe_load_all(content):
                pass
            return FileIntegrityResult(path=filename, valid=True, language="yaml")
        except _yaml_parser.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            line = mark.line + 1 if mark is not None else None
            column = mark.column + 1 if mark is not None else None
            problem = getattr(e, "problem", None) or str(e).splitlines()[0]
            where = f" at line {line}" if line else ""
            return FileIntegrityResult(
                path=filename,
                valid=False,
                language="yaml",
                error_message=f"YAML parse error: {problem}{where}",
                line=line,
                column=column,
                snippet=cls._line_at(content, line),
            )

    @classmethod
    def _check_yaml_fallback(
        cls, content: str, filename: str, check_quotes: bool = True
    ) -> FileIntegrityResult:
        lines = content.splitlines()
        block_indent: Optional[int] = None  # inside a | or > block scalar
        for idx, line in enumerate(lines, start=1):
            body = line.lstrip(" \t")
            indent = line[: len(line) - len(body)]
            if block_indent is not None:
                if not body or len(indent) > block_indent:
                    continue
                block_indent = None
            if "\t" in indent and body:
                return FileIntegrityResult(
                    path=filename,
                    valid=False,
                    language="yaml",
                    error_message=f"Tab character found in YAML indentation at line {idx}",
                    line=idx,
                    column=indent.find("\t") + 1,
                    snippet=line,
                )
            if not body or body.startswith("#"):
                continue
            unclosed = cls._yaml_unclosed_quote(body) if check_quotes else None
            if unclosed:
                return FileIntegrityResult(
                    path=filename,
                    valid=False,
                    language="yaml",
                    error_message=f"Unclosed {unclosed} quote detected at line {idx}",
                    line=idx,
                    snippet=line,
                )
            if re.search(r"(^|[:\s-])[|>][+-]?\d?\s*(#.*)?$", body):
                block_indent = len(indent)
        return FileIntegrityResult(path=filename, valid=True, language="yaml")

    @staticmethod
    def _yaml_unclosed_quote(body: str) -> Optional[str]:
        """Return 'single' or 'double' when a quoted scalar on this line never closes.

        Only scalars that *start* with a quote are quoted in YAML; an apostrophe
        inside a plain value (``title: it's done``) is ordinary text.
        """
        i, n = 0, len(body)
        expect_value = True  # at line start, after "- ", ": ", "[", "{" or ","
        while i < n:
            ch = body[i]
            if ch == "#" and (i == 0 or body[i - 1] in " \t"):
                return None
            if expect_value and ch in "'\"":
                quote = ch
                i += 1
                while i < n:
                    if quote == "'" and body[i] == "'":
                        if i + 1 < n and body[i + 1] == "'":  # '' escape
                            i += 2
                            continue
                        break
                    if quote == '"' and body[i] == "\\":
                        i += 2
                        continue
                    if quote == '"' and body[i] == '"':
                        break
                    i += 1
                if i >= n:
                    return "single" if quote == "'" else "double"
                i += 1
                expect_value = False
                continue
            if ch in " \t":
                i += 1
                continue
            spaced = i + 1 == n or body[i + 1] in " \t"
            indicator = ch == ":" and spaced or (ch in "-?" and spaced and expect_value)
            expect_value = ch in "[{," or indicator
            i += 1
        return None

    @classmethod
    def check_toml(cls, content: str, filename: str = "<string>") -> FileIntegrityResult:
        """
        TOML validation. A quote-aware structural scan runs first (unclosed
        strings and table headers), then a full parse with the standard library
        ``tomllib`` on Python 3.11+, or ``tomli`` when it is installed.
        """
        structural = cls._check_toml_fallback(content, filename)
        if not structural.valid or _toml_parser is None:
            return structural
        if _toml_parser is not None:
            try:
                _toml_parser.loads(content)
                return FileIntegrityResult(path=filename, valid=True, language="toml")
            except _toml_parser.TOMLDecodeError as e:
                line = getattr(e, "lineno", None)
                column = getattr(e, "colno", None)
                message = getattr(e, "msg", None) or str(e)
                m = _TOML_POS.search(str(e))
                if m and line is None:
                    line, column = int(m.group(1)), int(m.group(2))
                message = _TOML_POS.sub("", message).strip()
                where = f" at line {line}" if line else ""
                return FileIntegrityResult(
                    path=filename,
                    valid=False,
                    language="toml",
                    error_message=f"TOML parse error: {message}{where}",
                    line=line,
                    column=column,
                    snippet=cls._line_at(content, line),
                )
        return structural

    @classmethod
    def _check_toml_fallback(cls, content: str, filename: str) -> FileIntegrityResult:
        def fail(msg: str, idx: int, line: str) -> FileIntegrityResult:
            return FileIntegrityResult(
                path=filename, valid=False, language="toml",
                error_message=f"{msg} at line {idx}", line=idx, snippet=line,
            )

        lines = content.splitlines()
        multiline: Optional[str] = None  # '"""' or "\'\'\'"
        multiline_start = 0
        depth = 0  # open [ and { inside a value that spans lines
        for idx, line in enumerate(lines, start=1):
            code: List[str] = []
            i, n = 0, len(line)
            while i < n:
                if multiline is not None:
                    if multiline == '"""' and line[i] == "\\":
                        i += 2
                        continue
                    if line.startswith(multiline, i):
                        # up to two extra quotes may close a multiline string
                        j = i + 3
                        while j < n and j < i + 5 and line[j] == multiline[0]:
                            j += 1
                        i = j
                        multiline = None
                        code.append("S")
                        continue
                    i += 1
                    continue
                ch = line[i]
                if ch == "#":
                    break
                if line.startswith('"""', i) or line.startswith("\'\'\'", i):
                    multiline = line[i:i + 3]
                    multiline_start = idx
                    i += 3
                    continue
                if ch in "'\"":
                    quote = ch
                    i += 1
                    while i < n and line[i] != quote:
                        if quote == '"' and line[i] == "\\":
                            i += 1
                        i += 1
                    if i >= n:
                        return fail("Unclosed quote in TOML string", idx, line)
                    i += 1
                    code.append("S")
                    continue
                code.append(ch)
                i += 1
            stripped = "".join(code).strip()
            if depth == 0 and stripped.startswith("["):
                header_end = stripped.find("]]" if stripped.startswith("[[") else "]")
                if header_end == -1 or stripped[header_end:].strip("]").strip():
                    return fail("Unclosed table header bracket", idx, line)
                continue
            value = stripped if depth else stripped.partition("=")[2]
            for ch in value:
                if ch in "[{":
                    depth += 1
                elif ch in "]}":
                    depth = max(0, depth - 1)
        if multiline is not None:
            return fail("Unclosed multiline string", multiline_start, lines[multiline_start - 1])
        return FileIntegrityResult(path=filename, valid=True, language="toml")

    @classmethod
    def check_javascript(cls, content: str, filename: str = "<string>", lang: str = "javascript") -> FileIntegrityResult:
        """
        Balanced bracket and delimiter syntax validator for JS/TS.
        """
        stack = []
        pairs = {")": "(", "}": "{", "]": "["}
        lines = content.splitlines()

        in_multi_comment = False
        for line_idx, line in enumerate(lines, start=1):
            i = 0
            while i < len(line):
                if in_multi_comment:
                    if line[i:i+2] == "*/":
                        in_multi_comment = False
                        i += 2
                    else:
                        i += 1
                    continue

                if line[i:i+2] == "/*":
                    in_multi_comment = True
                    i += 2
                    continue
                if line[i:i+2] == "//":
                    break

                char = line[i]
                if char in "({[":
                    stack.append((char, line_idx, i + 1))
                elif char in ")}]":
                    expected = pairs[char]
                    if not stack or stack[-1][0] != expected:
                        return FileIntegrityResult(
                            path=filename,
                            valid=False,
                            language=lang,
                            error_message=f"Unmatched closing delimiter '{char}' at line {line_idx}, column {i+1}",
                            line=line_idx,
                            column=i + 1,
                            snippet=line,
                        )
                    stack.pop()
                i += 1

        if stack:
            open_char, op_line, op_col = stack[-1]
            return FileIntegrityResult(
                path=filename,
                valid=False,
                language=lang,
                error_message=f"Unclosed delimiter '{open_char}' opened at line {op_line}, column {op_col}",
                line=op_line,
                column=op_col,
                snippet=lines[op_line - 1] if 0 < op_line <= len(lines) else None,
            )

        return FileIntegrityResult(path=filename, valid=True, language=lang)

    @classmethod
    def check_markdown(cls, content: str, filename: str = "<string>") -> FileIntegrityResult:
        """
        Markdown code fence verification:
        Ensures code fences (``` or ~~~) are properly paired and closed.
        """
        lines = content.splitlines()
        in_fence = False
        fence_char = ""
        fence_line = 0

        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                cur_char = stripped[:3]
                if not in_fence:
                    in_fence = True
                    fence_char = cur_char
                    fence_line = idx
                elif cur_char == fence_char:
                    in_fence = False

        if in_fence:
            return FileIntegrityResult(
                path=filename,
                valid=False,
                language="markdown",
                error_message=f"Unclosed code fence '{fence_char}' opened at line {fence_line}",
                line=fence_line,
            )
        return FileIntegrityResult(path=filename, valid=True, language="markdown")

    @classmethod
    def check_content(cls, content: str, filename: str) -> FileIntegrityResult:
        lang = cls.detect_language(filename)
        if not lang:
            return FileIntegrityResult(path=filename, valid=True, language="plain_text")

        if lang == "python":
            return cls.check_python(content, filename)
        elif lang == "json":
            return cls.check_json(content, filename)
        elif lang == "yaml":
            return cls.check_yaml(content, filename)
        elif lang == "toml":
            return cls.check_toml(content, filename)
        elif lang in ("javascript", "typescript"):
            return cls.check_javascript(content, filename, lang)
        elif lang == "markdown":
            return cls.check_markdown(content, filename)
        return FileIntegrityResult(path=filename, valid=True, language=lang)

    @classmethod
    def check_file(cls, file_path: Union[str, Path]) -> FileIntegrityResult:
        p = Path(file_path)
        if not p.exists() or not p.is_file():
            return FileIntegrityResult(
                path=str(p),
                valid=False,
                language="unknown",
                error_message=f"File '{file_path}' does not exist or is not a regular file.",
            )
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            return cls.check_content(content, str(p))
        except Exception as e:
            return FileIntegrityResult(
                path=str(p),
                valid=False,
                language="unknown",
                error_message=f"Failed to read file: {str(e)}",
            )

    @classmethod
    def check_workspace(
        cls,
        root_dir: Union[str, Path] = ".",
        paths: Optional[List[Union[str, Path]]] = None,
        ignores: Optional[Set[str]] = None,
        strict: bool = False,
    ) -> IntegrityReport:
        """
        Audits workspace files for syntax integrity.
        """
        root = Path(root_dir).resolve()
        ignore_names = ignores or {
            ".git", ".rollback", "__pycache__", ".pytest_cache",
            ".venv", "venv", "node_modules", ".DS_Store", "build", "dist"
        }

        results: List[FileIntegrityResult] = []

        if paths:
            files_to_check = [root / p if not Path(p).is_absolute() else Path(p) for p in paths]
        else:
            files_to_check = []
            for cur_root, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if d not in ignore_names]
                for file_name in files:
                    ext = Path(file_name).suffix.lower()
                    if ext in cls.EXTENSIONS:
                        files_to_check.append(Path(cur_root) / file_name)

        for file_path in sorted(files_to_check):
            if file_path.is_file():
                rel_path = str(file_path.relative_to(root)).replace("\\", "/") if file_path.is_relative_to(root) else str(file_path)
                res = cls.check_file(file_path)
                res.path = rel_path
                results.append(res)

        passed = sum(1 for r in results if r.valid)
        failed = sum(1 for r in results if not r.valid)
        report = IntegrityReport(
            files_checked=len(results),
            passed_count=passed,
            failed_count=failed,
            is_clean=(failed == 0),
            results=results,
        )

        if strict and failed > 0:
            err_details = "\n".join(f"- {f.path}: {f.error_message}" for f in report.failures)
            raise IntegrityError(f"Integrity check failed with {failed} errors:\n{err_details}")

        return report

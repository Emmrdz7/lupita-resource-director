"""Human/controller acceptance declarations captured before model execution.

Commands can only select an existing controller-configured verifier. Worker
output is never a source of expectations, commands, success or contract flags.
"""
from __future__ import annotations
import copy
import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

from .config import ConfigError, safe_relative_path

MAX_BYTES = 65536
MAX_CHECKS = 12
BEGIN = "[[LUPITA_ACCEPTANCE]]"
END = "[[/LUPITA_ACCEPTANCE]]"
KINDS = {"command", "file_exists", "file_contains", "json_fields", "json_exact", "file_regex", "text_exact"}
SEMANTIC_KINDS = KINDS - {"file_exists"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z")

def sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()

def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("Duplicate JSON object key in acceptance evidence")
        result[key] = value
    return result

def parse_json(text: str | bytes) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite number")))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ConfigError("Invalid strict JSON acceptance evidence") from exc

def _bounded_value(value: Any, depth=0, budget=None):
    budget = [4096] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0 or depth > 24:
        raise ConfigError("Acceptance JSON exceeds complexity bounds")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 256:
                raise ConfigError("Acceptance JSON keys must be bounded text")
            _bounded_value(item, depth + 1, budget)
    elif isinstance(value, list):
        for item in value:
            _bounded_value(item, depth + 1, budget)
    elif value is not None and type(value) not in {str, int, float, bool}:
        raise ConfigError("Acceptance expectations must be JSON values")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ConfigError("Acceptance expectations must be finite")

def deep_equal(actual: Any, expected: Any) -> bool:
    # Python bool/int equality must not turn true into an expected numeric 1.
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(deep_equal(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(deep_equal(a, b) for a, b in zip(actual, expected))
    return actual == expected

def plain_project_path(root: Path, path: str, *, must_exist=False) -> Path:
    root = Path(root).absolute()
    if root.resolve() != root or not root.is_dir():
        raise ConfigError("Acceptance root must be a plain existing project directory")
    for ancestor in (root, *root.parents):
        if ancestor.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(ancestor):
            raise ConfigError("Linked project roots are not acceptance evidence")
    original = Path(path)
    if original.is_absolute():
        try:
            original = original.relative_to(root)
        except ValueError as exc:
            raise ConfigError("Acceptance evidence must stay in this project") from exc
    if not str(original) or ".." in original.parts:
        raise ConfigError("Acceptance evidence path cannot traverse roots")
    safe = safe_relative_path(root, str(original))
    current = root
    for part in original.parts:
        current = current / part
        if current.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(current):
            raise ConfigError("Linked acceptance files or ancestors are refused")
    if must_exist and not safe.is_file():
        raise ConfigError("Acceptance source is missing")
    return safe

def safe_regex(pattern: str):
    """Bounded full-match dialect: no branches/lookarounds/backrefs; one variable repeat.

    This deliberately rejects expressions with exponential backtracking. Exact
    repeats and one simple variable repeat are allowed, without nested repeats.
    """
    if not isinstance(pattern, str) or not pattern or len(pattern) > 256:
        raise ConfigError("Acceptance regex must be bounded nonempty text")
    from re import _parser as parser
    try:
        parsed = parser.parse(pattern, 0)
    except re.error as exc:
        raise ConfigError("Invalid acceptance regex") from exc
    if parsed.state.flags & ~re.UNICODE:
        raise ConfigError("Regex flags are not accepted")
    variable = [0]
    def walk(tokens, in_repeat=False):
        for op, arg in tokens:
            name = str(op)
            if name in {"LITERAL", "NOT_LITERAL", "ANY", "AT", "CATEGORY"}:
                continue
            if name == "IN":
                if any(str(item) not in {"NEGATE", "LITERAL", "RANGE", "CATEGORY"} for item, _ in arg):
                    raise ConfigError("Unsupported acceptance character class")
            elif name == "SUBPATTERN":
                _, add_flags, del_flags, child = arg
                if add_flags or del_flags:
                    raise ConfigError("Regex flags are not accepted")
                walk(child, in_repeat)
            elif name in {"MAX_REPEAT", "MIN_REPEAT"}:
                low, high, child = arg
                if in_repeat or low > 65536 or (high != parser.MAXREPEAT and high > 65536):
                    raise ConfigError("Nested or oversized acceptance regex repetition")
                if low != high:
                    variable[0] += 1
                    if variable[0] > 1:
                        raise ConfigError("Only one variable regex repetition is allowed")
                walk(child, True)
            else:
                raise ConfigError("Unsupported acceptance regex operation")
    walk(parsed)
    return re.compile(pattern)

def mechanical_command(argv: list[str]) -> bool:
    """Recognize obvious syntax/style/existence checks that are not business proof.

    Unknown commands still require an explicit controller semantic criterion;
    this conservative list cannot establish that an arbitrary test is adequate.
    """
    lowered = [arg.lower() for arg in argv]
    program = Path(lowered[0]).stem
    static_programs = {"ruff", "flake8", "eslint", "mypy", "pyright", "pylint"}
    if program in static_programs:
        return True
    if "-m" in lowered:
        module_index = lowered.index("-m") + 1
        if module_index < len(lowered) and lowered[module_index] in {"py_compile", "compileall", *static_programs}:
            return True
    if program in {"node", "nodejs"} and any(arg in {"--check", "-c"} for arg in lowered[1:]):
        return True
    if program in {"bash", "dash", "zsh", "sh"} and any(arg in {"-n", "--noexec"} for arg in lowered[1:]):
        return True
    if program == "tsc" and "--noemit" in lowered:
        return True
    if program == "git" and "diff" in lowered and "--check" in lowered:
        return True
    if program in {"powershell", "pwsh"} and any("test-path" in arg for arg in lowered[1:]):
        return True
    return program == "test" and any(arg in {"-e", "-f", "-d"} for arg in lowered[1:])

def validate_check(check: dict, *, configured=False) -> dict:
    if not isinstance(check, dict) or not isinstance(check.get("id"), str) or not _ID.fullmatch(check["id"]):
        raise ConfigError("Each acceptance check requires a unique bounded id")
    kind = check.get("kind")
    if kind not in KINDS:
        raise ConfigError("Unsupported acceptance check kind")
    allowed = {"id", "kind", "acceptance_criterion", "description"}
    if kind == "command":
        if not configured:
            raise ConfigError("Acceptance files/tasks cannot introduce commands; select configured_checks")
        allowed |= {"argv", "cwd", "verifier_paths", "verifier_hashes", "sandbox_runtime", "native_backend"}
        argv = check.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
            raise ConfigError("Configured verifier requires a valid argument list")
    else:
        allowed |= {"path"}
        if kind in {"json_exact", "text_exact"}:
            allowed |= {"source"}
        if kind not in {"file_exists", "file_regex"}:
            allowed |= {"expected"}
        if kind == "file_regex":
            allowed |= {"pattern"}
        source = check.get("source", "file")
        if source not in {"file", "final_text"} or (source == "final_text" and kind not in {"json_exact", "text_exact"}):
            raise ConfigError("Unsupported acceptance evidence source")
        if source == "final_text":
            if "path" in check:
                raise ConfigError("Final text expectations cannot also select a file")
        elif not isinstance(check.get("path"), str) or not check["path"]:
            raise ConfigError("File acceptance checks require an own-project path")
        if kind == "file_regex":
            safe_regex(check.get("pattern"))
        elif kind != "file_exists":
            if "expected" not in check:
                raise ConfigError("Acceptance expectation must be declared before execution")
            expected = check["expected"]
            _bounded_value(expected)
            if kind in {"file_contains", "text_exact"} and (not isinstance(expected, str) or not expected):
                raise ConfigError("Text acceptance expectation must be nonempty")
            if kind == "json_fields" and (not isinstance(expected, dict) or not expected):
                raise ConfigError("JSON field expectations must be a nonempty object")
    unknown = set(check) - allowed
    if unknown:
        raise ConfigError("Unknown acceptance check fields: " + ", ".join(sorted(unknown)))
    criterion = check.get("acceptance_criterion", False)
    if type(criterion) is not bool:
        raise ConfigError("Acceptance criterion flag must be Boolean")
    result = copy.deepcopy(check)
    result["acceptance_criterion"] = kind in SEMANTIC_KINDS and criterion
    if kind == "command" and mechanical_command(result["argv"]):
        result["acceptance_criterion"] = False
    if len(canonical(result).encode("utf-8")) > MAX_BYTES:
        raise ConfigError("Acceptance check exceeds bounded size")
    return result

def _declaration(document: Any, project: str):
    if not isinstance(document, dict) or set(document) - {"version", "project", "checks", "configured_checks"}:
        raise ConfigError("Acceptance declaration has unsupported fields")
    if document.get("version") != 1 or type(document.get("version")) is not int:
        raise ConfigError("Acceptance declaration version must be 1")
    if "project" in document and document["project"] != project:
        raise ConfigError("Acceptance declaration belongs to another project")
    checks = document.get("checks", [])
    selected = document.get("configured_checks", [])
    if not isinstance(checks, list) or not isinstance(selected, list) or len(checks) + len(selected) > MAX_CHECKS:
        raise ConfigError("Acceptance declaration contains too many or invalid checks")
    if not all(isinstance(name, str) and _ID.fullmatch(name) for name in selected):
        raise ConfigError("Configured acceptance check ids must be bounded text")
    prepared = []
    for check in checks:
        candidate = copy.deepcopy(check)
        if not isinstance(candidate, dict):
            raise ConfigError("Acceptance check must be an object")
        candidate.setdefault("acceptance_criterion", candidate.get("kind") in SEMANTIC_KINDS)
        prepared.append(validate_check(candidate))
    return prepared, selected

def declarations(project: str, root: Path, *, acceptance_file=None, task=None):
    checks, selected, sources = [], [], []
    if acceptance_file is not None:
        if not isinstance(acceptance_file, (str, Path)):
            raise ConfigError("Acceptance file must be an own-project path")
        path = plain_project_path(root, str(acceptance_file), must_exist=True)
        folder = plain_project_path(root, ".ai-control/acceptance")
        if not path.is_relative_to(folder) or path == folder or path.stat().st_size > MAX_BYTES:
            raise ConfigError("Acceptance file must be at most 64 KiB in .ai-control/acceptance")
        raw = path.read_bytes()
        if not raw or len(raw) > MAX_BYTES:
            raise ConfigError("Acceptance file is empty or oversized")
        extra, names = _declaration(parse_json(raw), project)
        checks.extend(extra); selected.extend(names)
        sources.append({"kind": "file", "path": str(path), "sha256": sha(raw)})
    if task is not None:
        if not isinstance(task, str) or len(task.encode("utf-8")) > MAX_BYTES:
            raise ConfigError("Task acceptance input exceeds bounded text size")
        if BEGIN in task or END in task:
            if task.count(BEGIN) != 1 or task.count(END) != 1:
                raise ConfigError("Ambiguous structured task acceptance directive")
            before, after = task.split(BEGIN, 1)
            body, tail = after.split(END, 1)
            if (before and not before.endswith("\n")) or (tail and not tail.startswith("\n")):
                raise ConfigError("Structured acceptance markers must occupy their own lines")
            if not body.startswith("\n") or not body.endswith("\n"):
                raise ConfigError("Structured acceptance JSON must occupy separate lines")
            extra, names = _declaration(parse_json(body.strip()), project)
            checks.extend(extra); selected.extend(names)
            sources.append({"kind": "inline", "sha256": sha(body.strip())})
    if len(checks) + len(selected) > MAX_CHECKS:
        raise ConfigError("Combined acceptance directives exceed the check limit")
    return checks, list(dict.fromkeys(selected)), sources

def seal_contract(contract: dict) -> dict:
    result = copy.deepcopy(contract)
    result.pop("contract_sha256", None)
    result["contract_sha256"] = sha(canonical(result))
    return result

def contract_matches(contract: dict) -> bool:
    expected = contract.get("contract_sha256")
    return isinstance(expected, str) and seal_contract(contract)["contract_sha256"] == expected

def verify_sources(contract: dict, root: Path):
    for source in contract.get("acceptance_sources", []):
        if source.get("kind") == "inline":
            continue  # Its parsed expectation is covered by the frozen contract seal.
        if source.get("kind") != "file":
            raise ConfigError("Unknown acceptance source")
        path = plain_project_path(root, source["path"], must_exist=True)
        if path.stat().st_size > MAX_BYTES or sha(path.read_bytes()) != source.get("sha256"):
            raise ConfigError("Acceptance source changed after contract capture")
    source = contract.get("policy_source")
    if source is not None:
        path = Path(source["path"])
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 4*1024*1024 or sha(path.read_bytes()) != source.get("sha256"):
            raise ConfigError("Controller acceptance policy changed after contract capture")

def content_check(root: Path, check: dict, final_text: str):
    check = validate_check(check, configured=False)
    kind = check["kind"]
    artifact = None
    if check.get("source", "file") == "final_text":
        data = final_text.encode("utf-8")
        if len(data) > 4 * 1024 * 1024:
            raise ConfigError("Final text evidence exceeds bounded size")
    else:
        path = plain_project_path(root, check["path"], must_exist=True)
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ConfigError("Expected bounded evidence file is oversized")
        data = path.read_bytes(); artifact = (str(path), sha(data))
    if kind == "file_exists":
        passed = bool(data)
    elif kind in {"json_exact", "json_fields"}:
        value = parse_json(data)
        expected = check["expected"]
        if kind == "json_exact":
            passed = deep_equal(value, expected)
        else:
            passed = isinstance(value, dict) and all(key in value and deep_equal(value[key], item) for key, item in expected.items())
    else:
        text = data.decode("utf-8-sig")
        if kind == "file_contains":
            passed = check["expected"] in text
        elif kind == "text_exact":
            passed = text == check["expected"]
        elif kind == "file_regex":
            if len(text) > 65536:
                raise ConfigError("Regex evidence exceeds bounded length")
            passed = safe_regex(check["pattern"]).fullmatch(text) is not None
        else:
            raise ConfigError("Unsupported content acceptance kind")
    return {"id": check["id"], "kind": kind, "passed": passed, "evidence_hash": sha(data)}, artifact

from __future__ import annotations

import re
from pathlib import Path

SENSITIVE_EXACT_NAMES = {
    ".env",
    "auth.json",
    "credential.json",
    "credentials.json",
    "cookies.json",
    "cookies.sqlite",
    "id_rsa",
    "id_ed25519",
    "known_hosts",
}

SENSITIVE_SUFFIXES = {
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".kdbx",
}

DEFAULT_EXCLUDED_SEGMENTS = {
    ".git",
    ".tmp",
    "tmp",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "browser-profiles",
}

SUPPORTED_TEXT_SUFFIXES = {
    ".md",
    ".txt",
    ".sql",
    ".ps1",
    ".py",
    ".mjs",
    ".js",
    ".ts",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".csv",
    ".patch",
    ".xml",
    ".html",
    ".css",
    ".sh",
    ".bat",
    ".cmd",
    ".lkml",
    ".lookml",
}

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----.*?"
            r"-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
            re.IGNORECASE | re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_ACCESS_KEY]",
    ),
    (
        re.compile(r"\b(?:(?:gh[pousr]|github_pat)[_-]|glpat-)[A-Za-z0-9_\-]{20,}\b"),
        "[REDACTED_ACCESS_TOKEN]",
    ),
    (
        re.compile(r"\b(?:sk-(?:proj-|ant-api\d+-)?[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})\b"),
        "[REDACTED_ACCESS_TOKEN]",
    ),
    (
        re.compile(
            r'''(?i)(["'](?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|client[_-]?secret|authorization|cookie|set-cookie)["']\s*:\s*)("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')'''
        ),
        r'\1"[REDACTED]"',
    ),
    (
        re.compile(
            r"(?im)^(\s*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
            r"password|passwd|secret|client[_-]?secret)\s*[:=]\s*)"
            r"([^\r\n]+)$"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)\b(authorization\s*:\s*(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?im)^(\s*(?:cookie|set-cookie)\s*:\s*)[^\r\n]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)(https?://)[^\s/@:]+:[^\s/@]+@"),
        r"\1[REDACTED]@",
    ),
    (
        re.compile(r"(?i)([?&](?:api[_-]?key|access[_-]?token|token|password|secret|sig|signature)=)[^&#\s]+"),
        r"\1[REDACTED]",
    ),
]


def is_sensitive_name(path: Path) -> bool:
    lower = path.name.lower()
    if lower in SENSITIVE_EXACT_NAMES or lower.startswith(".env."):
        return True
    return path.suffix.lower() in SENSITIVE_SUFFIXES


def has_excluded_segment(path: Path, additional: set[str] | None = None) -> bool:
    excluded = set(DEFAULT_EXCLUDED_SEGMENTS)
    if additional:
        excluded.update(name.lower() for name in additional)
    return any(part.lower() in excluded for part in path.parts)


def is_supported_text(path: Path) -> bool:
    lower_name = path.name.lower()
    if path.suffix.lower() in SUPPORTED_TEXT_SUFFIXES:
        return True
    return (
        lower_name.endswith(".sql.template")
        or lower_name.endswith(".lkml.candidate")
        or lower_name.endswith(".lkml.template")
    )


def redact_secrets(text: str) -> tuple[str, int]:
    redacted = text
    count = 0
    for pattern, replacement in _SECRET_PATTERNS:
        redacted, matches = pattern.subn(replacement, redacted)
        count += matches
    return redacted, count


def looks_binary(data: bytes) -> bool:
    if b"\x00" in data[:8192]:
        return True
    if not data:
        return False
    sample = data[:8192]
    control = sum(
        1
        for byte in sample
        if byte < 9 or (13 < byte < 32)
    )
    return control / max(len(sample), 1) > 0.08

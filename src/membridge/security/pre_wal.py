from __future__ import annotations

import math
import re
from collections import Counter

_OPEN_TAG_RE = re.compile(r"\[membridge_context\b", re.IGNORECASE)
_CLOSE_TAG_RE = re.compile(r"\[/membridge_context\]", re.IGNORECASE)
_CONTEXT_BLOCK_RE = re.compile(
    r"(?<!\\)\[membridge_context[^\]]*\].*?(?<!\\)\[/membridge_context\]",
    re.IGNORECASE | re.DOTALL,
)

# 알려진 시크릿 패턴 (Ch.3 §1.3)
_KNOWN_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("PEM_KEY", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("OPENAI_KEY", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GITHUB_PAT", re.compile(r"\b(?:ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("DB_URI_PASSWORD", re.compile(r"(?<=://)([^:\s/@]+):([^@\s/]+)(?=@)")),
]

_HEX_CANDIDATE_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_SENSITIVE_KW_RE = re.compile(
    r"(?:key|secret|token|password|passwd|auth|bearer|credential|api)",
    re.IGNORECASE,
)
_ALNUM_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/_=-]{24,}\b")
# MemBridge 내부 ID(ULID 기반)는 고엔트로피 시크릿이 아니므로 마스킹 대상에서 제외한다.
_INTERNAL_ID_RE = re.compile(
    r"^(?:mem|dec|syn|moc|skl|rev|evt|sess)_[0-9A-Za-z]{16,40}$"
)


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    length = len(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def escape_context_tags(text: str) -> str:
    """렌더링 시 본문 내부의 [membridge_context] 태그를 이스케이프해 스트립 정규식 우회를 차단한다."""
    escaped = _OPEN_TAG_RE.sub(r"\\[membridge_context", text)
    escaped = _CLOSE_TAG_RE.sub(r"\\[/membridge_context]", escaped)
    return escaped


def wrap_context_block(body: str, header_attrs: str = "") -> str:
    escaped = escape_context_tags(body)
    attr_part = f" {header_attrs.strip()}" if header_attrs.strip() else ""
    return f"[membridge_context{attr_part}]\n{escaped}\n[/membridge_context]"


def strip_context_blocks(text: str) -> str:
    """WAL 적재 전 최외곽 [membridge_context ...][/membridge_context] 블록을 제거한다."""
    return _CONTEXT_BLOCK_RE.sub("", text).strip()


def mask_secrets(text: str) -> tuple[str, list[str]]:
    """정규식 + Hex(주변 40자 키워드 결합) + 고엔트로피(>=24자, >=4.3) 시크릿 마스킹."""
    findings: list[str] = []
    masked = text

    for label, pattern in _KNOWN_SECRET_PATTERNS:
        if label == "DB_URI_PASSWORD":
            def _repl_db(m: re.Match[str]) -> str:
                findings.append(label)
                return f"{m.group(1)}:[REDACTED:{label}]"
            masked = pattern.sub(_repl_db, masked)
        else:
            def _repl(m: re.Match[str], lbl: str = label) -> str:
                findings.append(lbl)
                return f"[REDACTED:{lbl}]"
            masked = pattern.sub(_repl, masked)

    # Hex 전용 규칙: 32자 이상 hex AND 같은 문장/줄 내 주변 40자 이내 민감 키워드 존재 (Git 커밋 해시 오탐 방지)
    def _repl_hex(m: re.Match[str]) -> str:
        left_raw = masked[max(0, m.start() - 40) : m.start()]
        right_raw = masked[m.end() : min(len(masked), m.end() + 40)]
        left_clause = re.split(r"[\n;]|\.\s+", left_raw)[-1]
        right_clause = re.split(r"[\n;]|\.\s+", right_raw)[0]
        window = left_clause + " " + right_clause
        if _SENSITIVE_KW_RE.search(window):
            findings.append("HEX_SECRET")
            return "[REDACTED:HEX_SECRET]"
        return m.group(0)

    masked = _HEX_CANDIDATE_RE.sub(_repl_hex, masked)

    # 일반 고엔트로피 영숫자/Base64 규칙 (길이 >= 24 AND 엔트로피 >= 4.3, 순수 hex는 제외)
    def _repl_entropy(m: re.Match[str]) -> str:
        token = m.group(0)
        if token.startswith("REDACTED"):
            return token
        if _INTERNAL_ID_RE.match(token):
            # [dec_01MAJ...] 같은 내부 기억/이벤트/리비전 ID 인용은 마스킹하지 않는다
            return token
        if _HEX_CANDIDATE_RE.fullmatch(token):
            return token
        if shannon_entropy(token) >= 4.3:
            findings.append("HIGH_ENTROPY")
            return "[REDACTED:HIGH_ENTROPY]"
        return token

    masked = _ALNUM_CANDIDATE_RE.sub(_repl_entropy, masked)
    return masked, findings


def sanitize_for_wal(text: str) -> tuple[str, list[str]]:
    """Pre-WAL 파이프라인: 주입 컨텍스트 블록 제거 -> 시크릿 마스킹."""
    stripped = strip_context_blocks(text)
    return mask_secrets(stripped)

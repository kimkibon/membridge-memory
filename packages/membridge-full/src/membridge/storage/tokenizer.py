import re

_TOKEN_RE = re.compile(r"[0-9A-Za-z_]+|[가-힣]+")


def tokenize_ko_en(text: str) -> str:
    """FTS5 unicode61용 경량 전처리: 영문/숫자는 원형 유지, 한글은 2-gram 분해(조사 대응)."""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        word = match.group(0)
        if "가" <= word[0] <= "힣" and len(word) >= 2:
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
        else:
            tokens.append(word)
    return " ".join(tokens)

"""Pure business rules: parsing the code table and splitting a tally string.

No database or Flask imports live here, so the split rules can be tested on
their own.
"""

from __future__ import annotations


MAX_CODE_LENGTH = 6
MAX_CODES = 2000
MAX_CARGO_LENGTH = 100
MAX_CODE_STRING = 600
MAX_TICKETS = 500


class CodeTableError(Exception):
    """Raised when a submitted code table is malformed."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("；".join(errors))


def parse_code_table(text: str) -> dict[str, str]:
    """Parse a whole code table in ``code,cargo`` line format.

    The whole table is replaced on import, so duplicate codes are always an
    error.  Blank lines and lines beginning with ``#`` are ignored.
    """
    if text is None:
        text = ""

    codes: dict[str, str] = {}
    errors: list[str] = []
    seen_at: dict[str, int] = {}

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if len(codes) >= MAX_CODES:
            errors.append(f"码表最多允许 {MAX_CODES} 条记录")
            break

        line = line.replace("，", ",")
        if "," in line:
            code, cargo = line.split(",", 1)
        elif "\t" in line:
            code, cargo = line.split("\t", 1)
        else:
            errors.append(f"第 {line_no} 行缺少分隔符（应为“简码,货名”）")
            continue

        code = code.strip()
        cargo = cargo.strip()

        if not code:
            errors.append(f"第 {line_no} 行简码为空")
            continue
        if len(code) > MAX_CODE_LENGTH:
            errors.append(
                f"第 {line_no} 行简码超长（最多 {MAX_CODE_LENGTH} 个字符）：{code}"
            )
            continue
        if any(ch.isspace() for ch in code):
            errors.append(f"第 {line_no} 行简码不能含空白：{code}")
            continue
        if not cargo:
            errors.append(f"第 {line_no} 行货名为空：{code}")
            continue
        if len(cargo) > MAX_CARGO_LENGTH:
            errors.append(f"第 {line_no} 行货名超长（最多 {MAX_CARGO_LENGTH} 个字符）")
            continue
        if code in codes:
            errors.append(
                f"第 {line_no} 行简码重复：{code}（首次出现在第 {seen_at[code]} 行）"
            )
            continue

        codes[code] = cargo
        seen_at[code] = line_no

    if not codes and not errors:
        errors.append("码表为空，至少需要一条“简码,货名”记录")
    if errors:
        raise CodeTableError(errors)
    return codes


def find_segmentations(
    code_string: str,
    ticket_count: int,
    codes: dict[str, str],
    limit: int = 2,
) -> list[list[str]]:
    """Return up to ``limit`` distinct ways to split into ``ticket_count`` codes.

    Every segment must be a code from the table and must be 1..6 characters
    long.  Returning at most two ways is enough for the UI (list two, or know
    that a split is unique); ``limit`` can be raised by callers/tests.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if not code_string or ticket_count <= 0:
        return []
    if ticket_count > MAX_TICKETS or len(code_string) > MAX_CODE_STRING:
        return []
    if ticket_count > len(code_string):
        return []

    n = len(code_string)
    cache: dict[tuple[int, int], list[list[str]]] = {}

    def solve(pos: int, remaining: int) -> list[list[str]]:
        key = (pos, remaining)
        if key in cache:
            return cache[key]

        if remaining == 0:
            result = [[]] if pos == n else []
            cache[key] = result
            return result
        if pos >= n:
            cache[key] = []
            return cache[key]

        chars_left = n - pos
        # Each remaining ticket consumes at least one and at most six chars.
        if chars_left < remaining or chars_left > remaining * MAX_CODE_LENGTH:
            cache[key] = []
            return cache[key]

        result: list[list[str]] = []
        for length in range(1, min(MAX_CODE_LENGTH, chars_left) + 1):
            fragment = code_string[pos : pos + length]
            if fragment not in codes:
                continue
            for suffix in solve(pos + length, remaining - 1):
                result.append([fragment, *suffix])
                if len(result) >= limit:
                    cache[key] = result
                    return result

        cache[key] = result
        return result

    return solve(0, ticket_count)


def format_segmentation(segmentation: list[str], codes: dict[str, str]) -> str:
    """Human-readable ticket-order representation used in messages."""
    return " → ".join(f"{code} {codes.get(code, '（码表中已无此码）')}" for code in segmentation)

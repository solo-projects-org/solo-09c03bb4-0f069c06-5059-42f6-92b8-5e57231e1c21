"""Test splitting rules and the code-table parser."""

import pytest

from freight.app import DEFAULT_SEED_CODES
from freight.logic import (
    CodeTableError,
    find_segmentations,
    format_segmentation,
    parse_code_table,
)

CODES = parse_code_table(DEFAULT_SEED_CODES)


def test_parse_ignores_blank_and_comment_lines():
    codes = parse_code_table("# 注释\n\nA,螺纹钢\nBC,无缝管\n")
    assert codes == {"A": "螺纹钢", "BC": "无缝管"}


def test_parse_accepts_tabs_and_fullwidth_commas():
    assert parse_code_table("A\t螺纹钢\nB，圆钢") == {"A": "螺纹钢", "B": "圆钢"}


def test_parse_allows_six_character_codes():
    codes = parse_code_table("A,螺纹钢\nABCDEF,六位货")
    assert codes == {"A": "螺纹钢", "ABCDEF": "六位货"}


@pytest.mark.parametrize(
    "text,fragment",
    [
        ("", "为空"),
        ("# 只有注释", "为空"),
        ("A,螺纹钢\nA,圆钢", "重复"),
        ("ABCDEFG,七位码", "超长"),
        ("A B,货", "空白"),
        ("A,", "货名为空"),
        (",螺纹钢", "简码为空"),
        ("没有分隔符", "分隔符"),
    ],
)
def test_parse_rejects_bad_tables(text, fragment):
    with pytest.raises(CodeTableError) as exc:
        parse_code_table(text)
    assert any(fragment in error for error in exc.value.errors)


def test_parse_duplicate_reports_both_lines():
    with pytest.raises(CodeTableError) as exc:
        parse_code_table("A,螺纹钢\nB,圆钢\nA,角钢")
    message = exc.value.errors[0]
    assert "第 3 行" in message and "第 1 行" in message


def test_parse_strips_padding():
    assert parse_code_table("  A  ,  螺纹钢  ") == {"A": "螺纹钢"}


def test_unique_split():
    assert find_segmentations("ABCACADE", 4, CODES, limit=2) == [
        ["ABC", "AC", "A", "DE"]
    ]


def test_ambiguous_returns_two_ways_in_order():
    ways = find_segmentations("AABCD", 3, CODES, limit=2)
    assert ways == [["A", "AB", "CD"], ["A", "ABC", "D"]]


def test_unknown_characters_yield_no_split():
    assert find_segmentations("ZZZ", 3, CODES) == []


def test_ticket_count_must_be_coverable():
    assert find_segmentations("AB", 3, CODES) == []
    assert find_segmentations("ABCDE", 1, CODES) == []
    assert find_segmentations("ABCDE", 2, CODES) != []


def test_single_six_character_code_covers_one_ticket():
    codes = parse_code_table("ABCDEF,六位货")
    assert find_segmentations("ABCDEF", 1, codes) == [["ABCDEF"]]


def test_limit_controls_how_many_ways_are_returned():
    ways = find_segmentations("DEABC", 3, CODES, limit=10)
    assert len(ways) == 3
    assert len(find_segmentations("DEABC", 3, CODES, limit=1)) == 1


def test_non_positive_ticket_count_returns_nothing():
    assert find_segmentations("A", 0, CODES) == []
    assert find_segmentations("", 1, CODES) == []


def test_empty_code_table_returns_nothing():
    assert find_segmentations("ABC", 3, {}) == []


def test_format_segmentation_marks_missing_code():
    assert format_segmentation(["A", "ZZ"], {"A": "螺纹钢"}) == (
        "A 螺纹钢 → ZZ （码表中已无此码）"
    )

"""End-to-end tests of the warehouse web flow (preview, import, table swap)."""

import re

import pytest

from freight.app import DEFAULT_SEED_CODES, SAMPLE_DOC, create_app


@pytest.fixture()
def client(tmp_path):
    database = str(tmp_path / "test.sqlite")
    app = create_app(database)
    app.config.update(TESTING=True, SECRET_KEY="test-secret")
    with app.test_client() as test_client:
        yield test_client


def html(response) -> str:
    return response.get_data(as_text=True)


def submit(client, code_string, ticket_count, doc_no="NEW-1"):
    return client.post(
        "/preview",
        data={
            "doc_no": doc_no,
            "code_string": code_string,
            "ticket_count": str(ticket_count),
        },
    )


def preview_token(response) -> str:
    return re.search(r"preview=([0-9a-f]+)", response.headers["Location"]).group(1)


def import_doc(client, doc_no, code_string, ticket_count):
    token = preview_token(submit(client, code_string, ticket_count, doc_no))
    response = client.post("/confirm", data={"token": token})
    assert response.status_code == 302
    return response


def replace(client, text):
    return client.post("/code-table", data={"code_table": text})


# --- preview: none / ambiguous / unique -----------------------------------


def test_index_shows_seeded_document_and_sample_hint(client):
    body = html(client.get("/"))
    assert "TH-2026-0001" in body
    assert SAMPLE_DOC["doc_no"] in body


def test_unsplittable_document_is_refused_with_message(client):
    response = submit(client, "AABCDE", 2, doc_no="BAD-1")
    assert response.status_code == 302
    home = html(client.get(response.headers["Location"]))
    assert "拼不出" in home
    assert "BAD-1" not in home.split("已入仓单据")[1]  # not imported


def test_ambiguous_document_lists_two_ways_and_cannot_confirm(client):
    response = submit(client, "AABCD", 3, doc_no="AMB-1")
    body = html(client.get(response.headers["Location"]))
    assert "有多种切法" in body
    assert "切法一" in body and "切法二" in body
    assert "A 螺纹钢" in body
    assert "AB 带钢" in body and "ABC 方钢" in body
    assert "/confirm" not in body


def test_unique_document_shows_preview_and_confirm_imports(client):
    token = preview_token(submit(client, "ABEBCACD", 4, doc_no="OK-1"))
    body = html(client.get("/?preview=" + token))
    assert "切法唯一" in body
    assert "确认入仓" in body

    confirm = client.post("/confirm", data={"token": token})
    detail = html(client.get(confirm.headers["Location"]))
    assert "OK-1" in detail
    assert "带钢" in detail and "扁钢" in detail

    response = submit(client, "ABEBCACD", 4, doc_no="OK-1")
    assert "只能入仓一次" in html(client.get(response.headers["Location"]))


def test_ticket_order_is_preserved_in_detail(client):
    import_doc(client, "ORDER-1", "ABCACADE", 4)
    detail = html(client.get("/document/ORDER-1"))
    rows = re.findall(r"<td>(\d+)</td>", detail)
    assert rows[:4] == ["1", "2", "3", "4"]
    codes = re.findall(r"<td><code>(.*?)</code></td>", detail)
    assert codes[:4] == ["ABC", "AC", "A", "DE"]


def test_two_open_previews_for_same_number_only_import_once(client):
    first = preview_token(submit(client, "ABEBCACD", 4, doc_no="DUP-1"))
    second = preview_token(submit(client, "ABEBCACD", 4, doc_no="DUP-1"))
    assert first != second
    client.post("/confirm", data={"token": first})
    response = client.post("/confirm", data={"token": second})
    assert "只能入仓一次" in html(client.get(response.headers["Location"]))
    assert html(client.get("/document/DUP-1")).count("票序") == 1


def test_bad_input_is_rejected_and_not_imported(client):
    cases = [
        ("", "AB", "2"),
        ("DOC", "AB", "abc"),
        ("DOC", "AB", "0"),
        ("DOC", "A B", "2"),
        ("DOC", "", "2"),
        ("bad/no", "A B", "2"),
    ]
    for doc_no, code_string, tickets in cases:
        response = submit(client, code_string, tickets, doc_no=doc_no)
        assert response.status_code == 400
        assert "flash-error" in html(response)
    assert "DOC" not in html(client.get("/"))


# --- whole-table replacement ---------------------------------------------


def test_table_replacement_success_updates_table(client):
    # G/冷轧卷板 is not used by any imported document.
    table = DEFAULT_SEED_CODES.replace("冷轧卷板", "冷轧卷板（新）")
    response = replace(client, table)
    assert response.status_code == 302
    page = html(client.get("/code-table"))
    assert "码表已整份更换" in page
    assert "冷轧卷板（新）" in page


def test_table_that_breaks_a_document_is_refused_and_reports_doc_no(client):
    # Drop DE: seeded TH-2026-0001 (ABC AC A DE) can no longer split.
    table = "\n".join(
        line
        for line in DEFAULT_SEED_CODES.splitlines()
        if not line.startswith("DE,")
    )
    response = replace(client, table)
    assert response.status_code == 409
    body = html(response)
    assert "TH-2026-0001" in body
    assert "拆不出" in body
    assert "DE" in html(client.get("/code-table"))
    assert "中厚板" in html(client.get("/document/TH-2026-0001"))


def test_table_that_makes_document_ambiguous_is_refused(client):
    import_doc(client, "U-2", "ABCACADE", 4)
    # Adding CA makes ABCACADE also split as ABC A CA DE.
    table_with_extra = DEFAULT_SEED_CODES + "\nCA,其他货\n"
    response = replace(client, table_with_extra)
    assert response.status_code == 409
    body = html(response)
    assert "U-2" in body
    assert "多解" in body


def test_table_that_changes_cargo_name_is_refused(client):
    import_doc(client, "NAME-1", "ABEBCACD", 4)
    response = replace(client, DEFAULT_SEED_CODES.replace("带钢", "带钢（新）"))
    assert response.status_code == 409
    body = html(response)
    assert "NAME-1" in body
    assert "货名" in body
    # stored snapshot keeps the original name
    assert "带钢" in html(client.get("/document/NAME-1"))
    assert "带钢（新）" not in html(client.get("/document/NAME-1"))


def test_table_that_changes_ticket_order_is_refused(client):
    # Removing ABC/BCA/AB/AC and adding a 5-char code changes the only split.
    table = "\n".join(
        line
        for line in DEFAULT_SEED_CODES.splitlines()
        if not line.startswith(("ABC,", "BCA,", "AB,", "AC,"))
    )
    table += "\nABCA,新货\n"
    response = replace(client, table)
    assert response.status_code == 409
    assert "TH-2026-0001" in html(response)


def test_malformed_table_is_rejected_without_touching_state(client):
    before = html(client.get("/code-table"))
    response = replace(client, "A,螺纹钢\nA,圆钢\nBADLINE\n")
    assert response.status_code == 400
    body = html(response)
    assert "重复" in body and "分隔符" in body
    assert html(client.get("/code-table")) == before


def test_successful_table_swap_invalidates_open_preview(client):
    token = preview_token(submit(client, "ABEBCACD", 4, doc_no="STALE-1"))
    assert f'action="/confirm"' in html(client.get("/?preview=" + token))

    response = replace(client, DEFAULT_SEED_CODES.replace("冷轧卷板", "冷轧卷板（新）"))
    assert response.status_code == 302

    stale = html(client.get("/?preview=" + token))
    assert "已失效" in stale
    assert 'action="/confirm"' not in stale

    confirm = client.post("/confirm", data={"token": token})
    assert "已失效" in html(client.get(confirm.headers["Location"]))
    assert "STALE-1" not in html(client.get("/"))


def test_preview_made_against_old_table_cannot_be_confirmed(client):
    token = preview_token(submit(client, "ABEBCACD", 4, doc_no="STALE-2"))
    table = DEFAULT_SEED_CODES.replace("冷轧卷板", "冷轧卷板（新）")
    assert replace(client, table).status_code == 302
    assert replace(client, DEFAULT_SEED_CODES).status_code == 302

    home = html(client.get("/?preview=" + token))
    assert "已失效" in home
    assert "STALE-2" not in html(client.get("/"))


def test_documents_survive_table_swap(client):
    import_doc(client, "SURVIVE-1", "ABEBCACD", 4)
    codes = DEFAULT_SEED_CODES.replace("冷轧卷板", "冷轧卷板（新）")
    assert replace(client, codes).status_code == 302
    detail = html(client.get("/document/SURVIVE-1"))
    assert "带钢" in detail and "扁钢" in detail
    assert "冷轧卷板" not in detail


# --- home-page cargo search and paging ------------------------------------


def import_many(client, prefix, code_string, ticket_count, count):
    for i in range(count):
        import_doc(client, f"{prefix}-{i:02d}", code_string, ticket_count)


def open_round(client, cargo):
    """Follow the search form redirect to the frozen round URL."""
    response = client.get("/", query_string={"cargo": cargo})
    assert response.status_code == 302
    return response.headers["Location"]


def list_table(body: str) -> str:
    """The document table rows only (ignores flash messages and the form)."""
    start = body.find("<tbody>", body.find('id="document-table"'))
    end = body.find("</tbody>", start)
    return body[start:end] if start >= 0 else ""


def table_row_doc_nos(body: str) -> list[str]:
    """First cell of each result row (doc no), in page order."""
    rows = re.findall(r"<tr>(.*?)</tr>", list_table(body), re.S)
    return [
        re.search(r"<td>([^<]+)</td>", row).group(1)
        for row in rows
        if "<td>" in row
    ]


def test_unfiltered_home_pages_newest_import_first(client):
    import_many(client, "PAGE", "AA", 2, 21)
    first = html(client.get("/"))
    assert "第 1 / 2 页" in first
    table = list_table(first)
    assert "PAGE-20" in table
    assert "PAGE-01" in table
    assert "PAGE-00" not in table

    second = html(client.get("/?page=2"))
    assert "第 2 / 2 页" in second
    second_table = list_table(second)
    assert "PAGE-00" in second_table
    assert "PAGE-20" not in second_table


def test_search_by_cargo_counts_tickets_and_orders_by_hits_then_import(client):
    import_doc(client, "HIT-1", "A", 1)      # seeded TH-2026-0001 also has one 螺纹钢
    import_doc(client, "HIT-2", "AA", 2)
    import_doc(client, "HIT-3", "AAA", 3)
    body = html(client.get(open_round(client, "螺纹钢")))
    rows = re.findall(r"<td>(HIT-\d)</td>\s*<td><strong>(\d)</strong>", list_table(body))
    assert rows == [("HIT-3", "3"), ("HIT-2", "2"), ("HIT-1", "1")]
    assert "共 4 张匹配单" in body
    assert table_row_doc_nos(body).count("TH-2026-0001") == 1


def test_search_tie_lists_later_import_first(client):
    import_doc(client, "TIE-1", "A", 1)
    import_doc(client, "TIE-2", "A", 1)
    body = html(client.get(open_round(client, "螺纹钢")))
    rows = re.findall(r"<td>(TIE-\d)</td>", list_table(body))
    assert rows[:2] == ["TIE-2", "TIE-1"]


def test_search_counts_same_cargo_name_under_different_codes(client):
    table = DEFAULT_SEED_CODES + "Z,螺纹钢\n"
    assert replace(client, table).status_code == 302
    import_doc(client, "ALIAS-1", "ZA", 2)   # both tickets are 螺纹钢
    import_doc(client, "ALIAS-2", "A", 1)
    body = html(client.get(open_round(client, "螺纹钢")))
    rows = re.findall(r"<td>(ALIAS-\d)</td>\s*<td><strong>(\d)</strong>", list_table(body))
    assert rows == [("ALIAS-1", "2"), ("ALIAS-2", "1")]


def test_search_only_lists_matching_documents_once(client):
    import_doc(client, "ONCE-1", "AA", 2)
    import_doc(client, "OTHER-1", "ABEBCACD", 4)   # no 螺纹钢
    body = html(client.get(open_round(client, "螺纹钢")))
    table = list_table(body)
    assert table_row_doc_nos(body).count("ONCE-1") == 1
    assert "OTHER-1" not in table
    # the seeded document also carries one 螺纹钢 ticket
    assert "共 2 张匹配单" in body


def test_round_freezes_scope_across_pages_and_refresh(client):
    import_many(client, "FROZEN", "AA", 2, 24)
    location = open_round(client, "螺纹钢")
    first = html(client.get(location))
    assert "第 1 / 2 页" in first
    assert "共 25 张匹配单" in first   # 24 new + seeded document

    # Import a matching document after the round was opened.
    import_doc(client, "LATE-1", "AA", 2)

    # Page 2 and a refresh of the round keep the original 25-document scope.
    second = html(client.get(location + "&page=2"))
    assert "第 2 / 2 页" in second
    assert "LATE-1" not in list_table(second)
    refreshed = html(client.get(location))
    assert "共 25 张匹配单" in refreshed
    assert "LATE-1" not in list_table(refreshed)

    # A new round picks the late document up.
    new_location = open_round(client, "螺纹钢")
    body = html(client.get(new_location))
    assert "共 26 张匹配单" in body
    assert "LATE-1" in list_table(body)


def test_search_page_only_reads_one_page(client, tmp_path, monkeypatch):
    import_many(client, "LIMIT", "AA", 2, 30)
    location = open_round(client, "螺纹钢")
    assert "第 1 / 2 页" in html(client.get(location))

    from freight import app as app_module

    seen_offsets = []
    original = app_module.db.list_search_hits_page

    def spy(conn, round_id, offset, limit):
        seen_offsets.append((offset, limit))
        return original(conn, round_id, offset, limit)

    monkeypatch.setattr(app_module.db, "list_search_hits_page", spy)
    html(client.get(location + "&page=2"))
    assert seen_offsets == [(20, app_module.PAGE_SIZE)]

    seen_offsets.clear()
    html(client.get(location))
    assert seen_offsets == [(0, app_module.PAGE_SIZE)]


def test_failed_search_read_shows_retry_and_no_partial_rows(client):
    import_doc(client, "FAIL-1", "AA", 2)
    location = open_round(client, "螺纹钢")
    assert "FAIL-1" in list_table(html(client.get(location)))

    from freight import app as app_module

    def explode(*args, **kwargs):
        raise __import__("sqlite3").OperationalError("database unavailable")

    original = app_module.db.find_search_round
    app_module.db.find_search_round = explode
    try:
        response = client.get(location)
    finally:
        app_module.db.find_search_round = original

    body = html(response)
    assert response.status_code == 503
    assert "取数失败" in body and "重试" in body
    assert "FAIL-1" not in list_table(body)
    assert "<table" not in body.split("document-list")[1]

    # After the failure clears, the same URL works again.
    assert "FAIL-1" in list_table(html(client.get(location)))


def test_failed_unfiltered_read_shows_retry(client):
    import_doc(client, "FAIL-2", "AA", 2)

    from freight import app as app_module

    def explode(*args, **kwargs):
        raise __import__("sqlite3").OperationalError("database unavailable")

    original = app_module.db.count_documents
    app_module.db.count_documents = explode
    try:
        response = client.get("/")
    finally:
        app_module.db.count_documents = original

    body = html(response)
    assert response.status_code == 503
    assert "取数失败" in body
    assert "FAIL-2" not in list_table(body)


def test_full_pagination_returns_each_match_once_in_order(client):
    # Hits cycle 1..4 so ordering has ties; the tie-break is the later import.
    for i in range(40):
        tickets = (i % 4) + 1
        import_doc(client, f"ALL-{i:02d}", "A" * tickets, tickets)

    location = open_round(client, "螺纹钢")
    seen = []
    url = location
    while url:
        body = html(client.get(url))
        seen += [
            (doc_no, int(hits))
            for doc_no, hits in re.findall(
                r"<td>(ALL-\d\d)</td>\s*\n\s*<td><strong>(\d+)</strong>",
                list_table(body),
            )
        ]
        nexts = re.findall(r'href="([^"]*)">下一页', body)
        url = nexts[0].replace("&amp;", "&") if nexts else None

    expected = sorted(
        [(f"ALL-{i:02d}", (i % 4) + 1) for i in range(40)],
        key=lambda item: (-item[1], -int(item[0][4:])),
    )
    # The seeded document also carries one 螺纹钢 ticket; it is matched too
    # but has no "ALL-" doc no, so only the ALL rows are compared here.
    assert len(seen) == 40
    assert len({doc_no for doc_no, _ in seen}) == 40
    assert seen == expected

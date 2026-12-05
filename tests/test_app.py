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

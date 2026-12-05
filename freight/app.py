"""Flask application for the freight-settlement warehouse.

Workflow:
  enter a source document (doc no, code string, ticket count)
    -> preview the split (0 / 1 / 2+ ways)
    -> only a unique split can be confirmed into the warehouse
  a whole new code table can be imported, but only when it does not break any
  already-imported document (unparseable, ambiguous, or changed cargo lines).

The home page also lists imported documents, either in import order or
filtered by a cargo name.  A cargo search opens a frozen "round" over the
warehouse as it stood at search time; refreshes and later pages re-read only
that round's ticket-count snapshot, one page at a time.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3

from flask import (
    Blueprint,
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db
from .logic import (
    MAX_CARGO_LENGTH,
    MAX_CODE_STRING,
    MAX_TICKETS,
    CodeTableError,
    find_segmentations,
    format_segmentation,
    parse_code_table,
)

PAGE_SIZE = 20
# How many search rounds are kept around.  A round is a read-only snapshot and
# a page request reuses it, so keeping a few lets several tabs paginate at once.
SEARCH_ROUNDS_KEPT = 50

# Reference (demo) table.  The long codes are exactly what make the sample
# documents ambiguous or unique, so they are useful for trying the rules.
DEFAULT_SEED_CODES = """\
A,螺纹钢
B,圆钢
C,角钢
D,槽钢
E,H型钢
F,热轧卷板
G,冷轧卷板
AB,带钢
AC,焊管
BC,无缝管
ABC,方钢
BCA,扁钢
CD,镀锌板
CE,彩涂板
DE,中厚板
"""

# Already-imported on first boot: it lets you see how a table change is
# refused when it would alter stored cargo lines.
SEED_IMPORTED_DOC = {
    "doc_no": "TH-2026-0001",
    "code_string": "ABCACADE",   # unique: ABC AC A DE
    "ticket_count": 4,
}

# Suggested document for the entry form (not imported, so you can try it).
SAMPLE_DOC = {
    "doc_no": "TH-2026-0002",
    "code_string": "ABEBCACD",   # unique: AB E BCA CD
    "ticket_count": 4,
}

DOC_NO_PATTERN = re.compile(r"^[A-Za-z0-9_\-./#]{1,40}$")


def create_app(database_path: str | None = None, *, seed: bool = True) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("FREIGHT_SECRET_KEY") or secrets.token_hex(32)
    if database_path is None:
        database_path = os.environ.get(
            "FREIGHT_DB",
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "freight.sqlite"),
        )
    app.config["DATABASE"] = database_path
    parent = os.path.dirname(os.path.abspath(database_path))
    os.makedirs(parent or ".", exist_ok=True)
    db.init_db(database_path)

    if seed:
        _seed_if_empty(database_path)

    app.register_blueprint(bp)
    return app


def _seed_if_empty(database_path: str) -> None:
    """First boot only: reference table plus one imported document."""
    with db.transaction(database_path) as conn:
        has_table = conn.execute("SELECT COUNT(*) AS n FROM code_table").fetchone()["n"]
        if has_table:
            return
        codes = parse_code_table(DEFAULT_SEED_CODES)
        db.replace_code_table(conn, codes, "seed")
        if db.find_document(conn, SEED_IMPORTED_DOC["doc_no"]) is None:
            outcome = _split(
                SEED_IMPORTED_DOC["code_string"],
                SEED_IMPORTED_DOC["ticket_count"],
                codes,
            )
            if outcome["status"] == "unique":
                db.insert_document(
                    conn,
                    SEED_IMPORTED_DOC["doc_no"],
                    SEED_IMPORTED_DOC["code_string"],
                    SEED_IMPORTED_DOC["ticket_count"],
                    outcome["segmentation"],
                    codes,
                )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _database() -> str:
    from flask import current_app

    return current_app.config["DATABASE"]


def _validate_doc_input(doc_no: str, code_string: str, ticket_count_raw: str):
    """Return ``(doc_no, code_string, ticket_count, errors)``."""
    errors: list[str] = []
    doc_no = (doc_no or "").strip()
    code_string = (code_string or "").strip()
    ticket_raw = (ticket_count_raw or "").strip()

    if not doc_no:
        errors.append("请填写单号")
    elif not DOC_NO_PATTERN.match(doc_no):
        errors.append("单号只能包含字母、数字及 _ - . / #，最长 40 个字符")

    if not code_string:
        errors.append("请填写连写简码")
    elif len(code_string) > MAX_CODE_STRING:
        errors.append(f"简码串过长（最多 {MAX_CODE_STRING} 个字符）")
    elif any(ch.isspace() for ch in code_string):
        errors.append("简码串不能包含空白字符")

    ticket_count = 0
    if not ticket_raw:
        errors.append("请填写实点票数")
    elif not ticket_raw.isdigit():
        errors.append("实点票数必须是正整数")
    else:
        ticket_count = int(ticket_raw)
        if ticket_count < 1:
            errors.append("实点票数必须大于 0")
        elif ticket_count > MAX_TICKETS:
            errors.append(f"实点票数过大（最多 {MAX_TICKETS}）")

    return doc_no, code_string, ticket_count, errors


def _split(code_string: str, ticket_count: int, codes: dict[str, str]) -> dict:
    """Classify a document against a table.

    ``status`` is ``none`` (no split), ``ambiguous`` (two or more distinct
    splits) or ``unique`` (exactly one).  ``ways`` holds up to two splits.
    """
    if not codes:
        return {"status": "none", "ways": [], "segmentation": None}
    ways = find_segmentations(code_string, ticket_count, codes, limit=2)
    if not ways:
        status = "none"
    elif len(ways) > 1:
        status = "ambiguous"
    else:
        status = "unique"
    return {
        "status": status,
        "ways": ways,
        "segmentation": ways[0] if status == "unique" else None,
    }


def _check_documents_against_table(conn, codes: dict[str, str]) -> list[dict]:
    """Return conflicts for every imported document against a candidate table.

    A conflict means the candidate table would:
      * make the document unsplittable;
      * make it have several splits;
      * resolve to a different ticket order of codes;
      * relabel a cargo name that was actually stored.
    """
    conflicts = []
    for doc in db.read_all_documents(conn):
        stored_seg = json.loads(doc["segmentation"])
        outcome = _split(doc["code_string"], doc["ticket_count"], codes)
        reasons: list[str] = []

        if outcome["status"] == "none":
            reasons.append("新码表拆不出该单")
        elif outcome["status"] == "ambiguous":
            first = format_segmentation(outcome["ways"][0], codes)
            second = format_segmentation(outcome["ways"][1], codes)
            reasons.append(f"新码表出现多解（至少两种：{first} ／ {second}）")
        else:
            seg = outcome["segmentation"]
            if seg != stored_seg:
                reasons.append(
                    "新码表的唯一拆法改变了票序："
                    f"{format_segmentation(stored_seg, codes)} → "
                    f"{format_segmentation(seg, codes)}"
                )
            else:
                for line in db.read_document_lines(conn, doc["doc_id"]):
                    new_cargo = codes[line["code"]]
                    if new_cargo != line["cargo"]:
                        reasons.append(
                            f"第 {line['ticket_no']} 票（{line['code']}）货名将由"
                            f"“{line['cargo']}”改为“{new_cargo}”"
                        )
        if reasons:
            conflicts.append({"doc_no": doc["doc_no"], "reasons": reasons})
    return conflicts


def _new_version() -> str:
    return "table-" + secrets.token_hex(8)


def _replace_table_or_render_conflicts(codes: dict[str, str], submitted: str):
    """Swap the table when safe; otherwise render the page with conflicts."""
    database = _database()
    conn = db.connect(database)
    try:
        conflicts = _check_documents_against_table(conn, codes)
        if conflicts:
            return render_template(
                "code_table.html",
                codes=db.read_code_table(conn),
                table_version=db.read_table_version(conn),
                conflicts=conflicts,
                submitted=submitted,
                form_errors=None,
            ), 409

        db.replace_code_table(conn, codes, _new_version())
        # A successful swap invalidates every outstanding preview; nothing may
        # be confirmed without being previewed/checked against the new table.
        conn.execute("DELETE FROM previews")
        conn.commit()
    finally:
        conn.close()

    flash("码表已整份更换，已入仓单据全部复核通过。旧预览已作废，请重新核对。", "success")
    return redirect(url_for("main.code_table"))


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------

bp = Blueprint("main", __name__)


# ---------------------------------------------------------------------------
# search rounds and paging
# ---------------------------------------------------------------------------

# The cargo page is served in three situations:
#   * ``round`` given -> read that round's frozen snapshot (refresh / later page);
#   * ``cargo`` given without a round -> open a new round (one scan) and
#     redirect to it, so a browser refresh reuses the same warehouse range;
#   * no cargo -> plain import order, one page at a time.
# A ``s`` argument forces a new round even when a ``cargo`` name is also given
# (the explicit re-open link); plain ``?cargo=`` without ``s`` starts a new
# round too, because the redirect replaces it with a ``round`` URL.
# Every path reads at most PAGE_SIZE documents and never touches ticket lines,
# so paging never re-reads earlier pages or the per-ticket detail.


def _page_number(raw) -> int:
    try:
        page = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, page)


def _round_id(raw):
    if raw in (None, ""):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _page_url(cargo: str, round_id, page: int, *, new_round: bool = False) -> str:
    args = {}
    if round_id:
        # A round URL carries the round id, so reloading it re-reads the same
        # frozen snapshot rather than starting a new scan.  The cargo name is
        # kept alongside only as a hint, used if the round no longer exists.
        args["round"] = round_id
    if cargo:
        args["cargo"] = cargo
    if new_round and round_id is None and cargo:
        # Plain ``?cargo=`` would replay the newest round; a hint makes the
        # explicit "re-open" link actually start a fresh scan.
        args["s"] = "1"
    if page > 1:
        args["page"] = page
    return url_for("main.index", **args)


def _make_view(
    *,
    cargo: str,
    round_id,
    page: int,
    rows: list[dict],
    total: int,
    opened_at: str | None = None,
    notice: str | None = None,
    error: bool = False,
) -> dict:
    page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), page_count)
    if error or notice:
        total = 0
        page_count = 1
        rows = []
        page = 1
    return {
        "cargo": cargo,
        "round_id": round_id,
        "page": page,
        "page_count": page_count,
        "total": total,
        "page_size": PAGE_SIZE,
        "rows": rows,
        "has_prev": page > 1,
        "has_next": page < page_count,
        "opened_at": opened_at,
        "notice": notice,
        "error": error,
        "prev_url": _page_url(cargo, round_id, page - 1),
        "next_url": _page_url(cargo, round_id, page + 1),
        "retry_url": _page_url(cargo, round_id, page),
        "new_search_url": _page_url(cargo, None, 1, new_round=True),
    }


def _unfiltered_view(database: str, page: int) -> dict:
    """Newest import first, one page at a time, when no cargo is chosen."""
    conn = db.connect(database)
    try:
        total = db.count_documents(conn)
        page = min(max(1, page), max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
        rows = db.list_documents_page(conn, (page - 1) * PAGE_SIZE, PAGE_SIZE)
    finally:
        conn.close()
    return _make_view(
        cargo="",
        round_id=None,
        page=page,
        rows=[
            {
                "doc_no": row["doc_no"],
                "ticket_count": row["ticket_count"],
                "imported_at": row["imported_at"],
            }
            for row in rows
        ],
        total=total,
    )


def _round_view(database: str, round_row, page: int) -> dict:
    """One page of a frozen search round; reads only the hits snapshot."""
    cargo = round_row["cargo"]
    conn = db.connect(database)
    try:
        total = db.count_search_hits(conn, round_row["round_id"])
        page = min(max(1, page), max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
        rows = db.list_search_hits_page(
            conn, round_row["round_id"], (page - 1) * PAGE_SIZE, PAGE_SIZE
        )
    finally:
        conn.close()
    return _make_view(
        cargo=cargo,
        round_id=round_row["round_id"],
        page=page,
        rows=[{"doc_no": row["doc_no"], "hits": row["hits"]} for row in rows],
        total=total,
        opened_at=round_row["created_at"],
    )


def _load_preview(database: str, token: str | None):
    if not token:
        return None
    conn = db.connect(database)
    try:
        row = db.find_preview(conn, token)
        version = db.read_table_version(conn)
        codes = db.read_code_table(conn)
    finally:
        conn.close()
    if row is None:
        flash("预览不存在或已失效（码表可能已更换）；请重新核对并预览后再确认。", "error")
        return None
    if row["table_version"] != version:
        return {"stale": True, "doc_no": row["doc_no"], "token": token}
    seg = json.loads(row["segmentation"])
    return {
        "stale": False,
        "token": token,
        "doc_no": row["doc_no"],
        "code_string": row["code_string"],
        "ticket_count": row["ticket_count"],
        "segmentation": seg,
        "lines": [
            {"ticket_no": i, "code": code, "cargo": codes[code]}
            for i, code in enumerate(seg, start=1)
        ],
    }


@bp.route("/", methods=["GET"])
def index():
    database = _database()
    cargo = (request.args.get("cargo") or "").strip()
    round_id = _round_id(request.args.get("round"))
    page = _page_number(request.args.get("page"))
    # Any ``s`` value means "start a new search round" even when a plain
    # ``?cargo=`` URL would otherwise reuse the newest existing round.
    fresh = request.args.get("s") is not None

    status = 200
    try:
        preview = _load_preview(database, request.args.get("preview"))

        if round_id is not None and not fresh:
            conn = db.connect(database)
            try:
                round_row = db.find_search_round(conn, round_id)
            finally:
                conn.close()
            if round_row is not None:
                documents = _round_view(database, round_row, page)
            elif cargo:
                # The round was pruned: reopen for the cargo name.
                return _open_round_and_redirect(database, cargo)
            else:
                documents = _make_view(
                    cargo="",
                    round_id=None,
                    page=1,
                    rows=[],
                    total=0,
                    notice="这次翻查已失效（可能开得太久已被清理），请重新查找货名。",
                )
        elif cargo:
            return _open_round_and_redirect(database, cargo)
        else:
            documents = _unfiltered_view(database, page)

        stats = _home_stats(database)
    except sqlite3.Error:
        # A failed read must not produce a page with missing entries: the
        # whole list is replaced by a retry message.
        status = 503
        preview = None
        stats = {"table_version": "", "code_count": 0, "cargo_names": []}
        documents = _make_view(
            cargo=cargo,
            round_id=round_id,
            page=page,
            rows=[],
            total=0,
            error=True,
        )

    return render_template(
        "index.html",
        view=documents,
        preview=preview,
        sample=SAMPLE_DOC,
        cargo_names=stats["cargo_names"],
        table_version=stats["table_version"],
        code_count=stats["code_count"],
        form_values={"doc_no": "", "code_string": "", "ticket_count": ""},
    ), status


def _open_round_and_redirect(database: str, cargo: str):
    """Scan once, open a round, then redirect so a refresh keeps the range."""
    if not (0 < len(cargo) <= MAX_CARGO_LENGTH):
        return render_template(
            "index.html",
            view=_make_view(
                cargo=cargo,
                round_id=None,
                page=1,
                rows=[],
                total=0,
                notice="货名过长，请核对。",
            ),
            preview=None,
            sample=SAMPLE_DOC,
            cargo_names=[],
            table_version="",
            code_count=0,
            form_values={"doc_no": "", "code_string": "", "ticket_count": ""},
        ), 400
    conn = db.connect(database)
    try:
        round_id = db.create_search_round(conn, cargo)
        db.prune_search_rounds(conn, SEARCH_ROUNDS_KEPT)
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("main.index", round=round_id))


def _home_stats(database: str) -> dict:
    conn = db.connect(database)
    try:
        version = db.read_table_version(conn)
        codes = db.read_code_table(conn)
        imported = db.list_imported_cargo_names(conn)
    finally:
        conn.close()
    return {
        "table_version": version,
        "code_count": len(codes),
        # Offer both current table names and names stored at import time, so
        # an older cargo name can still be searched after a table swap.
        "cargo_names": sorted({*imported, *codes.values()}),
    }


def _render_index(database: str, *, form_values=None):
    """Render the home page for form-error paths (no list paging involved)."""
    try:
        documents = _unfiltered_view(database, 1)
        stats = _home_stats(database)
    except sqlite3.Error:
        documents = _make_view(cargo="", round_id=None, page=1, rows=[], total=0, error=True)
        stats = {"table_version": "", "code_count": 0, "cargo_names": []}
    return render_template(
        "index.html",
        view=documents,
        preview=None,
        sample=SAMPLE_DOC,
        cargo_names=stats["cargo_names"],
        table_version=stats["table_version"],
        code_count=stats["code_count"],
        form_values=form_values
        or {"doc_no": "", "code_string": "", "ticket_count": ""},
    )


@bp.route("/preview", methods=["POST"])
def preview():
    database = _database()
    doc_no, code_string, ticket_count, errors = _validate_doc_input(
        request.form.get("doc_no"),
        request.form.get("code_string"),
        request.form.get("ticket_count"),
    )
    if errors:
        for error in errors:
            flash(error, "error")
        return _render_index(database), 400

    conn = db.connect(database)
    try:
        codes = db.read_code_table(conn)
        version = db.read_table_version(conn)
        already = db.find_document(conn, doc_no)
    finally:
        conn.close()

    if already is not None:
        flash(f"单号 {doc_no} 已入仓；同一单号只能入仓一次。", "error")
        return redirect(url_for("main.index"))

    outcome = _split(code_string, ticket_count, codes)

    if outcome["status"] == "none":
        flash(
            f"单号 {doc_no}：按 {ticket_count} 票拼不出码串“{code_string}”，"
            "请核对原单或码表。",
            "error",
        )
        return redirect(url_for("main.index"))

    if outcome["status"] == "ambiguous":
        flash(
            f"单号 {doc_no}：码串“{code_string}”按 {ticket_count} 票有多种切法，"
            "不能入仓，请补充信息或修正码表。",
            "error",
        )
        flash("切法一：" + format_segmentation(outcome["ways"][0], codes), "way")
        flash("切法二：" + format_segmentation(outcome["ways"][1], codes), "way")
        return redirect(url_for("main.index"))

    token = secrets.token_hex(24)
    db.save_preview(
        database,
        token,
        doc_no,
        code_string,
        ticket_count,
        outcome["segmentation"],
        version,
    )
    return redirect(url_for("main.index", preview=token))


@bp.route("/confirm", methods=["POST"])
def confirm():
    database = _database()
    token = request.form.get("token", "")
    conn = db.connect(database)
    try:
        row = db.find_preview(conn, token)
        if row is None:
            flash("预览不存在或已失效（码表可能已更换）；请重新核对并预览后再确认。", "error")
            return redirect(url_for("main.index"))

        version = db.read_table_version(conn)
        if row["table_version"] != version:
            db.delete_preview(conn, token)
            conn.commit()
            flash("码表已更换，旧预览已作废，请重新核对后预览。", "error")
            return redirect(url_for("main.index"))

        if db.find_document(conn, row["doc_no"]) is not None:
            db.delete_preview(conn, token)
            conn.commit()
            flash(f"单号 {row['doc_no']} 已入仓；同一单号只能入仓一次。", "error")
            return redirect(url_for("main.index"))

        codes = db.read_code_table(conn)
        stored_seg = json.loads(row["segmentation"])
        outcome = _split(row["code_string"], row["ticket_count"], codes)
        if outcome["status"] != "unique" or outcome["segmentation"] != stored_seg:
            db.delete_preview(conn, token)
            conn.commit()
            flash("预览与当前码表不一致，请重新预览核对。", "error")
            return redirect(url_for("main.index"))

        try:
            db.insert_document(
                conn,
                row["doc_no"],
                row["code_string"],
                row["ticket_count"],
                stored_seg,
                codes,
            )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            db.delete_preview(conn, token)
            conn.commit()
            flash(f"单号 {row['doc_no']} 已入仓；同一单号只能入仓一次。", "error")
            return redirect(url_for("main.index"))

        db.delete_preview(conn, token)
        conn.commit()
    finally:
        conn.close()

    flash(f"单号 {row['doc_no']} 已入仓，共 {row['ticket_count']} 票。", "success")
    return redirect(url_for("main.document_detail", doc_no=row["doc_no"]))


@bp.route("/document/<path:doc_no>", methods=["GET"])
def document_detail(doc_no):
    database = _database()
    doc = db.get_document(database, doc_no)
    if doc is None:
        abort(404)
    return render_template(
        "document.html",
        doc=doc,
        lines=db.get_document_lines(database, doc["doc_id"]),
        segmentation=json.loads(doc["segmentation"]),
    )


@bp.route("/code-table", methods=["GET"])
def code_table():
    database = _database()
    codes = db.get_code_table(database)
    return render_template(
        "code_table.html",
        codes=codes,
        table_version=db.get_table_version(database),
        conflicts=None,
        submitted="\n".join(f"{code},{cargo}" for code, cargo in codes.items()),
        form_errors=None,
    )


@bp.route("/code-table", methods=["POST"])
def replace_table():
    database = _database()
    raw = request.form.get("code_table", "")
    try:
        codes = parse_code_table(raw)
    except CodeTableError as exc:
        return render_template(
            "code_table.html",
            codes=db.get_code_table(database),
            table_version=db.get_table_version(database),
            conflicts=None,
            submitted=raw,
            form_errors=exc.errors,
        ), 400
    return _replace_table_or_render_conflicts(codes, raw)


@bp.route("/code-table/default", methods=["POST"])
def reset_default_table():
    try:
        codes = parse_code_table(DEFAULT_SEED_CODES)
    except CodeTableError as exc:  # pragma: no cover - static content
        abort(500)
    return _replace_table_or_render_conflicts(codes, DEFAULT_SEED_CODES)


@bp.route("/health", methods=["GET"])
def health():
    """Docker healthcheck; also proves the database is readable."""
    conn = db.connect(_database())
    try:
        conn.execute("SELECT 1 FROM code_table LIMIT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok"}, 200


@bp.app_errorhandler(404)
def not_found(_err):
    return render_template("404.html"), 404


@bp.app_errorhandler(500)
def internal_error(_err):
    """A dropped database connection must not show a half-built page."""
    if request.path == "/" and request.args.get("round"):
        return render_template(
            "index.html",
            view=_make_view(
                cargo=(request.args.get("cargo") or "").strip(),
                round_id=_round_id(request.args.get("round")),
                page=_page_number(request.args.get("page")),
                rows=[],
                total=0,
                error=True,
            ),
            preview=None,
            sample=SAMPLE_DOC,
            cargo_names=[],
            table_version="",
            code_count=0,
            form_values={"doc_no": "", "code_string": "", "ticket_count": ""},
        ), 503
    return render_template("500.html"), 500

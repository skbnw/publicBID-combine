"""Stable server-rendered web app for government procurement search."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from html import escape
import csv
import io
import os
import re
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse
import psycopg
from psycopg import sql
from psycopg.rows import dict_row


APP_TITLE = "政府調達検索β"
GBIZ_INFO_URL = "https://info.gbiz.go.jp/hojin/ichiran"
CORPORATION_NUMBER_RE = re.compile(r"^\d{13}$")
SEARCH_RESULT_LIMIT = 100
NO_SELECTION = "指定なし"
CONSULTING_ALL = "すべて"
CONSULTING_BROAD = "広義（周辺領域を含む）"
CONSULTING_STRICT = "狭義（コンサル中核）"

MINISTRY_DISPLAY_ORDER = [
    "内閣官房",
    "内閣法制局",
    "人事院",
    "内閣府",
    "デジタル庁",
    "復興庁",
    "総務省",
    "法務省",
    "外務省",
    "財務省",
    "文部科学省",
    "厚生労働省",
    "農林水産省",
    "経済産業省",
    "国土交通省",
    "環境省",
    "防衛省",
    "警察庁",
    "金融庁",
    "消費者庁",
    "こども家庭庁",
    "消防庁",
]

BIDDING_METHOD_DISPLAY_ORDER = [
    "一般競争入札・最低価格",
    "一般競争入札・総合評価",
    "一般競争入札・複数落札",
    "一般競争入札・最高価格",
    "指名競争入札・最低価格",
    "指名競争入札・総合評価",
    "指名競争入札・複数落札",
    "指名競争入札・最高価格",
    "随意契約・複数業者",
    "随意契約・オープンカウンタ",
    "随意契約・特定業者",
    "随意契約・公募型プロポーザル",
    "随意契約・複数業者・少額",
    "随意契約・オープンカウンタ・少額",
    "随意契約・特定業者・少額",
    "随意契約・公募型プロポーザル・少額",
]


app = FastAPI(title=APP_TITLE)


def database_url() -> str:
    value = os.getenv("DATABASE_URL", "").strip().lstrip("\ufeff")
    if not value:
        raise RuntimeError("DATABASE_URL is not configured")
    return value


def database_schema() -> str:
    return os.getenv("DB_SCHEMA", "procurement").strip() or "procurement"


def table_name(name: str = "procurements") -> str:
    """Return a schema-qualified, safely quoted table name (e.g. "procurement"."procurements")."""
    return sql.Identifier(database_schema(), name).as_string(None)


@contextmanager
def db_connection():
    connection = psycopg.connect(
        database_url(),
        autocommit=True,
        connect_timeout=10,
        prepare_threshold=None,
        row_factory=dict_row,
    )
    try:
        # Do not rely on a session-level search_path: DATABASE_URL points to the
        # Supabase transaction-mode pooler (port 6543), where consecutive
        # statements may run on different server connections and session state
        # set by an earlier statement is not guaranteed to carry over.
        # All table references are schema-qualified instead (see table_name()).
        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout TO '30s'")
        yield connection
    finally:
        connection.close()


def fetch_all(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
    with db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, params or [])
            return list(cursor.fetchall())


def fetch_one(sql: str, params: list[Any] | None = None) -> dict[str, Any] | None:
    rows = fetch_all(sql, params)
    return rows[0] if rows else None


def sort_ministries(names: list[str]) -> list[str]:
    order = {name: index for index, name in enumerate(MINISTRY_DISPLAY_ORDER)}
    return sorted(names, key=lambda name: (order.get(name, 10_000), name))


def sort_bidding_methods(names: list[str]) -> list[str]:
    order = {name: index for index, name in enumerate(BIDDING_METHOD_DISPLAY_ORDER)}
    return sorted(names, key=lambda name: (order.get(name, 10_000), name))


@dataclass
class SearchOptions:
    vendors: list[str]
    bodies: list[str]
    bidding_methods: list[str]
    year_min: int
    year_max: int


def load_options() -> SearchOptions:
    years = fetch_one(f"SELECT MIN(fiscal_year) AS lo, MAX(fiscal_year) AS hi FROM {table_name()} WHERE analysis_included")
    vendors = [
        row["vendor_name_canonical"]
        for row in fetch_all(
            f"""
            SELECT vendor_name_canonical
            FROM {table_name()}
            WHERE analysis_included
              AND consulting_flag_broad
              AND COALESCE(vendor_name_canonical, '') <> ''
            GROUP BY vendor_name_canonical
            ORDER BY SUM(award_amount_yen) DESC NULLS LAST, COUNT(*) DESC
            LIMIT 120
            """
        )
    ]
    bodies = [
        row["ordering_body_name"]
        for row in fetch_all(
            f"""
            SELECT ordering_body_name, MIN(ministry_name) AS ministry_name
            FROM {table_name()}
            WHERE analysis_included
              AND COALESCE(ordering_body_name, '') <> ''
            GROUP BY ordering_body_name
            ORDER BY COUNT(*) DESC, SUM(award_amount_yen) DESC NULLS LAST
            LIMIT 150
            """
        )
    ]
    methods = [
        row["bidding_method_name"]
        for row in fetch_all(
            f"""
            SELECT bidding_method_name
            FROM {table_name()}
            WHERE analysis_included
              AND COALESCE(bidding_method_name, '') <> ''
            GROUP BY bidding_method_name
            """
        )
    ]
    return SearchOptions(
        vendors=[NO_SELECTION, *vendors],
        bodies=[NO_SELECTION, *sort_ministries(bodies)],
        bidding_methods=[NO_SELECTION, *sort_bidding_methods(methods)],
        year_min=int(years["lo"] or 2013) if years else 2013,
        year_max=int(years["hi"] or 2026) if years else 2026,
    )


def yen_oku(value: Any) -> str:
    amount = float(value or 0)
    return f"{amount / 100_000_000:,.1f}億円"


def google_search_url(*parts: Any) -> str:
    query = " ".join(str(part).strip() for part in parts if str(part or "").strip())
    return "https://www.google.com/search?" + urlencode({"q": query})


def normalized_corporation_number(*candidates: Any) -> str:
    for raw in candidates:
        digits = re.sub(r"\D", "", str(raw or "").strip())
        if CORPORATION_NUMBER_RE.fullmatch(digits):
            return digits
    return ""


def gbiz_info_url(corporation_number: str) -> str:
    return f"{GBIZ_INFO_URL}?hojinBango={corporation_number}"


def external_links_cell(row: dict[str, Any]) -> str:
    title = str(row.get("procurement_title") or "").strip()
    body_name = str(row.get("ordering_body_name") or "").strip()
    links: list[str] = []
    if title or body_name:
        href = escape(google_search_url(title, body_name), quote=True)
        links.append(f'<a href="{href}" target="_blank" rel="noopener">Google</a>')
    corp_no = normalized_corporation_number(row.get("corporation_number"), row.get("reference_id"))
    if corp_no:
        href = escape(gbiz_info_url(corp_no), quote=True)
        links.append(f'<a href="{href}" target="_blank" rel="noopener">gBiz</a>')
    if not links:
        return "<td></td>"
    return '<td class="ext-links">' + " ".join(links) + "</td>"


def selected(value: str, current: str) -> str:
    return " selected" if value == current else ""


def option_tags(values: list[str], current: str) -> str:
    return "\n".join(f'<option value="{escape(v)}"{selected(v, current)}>{escape(v)}</option>' for v in values)


def build_filters(params: dict[str, str]) -> tuple[str, list[Any]]:
    where = ["analysis_included", "fiscal_year BETWEEN %s AND %s"]
    values: list[Any] = [
        int(params.get("year_from") or 2013),
        int(params.get("year_to") or 2026),
    ]
    keyword = params.get("keyword", "").strip()
    vendor_pick = params.get("vendor_pick", NO_SELECTION)
    vendor_text = params.get("vendor_text", "").strip()
    body_pick = params.get("body_pick", NO_SELECTION)
    bidding_method = params.get("bidding_method", NO_SELECTION)
    consulting = params.get("consulting", CONSULTING_ALL)
    if keyword:
        where.append("procurement_title ILIKE %s")
        values.append(f"%{keyword}%")
    if vendor_pick and vendor_pick != NO_SELECTION:
        where.append("vendor_name_canonical = %s")
        values.append(vendor_pick)
    elif vendor_text:
        where.append("vendor_name_canonical ILIKE %s")
        values.append(f"%{vendor_text}%")
    if body_pick and body_pick != NO_SELECTION:
        where.append("ordering_body_name = %s")
        values.append(body_pick)
    if bidding_method and bidding_method != NO_SELECTION:
        where.append("bidding_method_name = %s")
        values.append(bidding_method)
    if consulting == CONSULTING_BROAD:
        where.append("consulting_flag_broad")
    elif consulting == CONSULTING_STRICT:
        where.append("consulting_flag_strict")
    return " AND ".join(where), values


def search_results(params: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    predicate, values = build_filters(params)
    summary = fetch_one(
        f"SELECT COUNT(*) AS n, COALESCE(SUM(award_amount_yen), 0) AS amount FROM {table_name()} WHERE {predicate}",
        values,
    ) or {"n": 0, "amount": 0}
    rows = fetch_all(
        f"""
        SELECT record_id, fiscal_year, contract_date, procurement_title,
               ordering_body_name, vendor_name_canonical, award_amount_yen,
               bidding_method_name, consulting_categories,
               corporation_number, reference_id
        FROM {table_name()}
        WHERE {predicate}
        ORDER BY contract_date DESC NULLS LAST
        LIMIT {SEARCH_RESULT_LIMIT}
        """,
        values,
    )
    return summary, rows


RESULTS_HELP = (
    "『Google』で案件名＋発注機関のWeb検索（仕様書・関連資料など）、"
    "『gBiz』で受注法人のGビズインフォページを新しいタブで開きます。"
    "調達案件番号の『コピー』ボタンは必要に応じてご活用ください。"
)

PAGE_SCRIPT = """
<script>
(function () {
  var toastTimer = null;

  function fallbackCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "0";
    area.style.left = "-9999px";
    document.body.appendChild(area);
    area.focus();
    area.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (err) {
      ok = false;
    }
    document.body.removeChild(area);
    return ok;
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () {
        if (!fallbackCopy(text)) {
          return Promise.reject(new Error("copy failed"));
        }
      });
    }
    return fallbackCopy(text) ? Promise.resolve() : Promise.reject(new Error("copy failed"));
  }

  function showToast(message) {
    var toast = document.getElementById("copy-toast");
    if (!toast) {
      return;
    }
    toast.textContent = message;
    toast.classList.add("is-visible");
    if (toastTimer) {
      clearTimeout(toastTimer);
    }
    toastTimer = setTimeout(function () {
      toast.classList.remove("is-visible");
    }, 5000);
  }

  function copyProcurementItemNo(itemNo) {
    if (!itemNo) {
      return;
    }
    copyText(itemNo).then(function () {
      showToast("調達案件番号 " + itemNo + " をコピーしました");
    }).catch(function () {
      showToast("コピーできませんでした。調達案件番号 " + itemNo + " を手動でコピーしてください");
    });
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("button.js-copy-item-no");
    if (button) {
      event.preventDefault();
      copyProcurementItemNo(button.getAttribute("data-item-no") || "");
    }
  });
})();
</script>
"""


def layout(content: str) -> str:
    page = """<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__APP_TITLE__</title>
  <style>
    body { font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; color: #17202a; background: #f6f8fb; }
    header { background: #14213d; color: white; padding: 24px 32px; }
    main { padding: 24px 32px 48px; max-width: 1280px; margin: 0 auto; }
    .card { background: white; border: 1px solid #d9e2ec; border-radius: 12px; padding: 20px; margin-bottom: 18px; box-shadow: 0 1px 2px rgba(15,23,42,.04); }
    .grid { display: grid; grid-template-columns: repeat(3, minmax(220px, 1fr)); gap: 16px; }
    label { display: block; font-weight: 700; margin-bottom: 6px; }
    input, select { box-sizing: border-box; width: 100%; padding: 9px 10px; border: 1px solid #bcccdc; border-radius: 8px; font-size: 15px; background: white; }
    button, .button { display: inline-block; background: #1d4ed8; color: white; border: none; border-radius: 8px; padding: 10px 16px; font-weight: 700; text-decoration: none; cursor: pointer; }
    .muted { color: #62748e; }
    .notice { background: #f8fafc; border: 1px solid #d9e2ec; border-radius: 8px; padding: 12px 14px; margin: 0 0 14px; font-size: 14px; line-height: 1.65; color: #334e68; }
    .metrics { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }
    .metric { background: #eef4ff; border-radius: 10px; padding: 14px; }
    .metric div:first-child { color: #486581; font-size: 13px; }
    .metric div:last-child { font-size: 22px; font-weight: 800; margin-top: 4px; }
    table { width: 100%; border-collapse: collapse; font-size: 14px; }
    th, td { border-bottom: 1px solid #e5eaf0; text-align: left; padding: 9px 8px; vertical-align: top; }
    th { background: #f0f4f8; position: sticky; top: 0; }
    .table-wrap { overflow-x: auto; }
    .ext-links { white-space: nowrap; }
    .ext-links a { margin-right: 8px; }
    .ext-links a:last-child { margin-right: 0; }
    .item-no { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; font-variant-numeric: tabular-nums; }
    button.copy-btn { background: #fff; color: #1d4ed8; border: 1px solid #bfdbfe; border-radius: 6px; padding: 2px 8px; font-size: 12px; font-weight: 600; line-height: 1.4; }
    button.copy-btn:hover { background: #eff6ff; }
    .toast { position: fixed; right: 20px; bottom: 20px; z-index: 1000; background: #14213d; color: #fff; padding: 12px 16px; border-radius: 10px; box-shadow: 0 8px 24px rgba(15,23,42,.2); max-width: min(420px, calc(100vw - 32px)); font-size: 14px; line-height: 1.55; opacity: 0; transform: translateY(8px); pointer-events: none; transition: opacity .2s ease, transform .2s ease; }
    .toast.is-visible { opacity: 1; transform: translateY(0); }
    footer { color: #62748e; font-size: 13px; padding: 20px 32px 40px; max-width: 1280px; margin: 0 auto; }
    @media (max-width: 860px) { .grid, .metrics { grid-template-columns: 1fr; } main, header { padding-left: 16px; padding-right: 16px; } }
  </style>
</head>
<body>
<header>
  <h1>__APP_TITLE__</h1>
  <div>出典：調達ポータル（<a href="https://www.p-portal.go.jp/" style="color:inherit">https://www.p-portal.go.jp/</a>）の落札実績オープンデータを加工して作成</div>
</header>
<main>__CONTENT__</main>
<footer>© 2026 Government Procurement Search β project. 出典：調達ポータル（https://www.p-portal.go.jp/）を加工して作成（政府標準利用規約 第2.0版に準拠）。コンサル判定タグ・正規化社名等は本サイトが付与したもので、国が作成したものではありません。本サイトは非公式の研究用試作版です。</footer>
<div id="copy-toast" class="toast" role="status" aria-live="polite"></div>
__PAGE_SCRIPT__
</body>
</html>"""
    return (
        page.replace("__APP_TITLE__", escape(APP_TITLE))
        .replace("__CONTENT__", content)
        .replace("__PAGE_SCRIPT__", PAGE_SCRIPT)
    )


def item_no_cell(record_id: Any) -> str:
    item_no = str(record_id or "").strip()
    if not item_no:
        return "<td></td>"
    safe = escape(item_no)
    return (
        '<td><span class="item-no">'
        f"<span>{safe}</span>"
        f'<button type="button" class="copy-btn js-copy-item-no" data-item-no="{safe}" title="調達案件番号をコピー">コピー</button>'
        "</span></td>"
    )


def render_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return '<p class="muted">この条件に一致する表示対象データはありませんでした。</p>'
    body = []
    for row in rows:
        award_amount = f"{int(row.get('award_amount_yen') or 0):,}"
        item_no = str(row.get("record_id") or "").strip()
        body.append(
            "<tr>"
            f"{external_links_cell(row)}"
            f"{item_no_cell(item_no)}"
            f"<td>{escape(str(row.get('fiscal_year') or ''))}</td>"
            f"<td>{escape(str(row.get('contract_date') or ''))}</td>"
            f"<td>{escape(str(row.get('procurement_title') or ''))}</td>"
            f"<td>{escape(str(row.get('ordering_body_name') or ''))}</td>"
            f"<td>{escape(str(row.get('vendor_name_canonical') or ''))}</td>"
            f"<td>{escape(award_amount)}</td>"
            f"<td>{escape(str(row.get('bidding_method_name') or ''))}</td>"
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table><thead><tr>'
        "<th>外部</th><th>調達案件番号</th><th>年度</th><th>契約日</th><th>案件名</th><th>発注機関</th><th>受注者</th><th>落札額（円）</th><th>契約方式・落札方式</th>"
        "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def form_html(options: SearchOptions, params: dict[str, str]) -> str:
    year_from = params.get("year_from") or str(options.year_min)
    year_to = params.get("year_to") or str(options.year_max)
    return f"""
    <section class="card">
      <form method="get" action="/">
        <input type="hidden" name="searched" value="1">
        <div class="grid">
          <div><label>年度（開始）</label><input name="year_from" type="number" min="{options.year_min}" max="{options.year_max}" value="{escape(year_from)}"></div>
          <div><label>年度（終了）</label><input name="year_to" type="number" min="{options.year_min}" max="{options.year_max}" value="{escape(year_to)}"></div>
          <div><label>案件名キーワード</label><input name="keyword" value="{escape(params.get('keyword', ''))}"></div>
          <div><label>コンサル認定</label><select name="consulting">{option_tags([CONSULTING_ALL, CONSULTING_BROAD, CONSULTING_STRICT], params.get('consulting', CONSULTING_ALL))}</select></div>
          <div><label>受注者名（候補）</label><select name="vendor_pick">{option_tags(options.vendors, params.get('vendor_pick', NO_SELECTION))}</select></div>
          <div><label>受注者名（自由入力）</label><input name="vendor_text" placeholder="候補にない場合だけ入力" value="{escape(params.get('vendor_text', ''))}"></div>
          <div><label>発注機関名</label><select name="body_pick">{option_tags(options.bodies, params.get('body_pick', NO_SELECTION))}</select></div>
          <div><label>契約方式・落札方式</label><select name="bidding_method">{option_tags(options.bidding_methods, params.get('bidding_method', NO_SELECTION))}</select></div>
        </div>
        <p><button type="submit">この条件で検索</button> <a class="button" style="background:#64748b" href="/">条件をリセット</a></p>
        <p class="muted">入力中はDB検索を実行しません。候補にない受注者名は自由入力で検索してください。</p>
      </form>
    </section>
    """


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    try:
        options = load_options()
    except Exception as exc:
        content = f"""
        <section class="card">
          <h2>調達データを読み取れませんでした</h2>
          <p>データベース接続または初期データ取得でエラーが発生しています。</p>
          <p class="muted">{escape(exc.__class__.__name__)}</p>
        </section>
        """
        return HTMLResponse(layout(content), status_code=503)

    status_code = 200
    params = dict(request.query_params)
    content = form_html(options, params)
    if params.get("searched"):
        try:
            summary, rows = search_results(params)
            query_string = urlencode(params)
            content += f"""
            <section class="card">
              <div class="metrics">
                <div class="metric"><div>検索結果件数</div><div>{int(summary.get('n') or 0):,}件</div></div>
                <div class="metric"><div>落札額合計（検索結果全体）</div><div>{yen_oku(summary.get('amount'))}</div></div>
                <div class="metric"><div>画面表示</div><div>{len(rows):,}件</div></div>
              </div>
              <p class="muted">画面表示は最新{SEARCH_RESULT_LIMIT:,}件までです。</p>
              <p class="notice">{RESULTS_HELP}</p>
              <p><a class="button" href="/download.csv?{escape(query_string)}">表示結果をCSVでダウンロード</a></p>
              {render_table(rows)}
            </section>
            """
        except Exception as exc:
            status_code = 503
            content += f"""
            <section class="card">
              <h2>検索中にエラーが発生しました</h2>
              <p>条件を少し絞るか、時間をおいて再度お試しください。</p>
              <p class="muted">{escape(exc.__class__.__name__)}</p>
            </section>
            """
    else:
        content += '<section class="card"><p>検索条件を設定して「この条件で検索」を押してください。</p></section>'
    return HTMLResponse(layout(content), status_code=status_code)


@app.get("/download.csv")
def download_csv(request: Request) -> StreamingResponse:
    params = dict(request.query_params)
    _, rows = search_results(params)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["record_id", "fiscal_year", "contract_date", "procurement_title", "ordering_body_name", "vendor_name_canonical", "corporation_number", "award_amount_yen", "bidding_method_name", "consulting_categories"])
    for row in rows:
        writer.writerow([
            row.get("record_id"),
            row.get("fiscal_year"),
            row.get("contract_date"),
            row.get("procurement_title"),
            row.get("ordering_body_name"),
            row.get("vendor_name_canonical"),
            normalized_corporation_number(row.get("corporation_number"), row.get("reference_id")),
            row.get("award_amount_yen"),
            row.get("bidding_method_name"),
            row.get("consulting_categories"),
        ])
    data = buffer.getvalue().encode("utf-8-sig")
    return StreamingResponse(
        io.BytesIO(data),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=procurement_search.csv"},
    )

"""官方方案查询接口在接口上的表现（任务 09）：省份下拉只列有可选方案的省、列表按省与关键字筛选、
详情带检查项与未导入清单、方案 id 不存在 404、官方方案库读不出来 503、未登录 401。

三个接口都是纯读：不请求数据库会话（``_no_database`` 一旦被调用就炸），官方方案库换成手拼的小库
（``test_blind_check_official_schemes`` 里的甲、乙两省）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import blind_check_official as route
from backend.api import deps
from backend.services import blind_check_official_schemes as m
from backend.tests import test_blind_check_official_schemes as fx

pytestmark = pytest.mark.unit

PROVINCES_URL = "/api/blind-check/scheme/official/provinces"
LIST_URL = "/api/blind-check/scheme/official"
DETAIL_URL = "/api/blind-check/scheme/official/05-1"


def _no_database():
    """这三个接口不该要数据库会话；真要了就在这里炸出来。"""
    raise AssertionError("the endpoint asked for a database session")
    yield  # noqa: F401 — 让 FastAPI 把它当成带收尾的依赖（与真的 get_db_session 同形）


@pytest.fixture
def api(monkeypatch, tmp_path: Path):
    """挂在 /api 下的官方方案接口；官方方案库是手拼的小库（甲、乙两省，三条可选方案）。"""
    fx.write_library(tmp_path, fx.province_甲(), fx.province_乙())
    library = m.build_library(tmp_path, fx.SCHEMA)
    monkeypatch.setattr(route, "load_library", lambda: library)
    app = FastAPI()
    app.include_router(route.router, prefix="/api")
    app.dependency_overrides[deps.get_db_session] = _no_database
    return app


def client_for(app: FastAPI, *, logged_in: bool = True) -> TestClient:
    app.dependency_overrides.pop(deps.get_current_active_user, None)
    if logged_in:
        app.dependency_overrides[deps.get_current_active_user] = lambda: object()
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def city_api(monkeypatch, tmp_path: Path):
    """官方方案库换成带市县方案的（甲省 + 丙省）：丙省五条方案的 JSON 带 xlsx_row / admin_level / region。"""
    fx.write_library(tmp_path, fx.province_甲(), fx.province_丙())
    library = m.build_library(tmp_path, fx.SCHEMA)
    monkeypatch.setattr(route, "load_library", lambda: library)
    app = FastAPI()
    app.include_router(route.router, prefix="/api")
    app.dependency_overrides[deps.get_db_session] = _no_database
    return app


# ---------------------------------------------------------------------------
# 市县方案：行政层级 / 适用地区 / 单项目公告
# ---------------------------------------------------------------------------


def test_listing_carries_admin_level_region_and_the_project_flag(city_api):
    items = client_for(city_api).get(LIST_URL).json()["items"]

    assert [(item["id"], item["admin_level"], item["region"], item["is_city"], item["is_project"]) for item in items] == [
        ("05-1", "", "", False, False),
        *[("07-1", "市级", "丙省某市", True, False), ("07-2", "区县级", "丙省某市某区", True, False),
          ("07-3", "项目层面", "丙省某市", True, True), ("07-4", "省级", "", False, False),
          ("07-5", "区县级", "丙省某市某县", True, False)],
    ]
    # 来源类别都是「省级专门文件」：市县与否靠行政层级，不靠来源类别
    assert {item["source_kind"] for item in items[1:]} == {"省级专门文件"}


def test_detail_carries_admin_level_region_and_the_project_flag(city_api):
    client = client_for(city_api)
    project = client.get("/api/blind-check/scheme/official/07-3").json()
    assert (project["admin_level"], project["region"], project["is_project"], project["is_city"]) == ("项目层面", "丙省某市", True, True)
    assert project["items"] and project["id"] == "07-3"
    # 首轮写法的省级方案：两个字段是空串、不标单项目
    provincial = client.get(DETAIL_URL).json()
    assert (provincial["admin_level"], provincial["region"], provincial["is_project"], provincial["is_city"]) == ("", "", False, False)


def test_listing_filters_by_keyword_over_the_region(city_api):
    client = client_for(city_api)

    def ids(**params) -> list[str]:
        response = client.get(LIST_URL, params=params)
        assert response.status_code == 200
        return [item["id"] for item in response.json()["items"]]

    assert ids(keyword="某区") == ["07-2"]  # 地区只在适用地区里出现
    assert ids(keyword="丙省某市") == ["07-1", "07-2", "07-3", "07-5"]
    assert ids(province="丙", keyword="某区") == ["07-2"] and ids(province="甲", keyword="某区") == []
    assert ids(keyword="不存在的地区") == []


# ---------------------------------------------------------------------------
# 省份下拉
# ---------------------------------------------------------------------------


def test_provinces_only_list_provinces_with_a_selectable_scheme(api):
    response = client_for(api).get(PROVINCES_URL)

    assert response.status_code == 200
    assert response.json() == {
        "provinces": [
            {"province": "甲", "seq": 5, "scheme_count": 1, "status": "已提取", "import_count": 8},
            {"province": "乙", "seq": 6, "scheme_count": 2, "status": "已提取", "import_count": 4},
        ]
    }


def test_provinces_is_a_route_of_its_own_not_a_scheme_id(api):
    """/provinces 声明在 /{scheme_id} 之前，不会被当成方案 id 去 404。"""
    client = client_for(api)
    assert client.get(PROVINCES_URL).status_code == 200
    assert client.get("/api/blind-check/scheme/official/provinces/").status_code in (200, 307)


# ---------------------------------------------------------------------------
# 列表：按省筛选 + 关键字；带可导入数与未导入数
# ---------------------------------------------------------------------------


def test_listing_without_filters_returns_every_selectable_scheme_with_counts(api):
    response = client_for(api).get(LIST_URL)

    assert response.status_code == 200
    body = response.json()
    assert (body["total"], body["province"], body["keyword"]) == (3, None, None)
    assert [item["id"] for item in body["items"]] == ["05-1", "06-1", "06-2"]
    first, _, last = body["items"]
    assert (first["province"], first["title"], first["name"], first["doc_no"], first["issuer"]) == (
        "甲", "甲省 关于05-1的通知", "甲省 关于05-1的通知", "甲建〔2026〕1号", "甲省住房和城乡建设厅",
    )
    assert (first["item_count"], first["skipped_count"], first["row_count"]) == (8, 9, 17)
    # 官方方案的检查项不分等级：没有「按目录默认等级计的条数」这种字段了
    assert first["needs_review_count"] == 1 and "default_level_count" not in first
    assert (first["effective_on"], first["scope"], first["draft"], first["status"]) == ("2026-02-01", "甲省房屋建筑和市政工程施工招标", False, "已提取")
    # 征求意见稿 / 地市文件 / OCR 来源：列表里就带着标注要用的三个标记
    assert (last["draft"], last["is_city"], last["ocr_sourced"], last["source_kind"]) == (True, True, True, "市级文件（试点）")
    # 列表不带检查项：检查项在详情里
    assert "items" not in first and "skipped" not in first


def test_listing_filters_by_province(api):
    client = client_for(api)

    only_yi = client.get(LIST_URL, params={"province": "乙"}).json()
    assert [item["id"] for item in only_yi["items"]] == ["06-1", "06-2"] and only_yi["province"] == "乙"
    assert client.get(LIST_URL, params={"province": " 乙 "}).json()["province"] == "乙"  # 不计首尾空白
    # 没有可选方案的省：空列表，不报错
    assert client.get(LIST_URL, params={"province": "丙"}).json() == {"items": [], "total": 0, "province": "丙", "keyword": None, "match_mode": "exact"}
    # 空筛选 = 不筛
    everything = client.get(LIST_URL, params={"province": " ", "keyword": ""}).json()
    assert everything["total"] == 3 and (everything["province"], everything["keyword"]) == (None, None)


def test_listing_filters_by_keyword_over_title_doc_no_issuer_and_scope(api):
    client = client_for(api)

    def ids(**params) -> list[str]:
        response = client.get(LIST_URL, params=params)
        assert response.status_code == 200
        return [item["id"] for item in response.json()["items"]]

    assert ids(keyword="乙建〔2026〕2号") == ["06-1"] and ids(keyword="乙建[2026]2号") == ["06-1"]
    assert ids(keyword="征求意见稿") == ["06-2"]
    assert ids(keyword="乙市房屋建筑") == ["06-2"]
    # 06-1 的发布机关「乙省住房和城乡建设厅」差两个字：近似命中，排在完全一致的后面
    assert ids(keyword="乙市住房和城乡建设局") == ["06-2", "06-1"]
    assert ids(keyword="不存在的关键字") == []  # 关键字无结果：空列表
    assert ids(province="乙", keyword="征求意见稿") == ["06-2"] and ids(province="甲", keyword="征求意见稿") == []
    echoed = client.get(LIST_URL, params={"keyword": " 征求意见稿 "}).json()
    assert echoed["keyword"] == "征求意见稿"


def test_listing_reports_how_each_scheme_matched_and_what_to_highlight(api):
    client = client_for(api)
    # 多个词用空格分开，顺序随意；每个方案带各字段里命中的区间（原文下标，止点不含）
    body = client.get(LIST_URL, params={"keyword": "乙建 2号"}).json()
    assert (body["match_mode"], [item["id"] for item in body["items"]]) == ("exact", ["06-1"])
    assert body["items"][0]["highlights"] == {"doc_no": [[0, 2], [8, 10]]}  # 「乙建」「2号」两段
    # 近似命中：同音错字
    typo = client.get(LIST_URL, params={"keyword": "乙省暗标评审办发"}).json()
    assert (typo["match_mode"], [item["id"] for item in typo["items"]]) == ("fuzzy", ["06-1", "06-2"])
    assert typo["items"][0]["highlights"]["title"] == [[0, 9]]
    # 多个词可以各在不同字段里对上；只对上其中一部分的词是部分命中
    both = client.get(LIST_URL, params={"keyword": "乙市 暗标评审"}).json()
    assert (both["match_mode"], [item["id"] for item in both["items"]]) == ("exact", ["06-2"])
    partial = client.get(LIST_URL, params={"keyword": "乙市 水利"}).json()
    assert (partial["match_mode"], [item["id"] for item in partial["items"]]) == ("partial", ["06-2"])
    assert partial["items"][0]["highlights"]["issuer"] == [[0, 2]]
    # 对不上任何方案：空列表，命中方式回到 exact；没有关键字时每条的 highlights 是空的
    nothing = client.get(LIST_URL, params={"keyword": "潮州"}).json()
    assert (nothing["match_mode"], nothing["total"]) == ("exact", 0)
    assert all(item["highlights"] == {} for item in client.get(LIST_URL).json()["items"])


def test_listing_rejects_over_long_filters(api):
    client = client_for(api)
    assert client.get(LIST_URL, params={"province": "省" * 41}).status_code == 422
    assert client.get(LIST_URL, params={"keyword": "字" * 101}).status_code == 422


# ---------------------------------------------------------------------------
# 详情
# ---------------------------------------------------------------------------


def test_detail_carries_metadata_items_and_the_skipped_list_with_reasons(api):
    response = client_for(api).get(DETAIL_URL)

    assert response.status_code == 200
    body = response.json()
    assert (body["id"], body["province"], body["item_count"], body["skipped_count"], body["row_count"]) == ("05-1", "甲", 8, 9, 17)
    assert body["entry_note"] == "示例方案的录入说明。" and body["notes"] == "网页文字层，无 OCR。"
    assert body["source_url"] == "https://example.gov.cn/05-1" and body["collected_at"] == "2026-12-17"
    assert body["reason_labels"][m.CONFLICT] == m.REASON_LABELS[m.CONFLICT]

    # 检查项：完整形态（与发起接口规范化出来的同一套字段），带出处；不分等级——一律废标项，没有等级来源的核对标记
    by_row = {item["row"]: item for item in body["items"]}
    assert sorted(by_row) == list(fx.IMPORTED_ROWS)
    paper = by_row[1]
    assert (paper["support_mode"], paper["quote_match"]) == ("deterministic", "line")
    assert "level_confirmed" not in paper and "level_basis_where" not in paper
    check = paper["check"]
    assert (check["group_key"], check["item_key"], check["raw"], check["value"], check["display"]) == (
        "pagesetup", "paper", "A4（21×29.7cm）", "A4", "A4（21×29.7cm）",
    )
    assert (check["level"], check["level_source"], check["note"], check["enabled"]) == ("fatal", "scheme", None, True)
    assert check["source"] == {
        "kind": "official", "scheme_id": "05-1", "quote": fx.QUOTES_05_1[0][1], "where": "第一章 投标人须知 3.7.3",
    }
    assert "level_basis" not in check["source"]
    # 目录默认等级是一般项的检测项也按废标项计，不带备注
    margin = by_row[2]["check"]
    assert (margin["level"], margin["level_source"], margin["note"]) == ("fatal", "scheme", None)
    assert {(item["check"]["level"], item["check"]["level_source"]) for item in body["items"]} == {("fatal", "scheme")}

    # 未导入清单：每一行带原因、原因的中文名与说明
    skipped = {row["row"]: row for row in body["skipped"]}
    assert {row: skipped[row]["reason"] for row in skipped} == fx.REASON_BY_ROW
    assert all(skipped[row]["reason_label"] == m.REASON_LABELS[skipped[row]["reason"]] for row in skipped)
    conflict = skipped[12]
    assert (conflict["group"], conflict["label"], conflict["value"], conflict["level"]) == ("目录", "附表/附图标题对齐方式（同正文）", "居中", "")
    assert "与第 11 行" in conflict["detail"]
    assert skipped[10]["reason_label"] == "取值无法规范化" and "无法识别的字号" in skipped[10]["detail"]


def test_detail_carries_level_basis_review_notes_quotes_and_missing_files(api):
    body = client_for(api).get(DETAIL_URL).json()
    # 原文里写明后果的句子原样给界面（含原文规定的「一般项」）；检查项的等级不从它来
    assert [(basis["level"], basis["where"]) for basis in body["level_basis"]] == [
        ("废标项", "第三章 评标办法 2.1"), ("废标项", "第三章 评标办法 2.1"), ("一般项", "第三章 评标办法 2.2"),
    ]
    assert all("level_basis" not in item["check"]["source"] for item in body["items"])
    assert body["needs_review"] == [{"what": "等级口径", "detail": "示例：需人工确认"}]
    assert [(line["where"], line["text"]) for line in body["quotes"]] == list(fx.QUOTES_05_1)
    assert body["missing_files"] == [{"what": "示范文本附件", "problem": "HTTP 403"}]
    assert body["needs_review_count"] == 1


def test_unknown_scheme_id_is_404_with_a_readable_message(api):
    response = client_for(api).get("/api/blind-check/scheme/official/99-9")

    assert response.status_code == 404
    assert response.json() == {"detail": "官方方案不存在，请重新选择"}


# ---------------------------------------------------------------------------
# 登录与官方方案库读不出来
# ---------------------------------------------------------------------------


def test_unauthenticated_requests_are_refused(api):
    client = client_for(api, logged_in=False)
    assert client.get(PROVINCES_URL).status_code == 401
    assert client.get(LIST_URL).status_code == 401
    assert client.get(DETAIL_URL).status_code == 401


def test_an_unreadable_library_is_a_readable_503_on_every_endpoint(api, monkeypatch):
    def broken():
        raise m.OfficialSchemeLibraryError("官方方案库目录不存在：D:\\ nowhere\\rules_md")

    monkeypatch.setattr(route, "load_library", broken)
    client = client_for(api)
    for response in (client.get(PROVINCES_URL), client.get(LIST_URL), client.get(DETAIL_URL)):
        assert response.status_code == 503
        assert response.json() == {"detail": "官方方案库暂时不可用，请稍后重试"}


def test_an_unexpected_error_while_loading_is_still_a_503_not_a_500(api, monkeypatch):
    def exploding():
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(route, "load_library", exploding)
    assert client_for(api).get(DETAIL_URL).status_code == 503


def test_the_three_routes_are_registered_on_the_application():
    """应用本身（backend.main 的 app）上这三个接口都能访问，且 /provinces 没有被 /{scheme_id} 抢走（读真实官方方案库）。"""
    from backend.config import get_settings
    from backend.main import app as application

    if not (m.LIBRARY_DIR / "rules_md").is_dir():
        pytest.skip("本机没有官方方案库目录")
    prefix = get_settings().api_prefix + "/blind-check/scheme/official"
    application.dependency_overrides[deps.get_current_active_user] = lambda: object()
    application.dependency_overrides[deps.get_db_session] = _no_database
    try:
        client = TestClient(application, raise_server_exceptions=False)
        provinces = client.get(f"{prefix}/provinces")
        listing = client.get(prefix, params={"province": "甘肃"})
        detail = client.get(f"{prefix}/03-1")
        missing = client.get(f"{prefix}/99-9")
    finally:
        application.dependency_overrides.pop(deps.get_current_active_user, None)
        application.dependency_overrides.pop(deps.get_db_session, None)

    # 2026-12-23 重做后的库：15 省 24 条方案，甘肃 5 条（03-1～03-5）
    assert provinces.status_code == 200 and "甘肃" in {entry["province"] for entry in provinces.json()["provinces"]}
    assert listing.status_code == 200 and (listing.json()["total"], listing.json()["province"]) == (5, "甘肃")
    assert detail.status_code == 200 and detail.json()["id"] == "03-1" and detail.json()["items"]
    assert missing.status_code == 404

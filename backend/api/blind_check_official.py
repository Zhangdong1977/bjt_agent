"""官方方案（按省选择，市县方案在所属省的下面）的查询接口（任务 09，doc/workspace/49-blind-check-web-scheme.md §二 决定 7）。

- ``GET /blind-check/scheme/official/provinces``：省份下拉——只列有可选方案的省（省名、方案数、整体采集状态）。
- ``GET /blind-check/scheme/official?province=&keyword=``：方案列表，按省筛选（省名完全一致）+ 关键字模糊检索
  （多词是与的关系、容忍错字与跳过的字、按相关性排序；口径见 ``services/blind_check_scheme_search``）；
  每条带可导入数、未导入数、关键字命中的高亮区间，以及市县方案才有的行政层级 / 适用地区（省级方案是空串）、
  单项目公告的标记；响应里的 ``match_mode`` 说明是完全一致、近似命中还是只对上了一部分词。
- ``GET /blind-check/scheme/official/{scheme_id}``：方案详情——元数据 + 检查项（``CheckItem``，不分等级、一律废标项）+ 未导入清单
  （带原因）+ 原文里写明后果的句子 + 待复核事项 + 原文引文。

三个接口都是纯读：数据由 ``services/blind_check_official_schemes.load_library`` 运行时读官方方案库文件得到
（按目录修改时间缓存），不碰数据库、不调模型。官方方案不等于某个项目的要求——不少官方文件把具体格式
委托给招标文件，页面上仍以项目招标文件为准（前端提示）。

官方方案库读不出来（目录缺失、JSON 写坏、方案 id 重复……）是部署问题：给一句可读的 503，不报 500；
修好文件后下一次请求就恢复（失败不缓存）。登录校验沿用 ``CurrentUser``。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Query, status

from backend.api.deps import CurrentUser
from backend.schemas.blind_check_official import (
    OfficialItem,
    OfficialSchemeDetail,
    OfficialSchemeListItem,
    OfficialSchemeListResponse,
    OfficialSchemeSummary,
    OfficialProvincesResponse,
    OfficialSkippedRow,
)
from backend.services.blind_check_official_schemes import (
    REASON_LABELS,
    OfficialScheme,
    OfficialSchemeLibrary,
    OfficialSchemeLibraryError,
    load_library,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/blind-check/scheme/official", tags=["Blind Check Official Scheme"])

# 筛选参数的长度上限：省名很短，关键字是给人在下拉框里敲几个字的
_PROVINCE_MAX_LENGTH = 40
_KEYWORD_MAX_LENGTH = 100


def _library() -> OfficialSchemeLibrary:
    """官方方案库；读不出来时给可读的 503（库文件缺失或写坏属于部署问题，不让它变成 500）。"""
    try:
        return load_library()
    except OfficialSchemeLibraryError as exc:
        logger.error("[blind-check-official] 官方方案库装载失败：%s", exc)
    except Exception:  # noqa: BLE001 — 库读不了时三个接口都不可用
        logger.exception("[blind-check-official] 官方方案库装载失败（未预期的错误）")
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="官方方案库暂时不可用，请稍后重试")


def _summary(scheme: OfficialScheme) -> OfficialSchemeSummary:
    return OfficialSchemeSummary(
        id=scheme.id,
        province=scheme.province,
        seq=scheme.seq,
        title=scheme.title,
        name=scheme.name,
        doc_no=scheme.doc_no,
        issuer=scheme.issuer,
        published_on=scheme.published_on,
        effective_on=scheme.effective_on,
        valid_until=scheme.valid_until,
        scope=scheme.scope,
        draft=scheme.draft,
        status=scheme.status,
        source_kind=scheme.source_kind,
        is_city=scheme.is_city,
        admin_level=scheme.admin_level,
        region=scheme.region,
        is_project=scheme.is_project,
        text_kind=scheme.text_kind,
        ocr_sourced=scheme.ocr_sourced,
        source_url=scheme.source_url,
        collected_at=scheme.collected_at,
        item_count=scheme.import_count,
        skipped_count=scheme.skipped_count,
        row_count=scheme.row_count,
        needs_review_count=scheme.needs_review_count,
    )


def _detail(scheme: OfficialScheme) -> OfficialSchemeDetail:
    return OfficialSchemeDetail(
        **_summary(scheme).model_dump(),
        entry_note=scheme.entry_note,
        notes=scheme.notes,
        items=[
            OfficialItem(
                row=item.row,
                check=item.check,
                support_mode=item.support_mode,  # type: ignore[arg-type]
                quote_match=item.quote_match,
            )
            for item in scheme.items
        ],
        skipped=[
            OfficialSkippedRow(
                row=row.row, group=row.group, label=row.label, value=row.value, level=row.level,
                reason=row.reason, reason_label=REASON_LABELS.get(row.reason, row.reason), detail=row.detail,
            )
            for row in scheme.skipped
        ],
        level_basis=[{"level": basis.level, "quote": basis.quote, "where": basis.where} for basis in scheme.level_basis],
        needs_review=[{"what": note.what, "detail": note.detail} for note in scheme.needs_review],
        quotes=[{"where": line.where, "text": line.text} for line in scheme.quotes],
        missing_files=[{"what": missing.what, "problem": missing.problem} for missing in scheme.missing_files],
        reason_labels=dict(REASON_LABELS),
    )


# /provinces 要排在 /{scheme_id} 前面：否则会被当成一个方案 id
@router.get("/provinces", response_model=OfficialProvincesResponse)
async def list_official_provinces(current_user: CurrentUser) -> OfficialProvincesResponse:
    """省份下拉：只列有可选方案的省（没有可选方案的省不出现）。"""
    library = _library()
    return OfficialProvincesResponse(
        provinces=[
            {
                "province": entry.province, "seq": entry.seq, "scheme_count": entry.scheme_count,
                "status": entry.status, "import_count": entry.import_count,
            }
            for entry in library.provinces
        ]
    )


@router.get("", response_model=OfficialSchemeListResponse)
def list_official_schemes(
    current_user: CurrentUser,
    province: str | None = Query(default=None, max_length=_PROVINCE_MAX_LENGTH, description="省名，完全一致；不传 = 全部"),
    keyword: str | None = Query(default=None, max_length=_KEYWORD_MAX_LENGTH, description="关键字：按空白与标点分成多个词，模糊匹配标题 / 文号 / 发布机关 / 适用范围 / 适用地区 / 省份"),
) -> OfficialSchemeListResponse:
    """官方方案列表：按省筛选 + 关键字模糊检索，按相关性从高到低；每条带可导入数、未导入数与命中高亮区间。

    检索是纯计算（最坏一两百毫秒的动态规划），所以这个函数不是 ``async``：FastAPI 会把它放进线程池，不占事件循环。
    传了没有可选方案的省名、或关键字对不上任何方案，返回空列表（``total`` 为 0），不报错。
    """
    library = _library()
    wanted_province = (province or "").strip() or None
    wanted_keyword = (keyword or "").strip() or None
    found = library.search(province=wanted_province, keyword=wanted_keyword)
    return OfficialSchemeListResponse(
        items=[
            OfficialSchemeListItem(**_summary(scheme).model_dump(), highlights=found.highlights.get(scheme.id, {}))
            for scheme in found.schemes
        ],
        total=len(found.schemes),
        province=wanted_province,
        keyword=wanted_keyword,
        match_mode=found.mode,  # type: ignore[arg-type]
    )


@router.get("/{scheme_id}", response_model=OfficialSchemeDetail)
async def get_official_scheme(scheme_id: str, current_user: CurrentUser) -> OfficialSchemeDetail:
    """一条官方方案的详情：元数据 + 检查项（不分等级、一律废标项）+ 未导入清单（带原因）+ 原文里写明后果的句子 + 待复核事项。

    错误码：404 方案 id 不存在（或该方案没有可选的检查项）；503 官方方案库读不出来。
    """
    library = _library()
    scheme = library.get(scheme_id)
    if scheme is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="官方方案不存在，请重新选择")
    return _detail(scheme)

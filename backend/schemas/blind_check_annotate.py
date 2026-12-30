"""批注文档接口的响应模型（任务 20，doc/workspace/49 §4.4）。

``POST /api/blind-check/tasks/{id}/annotated-document`` 生成（或取已有的）批注文档，返回这份元数据连同**锚点表**
（哪条问题标在文档的什么位置、预览书签叫什么）；下载走同一路径的 ``GET``。前端的对应类型在
``frontend/src/api/blindCheckAnnotate.ts``，两处要一起改。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

#: 锚点种类：违规文字 / 整段（段落格式）/ 所在节第 1 段（页面设置）/ 页眉 / 页脚 / 第 1 段（文档属性）
AnchorKind = Literal["text", "paragraph", "section", "header", "footer", "document"]


class AnnotationSpan(BaseModel):
    """一个被标住的区间：预览书签名（文档里 ``_bc12a`` 在区间起点前、``_bc12b`` 在终点后）。"""

    start: str
    end: str
    # 这段区间圈住的文字（去掉记号字符，最多 120 字；零长度标记为空）——插件在 Word 里按它找位置
    text: str = ""


class AnnotationAnchor(BaseModel):
    """一处问题的锚点。"""

    violation_id: str
    kind: AnchorKind
    # main / header-1 / footer-2 / document …
    story: str
    # 正文段序号（正文里的记录才有；插件按它跳转）
    paragraph_index: int | None = None
    # 挂在哪一段正文上（问题树按它排序；节首 / 页眉页脚 / 文档级也有）
    anchor_paragraph: int | None = None
    section_index: int | None = None
    # 是否精确锚到违规文字（False = 按整段 / 整块标）
    precise: bool
    # 这条问题在 docx 里加了几条批注（0 = 因上限没加；预览书签照常有）
    comments: int
    # 被标住的区间，按文档顺序；零长度的（空段落、节首标记）start 与 end 相邻
    spans: list[AnnotationSpan]


class AnnotatedDocumentResponse(BaseModel):
    """批注文档（原 docx 的副本）的元数据 + 锚点表。"""

    task_id: str
    # 下载时的文件名「<原名>.暗标检查批注.docx」
    file_name: str
    size_bytes: int
    # docx 里的批注总数（每个问题逐处一条；同一处有几个区间就是几条）
    comment_count: int
    # 定位到文档位置的问题数（锚点条数）、其中加了批注的、没能定位的
    located_count: int
    annotated_count: int
    unlocated_count: int
    # 因上限没加批注的问题数（预览书签还在）
    skipped_by_limit: int = Field(default=0)
    # True = 文件是之前生成好的，这次没有重新生成
    cached: bool
    # 任务表里记的生成时间（UTC）
    generated_at: datetime | None = None
    # 这次调用生成的才有；拿已有文件时为 None
    generation_ms: int | None = None
    # 锚点表：每处能定位的问题一条
    anchors: list[AnnotationAnchor] = Field(default_factory=list)


__all__ = ["AnnotationAnchor", "AnnotatedDocumentResponse", "AnnotationSpan", "AnchorKind"]

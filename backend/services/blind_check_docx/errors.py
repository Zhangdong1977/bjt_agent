"""docx 文档模型的异常类型。

只导出一个异常：``DocxLoadError``。加载入口（loader.load_docx）遇到打不开、不是 OOXML、
缺主文档部件、XML 损坏等情况时统一抛它，调用方只需要接住这一种异常就能给出可读提示；
未知或暂不支持的构造不会抛异常，而是写进 ``DocxDocument.warnings``。
"""

from __future__ import annotations


class DocxLoadError(Exception):
    """docx 读不成文档模型。

    ``message`` 是给用户看的中文说明（已包含原因与建议）；``path`` 是出错的文件路径，
    ``part`` 是出错的包内部件名（不是部件级错误时为 None）。
    """

    def __init__(self, message: str, *, path: str | None = None, part: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.path = path
        self.part = part


__all__ = ["DocxLoadError"]

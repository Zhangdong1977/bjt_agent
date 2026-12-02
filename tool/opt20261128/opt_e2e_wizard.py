"""33 号 1.3 预发布验证：标书生成素材索引截断可见（生产向导 08ebf7ed 的三份素材）。

  1. 建向导 -> 上传招标文件 -> 解读（5.1 解读步骤可走通）
  2. 上传三份素材（其中 803 页 14.6 万字的概算书是生产上被静默截断的那份）
  3. 断言：概算书 index_error 以「已索引前」开头且写明覆盖率；index.md 头部有覆盖率行；
           chunk_count 在上限内；短素材不截断（index_error 为空）
  4. /access 与 /estimate 可读

真实 LLM + 真实计费（解析不计费；索引与解读各计一次）。
"""
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt_e2e_common as c  # noqa: E402

# 同一账号同时只有一个活跃向导，重跑请换账号：OPT_WIZARD_USER=test_opt_wizard_2
USERNAME = os.environ.get("OPT_WIZARD_USER", "test_opt_wizard")
M = c.MATERIAL / "wizard"
PARSE_TIMEOUT = 2400
INDEX_TIMEOUT = 3600
TENDER_CANDIDATES = [c.MATERIAL / "review" / "3cb41f69_tender.docx", c.MATERIAL / "review" / "98f7cfff_tender.pdf"]


def wait_material(s, wid: str, mid: str, timeout: int):
    """等一个素材索引到终态。

    2026-11-29 首跑教训：招标文件上传接口返回的 id 形如 ``tender:<document_id>``，而素材列表里的 id
    不带前缀——按整串相等永远匹配不上，脚本会一直等到超时。招标文件的解析改走项目文档接口
    （与付费墙脚本一致）；这里的匹配同时接受整串、去掉前缀后的 id、以及 document_id。
    """
    deadline = time.time() + timeout
    last = None
    item = {}
    bare = mid.split(":")[-1]
    while time.time() < deadline:
        r = s.get(f"{c.BASE}/bid-wizard/wizards/{wid}/materials", timeout=60)
        if r.status_code == 200:
            for x in r.json():
                if x.get("id") in (mid, bare) or x.get("document_id") in (mid, bare):
                    item = x
                    snap = (x.get("index_status"), x.get("chunk_count"), (x.get("index_error") or "")[:80])
                    if snap != last:
                        c.log(f"material {x.get('original_filename')}: {snap}")
                        last = snap
                    if x.get("index_status") in ("indexed", "failed"):
                        return x
        else:
            c.log(f"materials endpoint status={r.status_code}")
        time.sleep(10)
    return item


def make_huge_pdf(dst: Path, repeat: int = 16) -> int:
    """现场构造一份超出字数预算的素材：把 39 页招标文件 PDF（解析后约 2.5 万字）重复拼接 repeat 遍。

    2026-11-29 更正：实现把块数上限从 200 提到 3000、并给出 30 万字的字数预算（MATERIAL_MAX_CHARS），
    生产上那份 14.6 万字的概算书在新代码下应**全量索引、不再截断**——脚本原按 33 号原文断言它
    「被截断且截断可见」会误报。「真截断时可见」这条正向路径由本函数构造的样本验证：
    16 × 2.5 万 ≈ 40 万字 > 30 万字预算。返回拼接后的页数。
    """
    import fitz

    src = fitz.open(str(c.MATERIAL / "review" / "98f7cfff_tender.pdf"))
    out = fitz.open()
    try:
        for _ in range(repeat):
            out.insert_pdf(src)
        out.save(str(dst))
        return len(out)
    finally:
        out.close()
        src.close()


def index_header(wid: str, document_id: str) -> str:
    """素材 index.md 头部的「索引范围」行（33 号 §1.3 第 3 条：让子代理与用户都知道边界）。"""
    from backend.agent.bid_wizard_agent import material_dir
    from backend.config import get_settings

    p = material_dir(get_settings().workspace_path, wid, document_id) / "index.md"
    if not p.exists():
        return ""
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()[:50]:
        if "索引范围" in ln:
            return ln.strip()
    return ""


LONG_MATERIALS = {"08ebf7ed_mat02_gaisuan.pdf"}       # 生产上被静默截断的那份（解析后 758,875 字符）


def check_material(ck: c.Checks, wid: str, fname: str, item: dict):
    """一个已索引素材的判据。长文档（生产概算书、现场构造的超预算样本）与短文档预期不同。"""
    err = item.get("index_error") or ""
    chunks = item.get("chunk_count") or 0
    long_doc = fname in LONG_MATERIALS or fname.startswith("_huge")
    ck.note(f"mat.{fname}", {k: item.get(k) for k in ("id", "document_id", "index_status", "chunk_count", "page_count")} | {"index_error": err})
    ck.add(f"[1.3] {fname} 索引状态 indexed", item.get("index_status") == "indexed", item.get("index_status"))
    hdr = index_header(wid, str(item.get("document_id") or ""))
    m = re.search(r"本文档共 (\d+) 字，已(全部索引|索引前 (\d+)%)", hdr)
    truncated = err.startswith("已索引前")
    if long_doc:
        # 33 号 §1.3 的验收口径是「长表格文档截断且 truncated=true、覆盖率数值正确」——截断本身在预期之内，
        # 要的是不再静默。实测（2026-11-29）：生产那份概算书解析后 758,875 字符，30 万字符预算下索引 201 块、
        # 覆盖 36%（实现注释里「生产素材最长约 14.6 万字、留 2 倍余量」的口径是 word_count，不是字符数——
        # 这个预算并不足以让它全量；是否调高预算是另一个成本决策）。
        ck.add(f"[1.3] {fname} 截断不再静默：要么全量（index_error 为空），要么以「已索引前」写明覆盖率与上限原因",
               err == "" or (truncated and "%" in err and ("字数上限" in err or "块数上限" in err)), err)
        ck.add(f"[1.3] {fname} index.md 头部有「索引范围」行，百分比与 index_error 一致",
               bool(m) and ((m.group(2) == "全部索引") if not truncated else (m.group(3) is not None and err.startswith(f"已索引前 {m.group(3)}%"))),
               hdr or "(no header)")
        if truncated and m:
            total, pct = int(m.group(1)), int(m.group(3))
            ck.note(f"coverage.{fname}", {"total_chars": total, "covered_pct": pct, "chunks": chunks,
                                          "approx_covered_chars": round(total * pct / 100)})
        ck.add(f"[1.3] {fname} 块数超过旧上限 200（旧代码在 200 块处静默截断）", chunks > 200, chunks)
    else:
        ck.add(f"[1.3] {fname} 短素材不截断：index_error 为空，头部写「已全部索引」",
               err == "" and bool(m) and m.group(2) == "全部索引", {"index_error": err, "header": hdr})
    ck.add(f"[1.3] {fname} 块数不超过上限 3000 且大于 0", 0 < chunks <= 3000, chunks)
    rows = c.db_rows("SELECT index_error, chunk_count FROM bid_wizard_materials WHERE id = $1", (item.get("id"),))
    ck.note(f"db.{fname}", rows)


def main() -> int:
    """子命令：无参数 / all = 全流程；inspect <wizard_id> = 只核对一个已索引向导的素材（不上传、不索引）。"""
    argv = sys.argv[1:]
    mode = argv[0] if argv else "all"
    ck = c.Checks("wizard" if mode == "all" else f"wizard_{mode}")
    uid, token = c.ensure_user_and_token(USERNAME)
    s = c.session_with_token(token)
    try:
        if mode == "inspect":
            wid = argv[1]
            items = s.get(f"{c.BASE}/bid-wizard/wizards/{wid}/materials", timeout=60)
            ck.add("materials 接口 200", items.status_code == 200, items.text[:200])
            for x in items.json() if items.status_code == 200 else []:
                check_material(ck, wid, x.get("original_filename") or "?", x)
            return ck.finish()

        acc = s.get(f"{c.BASE}/bid-wizard/access", timeout=30)
        ck.add("[gen] /bid-wizard/access 200 且 enabled", acc.status_code == 200 and acc.json().get("enabled") is True, acc.text[:200])
        wiz = s.post(f"{c.BASE}/bid-wizard/wizards", json={}, timeout=30)
        ck.add("[gen] 建向导 201", wiz.status_code == 201, wiz.text[:240])
        if wiz.status_code != 201:
            return ck.finish()
        wid = wiz.json()["id"]
        pid = wiz.json().get("project_id")
        ck.note("wizard_id", wid)
        tender = next((p for p in TENDER_CANDIDATES if p.exists()), None)
        with open(tender, "rb") as fh:
            up = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/tender", files={"file": (tender.name, fh)}, timeout=1800)
        ck.add("[gen] 上传招标文件 201", up.status_code == 201, up.text[:200])
        # 招标文件是项目文档：解析状态走项目文档接口等 parsed（与付费墙脚本一致）；
        # 素材列表接口里的 id 不带 "tender:" 前缀，不能拿上传响应的 id 去等（2026-11-29 首跑即卡在这里）
        docs = c.wait_documents(s, pid, PARSE_TIMEOUT)
        tender_doc = next((x for x in docs if x.get("id") == up.json().get("document_id")), None)
        ck.add("[gen] 招标文件解析完成", bool(tender_doc) and tender_doc.get("status") == "parsed",
               {k: (tender_doc or {}).get(k) for k in ("doc_type", "status", "word_count")})
        an = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/analysis", timeout=1200)
        ck.add("[gen] 解读招标文件 200", an.status_code == 200, an.text[:200])
        if an.status_code == 200:
            ck.note("analysis_keys", sorted((an.json().get("analysis") or {}).keys())[:20])

        # 长文档的预期见 check_material：生产概算书在 30 万字符预算下仍会截断（但可见）；
        # 「真截断时可见」另由现场构造的超预算样本验证（16 × 2.5 万 ≈ 40 万字 > 30 万字预算）。
        c.REPORTS.mkdir(parents=True, exist_ok=True)
        huge = c.REPORTS / "_huge_16x_tender.pdf"
        ck.note("huge_sample_pages", make_huge_pdf(huge, 16))
        materials = [
            ("08ebf7ed_mat01.pdf", M / "08ebf7ed_mat01.pdf"),
            ("08ebf7ed_mat02_gaisuan.pdf", M / "08ebf7ed_mat02_gaisuan.pdf"),
            ("08ebf7ed_mat03.docx", M / "08ebf7ed_mat03.docx"),
            ("_huge_16x_tender.pdf", huge),
        ]
        for fname, path in materials:
            t_up = time.time()
            with open(path, "rb") as fh:
                up = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/materials",
                            params={"category": "opt-20261128"}, files={"file": (fname, fh)}, timeout=1800)
            ck.add(f"[1.3] 上传素材 {fname} 201", up.status_code == 201, f"{up.status_code} {up.text[:200]} in {time.time() - t_up:.1f}s")
            if up.status_code != 201:
                continue
            t0 = time.time()
            item = wait_material(s, wid, up.json()["id"], INDEX_TIMEOUT)
            ck.note(f"index_seconds.{fname}", int(time.time() - t0))
            check_material(ck, wid, fname, item)
        est = s.get(f"{c.BASE}/bid-wizard/estimate", params={"bytes_size": (M / "08ebf7ed_mat02_gaisuan.pdf").stat().st_size}, timeout=60)
        ck.add("[gen] /bid-wizard/estimate 200（上传前预估）", est.status_code == 200, est.text[:300])
        return ck.finish()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck.add("未捕获异常", False, repr(exc))
        return ck.finish()


if __name__ == "__main__":
    raise SystemExit(main())

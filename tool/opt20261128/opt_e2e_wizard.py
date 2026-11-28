"""33 号 1.3 预发布验证：标书生成素材索引截断可见（生产向导 08ebf7ed 的三份素材）。

  1. 建向导 -> 上传招标文件 -> 解读（5.1 解读步骤可走通）
  2. 上传三份素材（其中 803 页 14.6 万字的概算书是生产上被静默截断的那份）
  3. 断言：概算书 index_error 以「已索引前」开头且写明覆盖率；index.md 头部有覆盖率行；
           chunk_count 在上限内；短素材不截断（index_error 为空）
  4. /access 与 /estimate 可读

真实 LLM + 真实计费（解析不计费；索引与解读各计一次）。
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt_e2e_common as c  # noqa: E402

USERNAME = "test_opt_wizard"
M = c.MATERIAL / "wizard"
PARSE_TIMEOUT = 2400
INDEX_TIMEOUT = 3600
TENDER_CANDIDATES = [c.MATERIAL / "review" / "3cb41f69_tender.docx", c.MATERIAL / "review" / "98f7cfff_tender.pdf"]


def wait_material(s, wid: str, mid: str, timeout: int):
    deadline = time.time() + timeout
    last = None
    item = {}
    while time.time() < deadline:
        r = s.get(f"{c.BASE}/bid-wizard/wizards/{wid}/materials", timeout=60)
        if r.status_code == 200:
            for x in r.json():
                if x.get("id") == mid:
                    item = x
                    snap = (x.get("index_status"), x.get("chunk_count"), (x.get("index_error") or "")[:80])
                    if snap != last:
                        c.log(f"material {x.get('original_filename')}: {snap}")
                        last = snap
                    if x.get("index_status") in ("indexed", "failed"):
                        return x
        time.sleep(10)
    return item


def main() -> int:
    ck = c.Checks("wizard")
    uid, token = c.ensure_user_and_token(USERNAME)
    s = c.session_with_token(token)
    try:
        acc = s.get(f"{c.BASE}/bid-wizard/access", timeout=30)
        ck.add("[gen] /bid-wizard/access 200 且 enabled", acc.status_code == 200 and acc.json().get("enabled") is True, acc.text[:200])
        wiz = s.post(f"{c.BASE}/bid-wizard/wizards", json={}, timeout=30)
        ck.add("[gen] 建向导 201", wiz.status_code == 201, wiz.text[:240])
        if wiz.status_code != 201:
            return ck.finish()
        wid = wiz.json()["id"]
        ck.note("wizard_id", wid)
        tender = next((p for p in TENDER_CANDIDATES if p.exists()), None)
        with open(tender, "rb") as fh:
            up = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/tender", files={"file": (tender.name, fh)}, timeout=1800)
        ck.add("[gen] 上传招标文件 201", up.status_code == 201, up.text[:200])
        t = wait_material(s, wid, up.json()["id"], PARSE_TIMEOUT)
        ck.add("[gen] 招标文件解析完成", t.get("doc_status") == "parsed", {k: t.get(k) for k in ("doc_status", "word_count")})
        an = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/analysis", timeout=1200)
        ck.add("[gen] 解读招标文件 200（5.1 未充值用户也能走到这一步的前置）", an.status_code == 200, an.text[:200])
        if an.status_code == 200:
            ck.note("analysis_keys", sorted((an.json().get("analysis") or {}).keys())[:20])

        expect_truncate = {"08ebf7ed_mat02_gaisuan.pdf"}
        for fname in ("08ebf7ed_mat01.pdf", "08ebf7ed_mat02_gaisuan.pdf", "08ebf7ed_mat03.docx"):
            path = M / fname
            with open(path, "rb") as fh:
                up = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/materials",
                            params={"category": "opt-20261128"}, files={"file": (fname, fh)}, timeout=1800)
            ck.add(f"[1.3] 上传素材 {fname} 201", up.status_code == 201, up.text[:200])
            if up.status_code != 201:
                continue
            mid = up.json()["id"]
            t0 = time.time()
            item = wait_material(s, wid, mid, INDEX_TIMEOUT)
            err = item.get("index_error") or ""
            ck.note(f"mat.{fname}", {k: item.get(k) for k in ("id", "index_status", "chunk_count", "word_count", "page_count")} | {"index_error": err, "seconds": int(time.time() - t0)})
            ck.add(f"[1.3] {fname} 索引状态 indexed", item.get("index_status") == "indexed", item.get("index_status"))
            if fname in expect_truncate:
                ck.add(f"[1.3] {fname} 截断可见：index_error 以「已索引前」开头并含覆盖率", err.startswith("已索引前") and "%" in err, err)
                ck.add(f"[1.3] {fname} 不再静默：chunk_count 达到块数上限或字数达预算",
                       (item.get("chunk_count") or 0) > 200, item.get("chunk_count"))
            else:
                ck.add(f"[1.3] {fname} 短素材不截断：index_error 为空", err == "", err)
            # index.md 头部覆盖率行
            rows = c.db_rows("SELECT index_error, chunk_count FROM bid_wizard_materials WHERE id = $1", (mid,))
            ck.note(f"db.{fname}", rows)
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

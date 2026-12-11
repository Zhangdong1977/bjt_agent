#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""真实 Redis 上验证 TPM 限流器的 Lua：预算覆盖键 + 安全 / 活性 / FIFO。

只动一个一次性的 scratch 前缀（``llm_tpm_verify:<随机>``），不碰任何环境在用的 ``llm_tpm:window*``；
跑完自己把 scratch 键删干净。

为什么单测不够：单测的假 Redis 用 Python 复刻了 Lua 的语义（覆盖键的类型、取值范围都是照着脚本写的），
测不到三件事——键是别的类型时 GET 报 WRONGTYPE（脚本用 pcall 吃掉）、脚本本身出错（出错=这一次调用
没被限流，而且不报错）、真实时钟下的滑动窗口。这三件只能在真实 Redis 上验
（2026-11-30 上线时的教训：假实现的 eval 测不到 Lua 出错）。

用法（仓库根目录下，或经 stdin 送到远端主机）::

    python -I tool/verify_tpm_budget_override.py --redis-url redis://[:密码@]主机:6379/0
    ssh 主机 'cd <仓库根> && PYTHONPATH=. <python> - --redis-url …' < tool/verify_tpm_budget_override.py

不传 ``--redis-url`` 时用 ``backend/.env`` 的 ``REDIS_URL``（限流器线上用的就是它）。
退出码 0 = 全部通过。输出只用 ASCII（Windows 控制台是 GBK）。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
import sys
import threading
import time
import uuid

if "__file__" in globals():  # 当文件执行：把仓库根放进 sys.path（python -I 不带 cwd）
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        _failures.append(name)


def _mask(url: str) -> str:
    at = url.rfind("@")
    if at < 0 or "://" not in url:
        return url
    scheme_end = url.index("://") + 3
    return url[:scheme_end] + "***" + url[at:]


def main() -> int:
    # python -I 不认 PYTHONIOENCODING，Windows 控制台又是 GBK：输出统一 UTF-8、不可编码的字符不报错
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis-url", default=None)
    ap.add_argument("--prefix", default=None, help="只允许 llm_tpm_verify:* （防止误指到在用的窗口键）")
    args = ap.parse_args()

    import redis as redis_lib

    import backend.services.llm_rate_limiter as lim

    prefix = args.prefix or f"llm_tpm_verify:{uuid.uuid4().hex[:10]}"
    if not prefix.startswith("llm_tpm_verify:") or len(prefix) <= len("llm_tpm_verify:"):
        print(f"REFUSE  prefix must be llm_tpm_verify:<suffix>, got {prefix!r}")
        return 2
    url = args.redis_url or lim.get_settings().redis_url
    client = redis_lib.Redis.from_url(url, decode_responses=True, socket_timeout=10)

    live_budget_key = "llm_tpm:window:budget"
    live_before = (client.exists("llm_tpm:window"), client.get(live_budget_key))

    # 限流器的全部键都由 _window_key 派生：换成 scratch 前缀后，窗口 / 队列 / 覆盖键都落在 scratch 上。
    lim._window_key = prefix
    lim._tpm_budget = 1000                      # 「环境变量预算」：ARGV[2]
    bucket = lim._TokenBucket()
    bucket._redis = client                      # 不经 backend/.env 建连接池
    budget_key = lim._budget_override_key()
    window_key = lim._window_key
    print(f"redis={_mask(url)}  version={client.info('server')['redis_version']}  "
          f"prefix={prefix}  env_budget={lim._tpm_budget}")

    def r(tokens, now=None, waiter_id=""):
        return bucket.try_reserve(tokens, now=now, waiter_id=waiter_id)

    def applied() -> int:
        return bucket.last_budget_applied

    t0 = time.time()

    # ---- A. 没有覆盖键：按环境变量预算限流 ------------------------------------------
    check("A no-override: 900 admitted", r(900, t0) is True)
    check("A no-override: 200 more waits", r(200, t0) is False)
    check("A no-override: 100 admitted (exactly full)", r(100, t0) is True)
    check("A no-override: 1 more waits", r(1, t0) is False)
    check("A applied budget == env budget", applied() == 1000, f"applied={applied()}")

    # ---- B. 覆盖键调低：下一次预留就生效 ---------------------------------------------
    client.set(budget_key, "400")
    check("B lower: 1 token still waits (window holds 1000 > 400)", r(1, t0) is False)
    check("B lower: 400 admitted after the window slides", r(400, t0 + 61) is True)
    check("B lower: 1 more waits at 400", r(1, t0 + 61) is False)
    check("B applied budget == 400", applied() == 400, f"applied={applied()}")

    # ---- C. 覆盖键调高：同一时刻放行 -------------------------------------------------
    client.set(budget_key, "2500")
    check("C higher: 2100 admitted immediately", r(2100, t0 + 61) is True)
    check("C higher: full at 2500", r(1, t0 + 61) is False)
    check("C applied budget == 2500", applied() == 2500, f"applied={applied()}")

    # ---- D. 读不出来的值一律忽略（预算回到环境变量那份）-------------------------------
    unreadable = ["abc", "0", "-5", "", "nan", "inf", "1e999", "12abc", "1,000",
                  "\xef\xbc\x91\xef\xbc\x92\xef\xbc\x93\xef\xbc\x94\xef\xbc\x95"]   # 全角数字
    bad_detail = []
    for i, raw in enumerate(unreadable):
        client.set(budget_key, raw)
        at = t0 + 122 + 62 * i
        got = (r(1000, at), r(1, at), applied())       # 期望：放行 1000、挡住 1、生效预算 = 环境变量那份
        if got != (True, False, 1000):
            bad_detail.append(f"{ascii(raw)}->{got}")
    check(f"D unreadable values ignored ({len(unreadable)} values)", not bad_detail, "; ".join(bad_detail))

    # ---- E. 键是别的类型：GET 报 WRONGTYPE，被 pcall 吃掉 → 当作没设 -------------------
    for kind, make in (("zset", lambda: client.zadd(budget_key, {"x": 0})),
                       ("list", lambda: client.rpush(budget_key, "x")),
                       ("hash", lambda: client.hset(budget_key, "x", "1"))):
        client.delete(budget_key)
        make()
        at = t0 + 122 + 62 * len(unreadable) + 62 * (["zset", "list", "hash"].index(kind))
        got = (r(1000, at), r(1, at), applied())
        check(f"E wrong-type key ({kind}) ignored", got == (True, False, 1000), f"got={got}")
    client.delete(budget_key)

    # ---- F. 覆盖键过期 / 删除 → 回到环境变量预算 --------------------------------------
    client.set(budget_key, "3000", ex=1)
    at = t0 + 122 + 62 * (len(unreadable) + 4)
    check("F expiring override: 2000 + 500 admitted at 3000", r(2000, at) is True and r(500, at) is True)
    check("F applied budget == 3000", applied() == 3000, f"applied={applied()}")
    time.sleep(1.3)
    check("F after expiry: 600 + 600 does not fit", r(600, at + 62) is True and r(600, at + 62) is False)
    check("F applied budget back to env budget", applied() == 1000, f"applied={applied()}")

    # ---- G. 数字写法：与 Lua tonumber 同口径（取整） -----------------------------------
    forms = [("15000", 15000), (" 16000 ", 16000), ("1.7e4", 17000), ("18000.9", 18000)]
    got = []
    for raw, _ in forms:
        client.set(budget_key, raw)
        r(1, at + 124)
        got.append(applied())
    check("G numeric forms floored", got == [exp for _, exp in forms], f"got={got}")
    client.delete(budget_key)

    # ---- H. 真实时钟（Redis TIME）下的安全 / FIFO / 活性 / 失联队首 -------------------------
    # 先清掉 A–G 用「指定时刻」写进去的预留，H 全部走真实时间。
    for suffix in ("", ":queue", ":seen", ":budget"):
        client.delete(prefix + suffix)
    client.set(budget_key, "6000")

    # H1 安全：8 个线程 3 秒内密集抢额度（每笔 50–300，抢不到就退队重发）。这一轮的 offered load
    #    远超容量，只看「任意 60s 窗口放行量 ≤ 覆盖值」和「退队的等待者不留残余」，不指望都放行。
    lock = threading.Lock()
    admitted: list[tuple[float, int]] = []
    hammer_until = time.monotonic() + 3.0

    def hammer(n: int) -> None:
        rng = random.Random(1000 + n)
        while time.monotonic() < hammer_until:
            want = rng.randint(50, 300)
            waiter = f"h{n}-{rng.randrange(1 << 32):08x}"
            if r(want, waiter_id=waiter):
                with lock:
                    admitted.append((time.monotonic(), want))
            else:
                bucket.cancel_waiter(waiter)
            time.sleep(rng.uniform(0.01, 0.05))

    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)
    rows = client.zrange(window_key, 0, -1, withscores=True)
    worst = 0
    for _, score in rows:
        total = sum(int(m.rsplit(":", 1)[1]) for m, s in rows if s > score - 60000 and s <= score)
        worst = max(worst, total)
    # 每笔 50–300（均值 175）：一个窗口最多放得下约 34 笔，之后的请求全被挡——放行数下限按这个定
    check("H1 hammering: any 60s window admitted <= override 6000",
          len(admitted) >= 25 and rows and worst <= 6000,
          f"admitted={len(admitted)} reservations={len(rows)} worst_window={worst}")
    check("H1 hammering: cancelled waiters leave the queue empty", client.zcard(prefix + ":queue") == 0,
          f"queue={client.zcard(prefix + ':queue')}")

    # H2 FIFO + 不饿死：一笔大预留把窗口占满后，后来者按到达顺序排队；大预留滑出窗口（60s）后
    #    按队首顺序依次放行——最长等待 ≈ 一个窗口，后到的不许插到先到的前面。
    for suffix in ("", ":queue", ":seen"):
        client.delete(prefix + suffix)
    plan = [5500, 400, 200, 300, 200, 200, 200, 1000]      # 合计 8000 > 6000：2 号起都得等
    order: list[tuple[int, float]] = []                    # (线程号, 放行时刻相对 t_start；-1 = 没等到)
    t_start = time.monotonic()

    def one_by_one(n: int) -> None:
        time.sleep(max(0.0, t_start + 0.3 * n - time.monotonic()))   # 每 0.3s 到一个，到达顺序 = 线程号
        while True:
            got = r(plan[n], waiter_id=f"q{n}")
            at = time.monotonic() - t_start            # 一返回就取时刻：等到锁再取会把相邻两次放行的先后颠倒
            if got:
                with lock:
                    order.append((n, at))
                return
            if at > 80:
                print(f"  STARVED waiter=q{n} tokens={plan[n]}")
                with lock:
                    order.append((n, -1.0))
                return
            time.sleep(0.1)

    threads = [threading.Thread(target=one_by_one, args=(i,)) for i in range(len(plan))]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=100)
    by_time = sorted(order, key=lambda x: x[1])
    first_two = by_time[:2]
    admit = dict(order)
    queued_times = [admit[n] for n in range(2, len(plan))]
    # 后到的不许比先到的早 50ms 以上：各线程按自己的 0.1s 节奏轮询，相邻两次放行只差几毫秒，
    # 客户端取时刻有抖动；真插队会早出一整个窗口，仍然抓得到。
    inorder = all(b >= a - 0.05 for a, b in zip(queued_times, queued_times[1:]))
    check("H2 FIFO: all admitted, the two that fit went straight through",
          len(order) == len(plan) and all(t >= 0 for _, t in order)
          and sorted(n for n, _ in first_two) == [0, 1] and all(t < 5.0 for _, t in first_two),
          f"order={[(n, round(t, 1)) for n, t in by_time]}")
    check("H2 FIFO: queued waiters admitted in arrival order after the big one slides out (<= ~one window)",
          len(order) == len(plan) and inorder and all(59.5 <= t <= 70.0 for t in queued_times),
          f"admissions in arrival order={[(n, round(admit[n], 2)) for n in range(2, len(plan))]}")

    # H3 活性：低于生效预算的稳定消费者一次都不该被挡（8 token / 100ms = 4800/min < 6000）
    for suffix in ("", ":queue", ":seen"):
        client.delete(prefix + suffix)
    blocked = 0
    until = time.monotonic() + 2.5
    while time.monotonic() < until:
        if not r(8):
            blocked += 1
        time.sleep(0.1)
    check("H3 steady consumer below the override is never throttled", blocked == 0, f"blocked={blocked}")

    # H4 失联队首：不再轮询的队首超过租约（15s）后被自动摘除，后面一直在轮询的等待者随即放行
    #    （2026-12-03 FIFO 修复里防死锁的那一段，只能在真实时钟上看）。
    #    队列分值是毫秒：同一毫秒入队的两个等待者按 id 字典序排。要让队首稳定，名字上 w1 < w2，
    #    且 w1 入队后隔 10ms 再让 w2 来（2026-12-11 预发布主机上调用只要 1ms，"alive-" 排到了
    #    "dead-" 前面，这一项假失败过一次）。这种并列对生产无害：同时到达的请求谁先谁后都算公平，
    #    而且顺序一入队就固定（NX），不会反复插队。
    for suffix in ("", ":queue", ":seen"):
        client.delete(prefix + suffix)
    client.set(budget_key, "1200")
    check("H4 dead head: 700 admitted, 900 left waiting as the head",
          r(700) is True and r(900, waiter_id="w1-dead") is False)
    time.sleep(0.01)
    t_dead = time.monotonic()
    admitted_after = None
    while time.monotonic() - t_dead < 18.0:
        if r(500, waiter_id="w2-alive"):
            admitted_after = time.monotonic() - t_dead
            break
        time.sleep(0.25)
    check("H4 dead head: later waiter blocked ~15s then admitted after the lease expires",
          admitted_after is not None and 14.0 <= admitted_after <= 17.5,
          f"admitted_after={admitted_after}")

    # ---- I. 生产路径：async 包装 + 线程 + 真实 Lua，排队中调大预算即放行 -----------------
    for suffix in ("", ":queue", ":seen", ":budget"):
        client.delete(prefix + suffix)
    lim._last_announced_budget = None
    records: list[str] = []

    class _Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _Grab(level=logging.INFO)
    lim.logger.addHandler(handler)
    lim.logger.setLevel(logging.INFO)
    try:
        async def scenario() -> float:
            client.set(budget_key, "1200")             # 覆盖值不等于环境变量预算，日志来源才分得清
            await lim.reserve_llm_tokens(1000, timeout=5.0)
            loop = asyncio.get_running_loop()
            waited = loop.create_future()

            async def waiter() -> None:
                await lim.reserve_llm_tokens(900, timeout=60.0)
                waited.set_result(time.monotonic())

            task = asyncio.ensure_future(waiter())
            await asyncio.sleep(0.8)
            if waited.done():
                return -1.0
            client.set(budget_key, "5000")              # 排队中把预算调大
            begin = time.monotonic()
            await asyncio.wait_for(waited, timeout=30)
            return time.monotonic() - begin

        took = asyncio.run(scenario())
        check("I queued waiter admitted right after the budget is raised (production code path)", 0 <= took < 5.0,
              f"took={took:.2f}s")
        check("I budget change logged once per value",
              records.count("[LLMRateLimiter] TPM budget in effect: 1200/min (source: Redis key " + budget_key + ")") == 1
              and records.count("[LLMRateLimiter] TPM budget in effect: 5000/min (source: Redis key " + budget_key + ")") == 1,
              f"records={[x for x in records if 'in effect' in x]}")
    finally:
        lim.logger.removeHandler(handler)

    # ---- 收尾：scratch 键删干净，在用的键没被碰过 --------------------------------------
    leftovers = []
    for key in client.scan_iter(match=prefix + "*", count=200):
        leftovers.append(key)
        client.delete(key)
    check("cleanup: scratch keys removed", not leftovers or not list(client.scan_iter(match=prefix + "*", count=200)),
          f"removed={len(leftovers)}")
    live_after = (client.exists("llm_tpm:window"), client.get(live_budget_key))
    check("live keys untouched", live_before[1] == live_after[1],
          f"llm_tpm:window exists {live_before[0]}->{live_after[0]}, override {live_before[1]!r}->{live_after[1]!r}")

    print(f"RESULT: {'ALL PASSED' if not _failures else 'FAILED ' + str(len(_failures))} "
          f"({', '.join(_failures) if _failures else 'no failures'})")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())

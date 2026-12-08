"""web.py 抢场线程单测:python test_web.py(无需 pytest,不打网络、不碰真 config.json)

用 FakeWx(见 test_snipe.py)顶替 snipe.Wesais、用内存配置顶替 config.json,
把 /api/snipe 起的线程跑到底,锁住 2026-12-04 评审的几条:
  停止后不再发单 / 成功订单即时发布且不丢 / 下单读超时=待核对 /
  首单前只拉一次矩阵 / 等待期换 token 后探测用新客户端 / 放场点刚过给宽限
以及页面:脚本里引用的元素 id 必须都在 HTML 里(#countdown 缺失曾让日志/弹层/响铃被跳过)。
"""
import copy
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import snipe  # noqa: E402
import web  # noqa: E402
from test_snipe import FakeWx  # noqa: E402

REAL_WESAIS = snipe.Wesais
DATE = FakeWx.date  # 2099-01-03
VENUE = {"business_id": "1", "stadium_id": "2", "ground_id": "3"}


def mk_cfg(names=("A", "B")):
    return {"venue": VENUE, "token": names[0],
            "accounts": [{"name": n, "token": n, "hours": "09:00-12:00", "field": "any"}
                         for n in names],
            "snipe": {"publish_hour": 9, "fast_interval_ms": 50, "fast_seconds": 30,
                      "slow_interval_ms": 100, "max_minutes": 5}}


class FastStop:
    """STOP.wait(x) 最多真等 50ms:等待/轮询循环才可能在测试里跑完"""

    def __init__(self):
        self.flag = threading.Event()

    def wait(self, t=None):
        return self.flag.wait(min(t if t is not None else 0.05, 0.05))

    def is_set(self):
        return self.flag.is_set()

    def set(self):
        self.flag.set()

    def clear(self):
        self.flag.clear()


class Harness:
    """每个用例:换掉 load_cfg/save_cfg/日志目录,复位 STATE/STOP,起线程跑完"""

    def __init__(self, cfg):
        self.cfg = cfg
        FakeWx.reset()
        web.STATE.update(phase="idle", log=[], result=None, trigger_at=None,
                         offset=0.0, alarm=None)
        web.STOP = FastStop()
        web.WORKER = None
        self.saved = (web.client_of, web.load_cfg, web.save_cfg, web.LOG_DIR, web.EVID_DIR,
                      web.RECHECK_S, web.server_now, snipe.Wesais)
        self.dir = Path(tempfile.mkdtemp(prefix="court-booking-test-"))
        web.LOG_DIR = web.EVID_DIR = self.dir
        web.load_cfg = lambda: copy.deepcopy(self.cfg)
        web.save_cfg = lambda cfg: None  # 绝不写真 config.json
        web.client_of = lambda cfg, acc: snipe.Wesais({"venue": cfg["venue"], "token": acc["token"]})
        snipe.Wesais = FakeWx

    def close(self):
        (web.client_of, web.load_cfg, web.save_cfg, web.LOG_DIR, web.EVID_DIR,
         web.RECHECK_S, web.server_now, snipe.Wesais) = self.saved
        FakeWx.reset()

    def start(self, date=DATE, fields=("any", "any")):
        c = web.app.test_client()
        r = c.post("/api/snipe", json={"date": date, "fields": list(fields)})
        j = r.get_json() or {}
        assert r.status_code == 200 and j.get("ok"), (r.status_code, j)
        return j

    def join(self, timeout=15):
        web.WORKER.join(timeout)
        assert not web.WORKER.is_alive(), f"线程没结束: phase={web.STATE['phase']}"
        return web.STATE

    @staticmethod
    def warp_clock(server_ts, speed=200):
        """把"服务器时间"摆在 server_ts,并让它跑快 speed 倍(等待/轮询的超时才测得动)"""
        t0 = time.time()
        FakeWx.now = server_ts
        web.server_now = lambda: server_ts + (time.time() - t0) * speed

    @staticmethod
    def pub_day(hour=9, minute=0):
        """目标日 DATE 的放场时刻(= 目标日 - 2 天)"""
        return (datetime.strptime(DATE, "%Y-%m-%d") - timedelta(days=2)).replace(
            hour=hour, minute=minute, second=0, microsecond=0).timestamp()


def logged(st, text):
    return any(text in line["m"] for line in st["log"])


# ---------------------------------------------------------------- 直接匹配(目标日已放场)

def test_both_order_single_matrix():
    """两号各得一单;首单前只拉一次矩阵(取证快照复用同一份);订单即时发布"""
    h = Harness(mk_cfg())
    try:
        h.start()
        st = h.join()
        assert st["phase"] == "success", st["log"]
        assert [o["account"] for o in st["result"]["orders"]] == ["A", "B"], st["result"]
        A, B = FakeWx.state["A"], FakeWx.state["B"]
        assert len(A["orders"]) == len(B["orders"]) == 1, (A["orders"], B["orders"])
        assert A["n_matrix"] == 1, f"两号共用一份矩阵,应只拉 1 次,实际 {A['n_matrix']}"
        assert (h.dir / f"{DATE}-first-matrix.json").exists(), "首帧取证快照应落盘"
        assert st["result"]["unknown"] == [] and not st["alarm"]
    finally:
        h.close()
    print("[OK] 双号各得一单;首单前只拉一次矩阵;取证快照落盘")


def test_stop_mid_round_sends_no_more_orders():
    """主号下单成功的同时点了停止:小号不再发单;已成功的订单照常发布(评审 P1)"""
    h = Harness(mk_cfg())
    try:
        FakeWx.prep("A", on_order=lambda fx: web.STOP.set())
        h.start()
        st = h.join()
        B = FakeWx.state["B"]
        assert B["orders"] == [], f"停止后小号不该再发单: {B['orders']}"
        assert [o["account"] for o in st["result"]["orders"]] == ["A"], "已成功的订单不能丢"
        assert st["phase"] == "success", st["phase"]
    finally:
        h.close()
    print("[OK] 停止:剩余的号不再发单,已成功的订单不丢")


def test_read_timeout_marks_unknown():
    """主号下单读超时:不重发、标待核对并报警;小号照常"""
    h = Harness(mk_cfg())
    try:
        FakeWx.prep("A", script=[requests.exceptions.ReadTimeout("rt"), {"code": 200}])
        h.start()
        st = h.join()
        A, B = FakeWx.state["A"], FakeWx.state["B"]
        assert len(A["orders"]) == 1, "读超时后不该对主号再下单"
        assert len(B["orders"]) == 1, "小号不受影响"
        assert st["result"]["unknown"] == ["A"], st["result"]
        assert [o["account"] for o in st["result"]["orders"]] == ["B"]
        assert "A" in (st["alarm"] or "") and "待支付" in st["alarm"], st["alarm"]
        assert st["phase"] == "success" and logged(st, "[待核对] A")
    finally:
        h.close()
    print("[OK] 下单读超时:不重发、进待核对、报警提示去小程序看")


def test_rejected_moves_to_next_window():
    """服务端明确拒绝 → 同一个候选不重复,换下一个(同起点短一段:1# 11:00-12:00)"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", script=[{"code": 400, "message": "已被预订"}])
        h.start()
        st = h.join()
        A = FakeWx.state["A"]
        assert [o[0] for o in A["orders"]] == [
            ("S-1#-11:00--12:00", "S-1#-12:00--13:00"),
            ("S-1#-11:00--12:00",)], A["orders"]
        assert len({o[1] for o in A["orders"]}) == 2, "两次是不同的单,request_id 应不同"
        assert st["phase"] == "success" and st["result"]["orders"][0]["account"] == "A"
    finally:
        h.close()
    print("[OK] 下单被拒:换下一个候选,不重复")


def test_manual_order_timeout_says_check():
    """测试下单读超时:页面提示去小程序核对,而不是报"失败"让人重下"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", script=[requests.exceptions.ReadTimeout("rt")])
        c = web.app.test_client()
        r = c.post("/api/order", json={"date": DATE, "field": "1#", "start": "11:00",
                                       "end": "13:00", "acc": 0}).get_json()
        assert "error" in r and "待支付" in r["error"], r
    finally:
        h.close()
    print("[OK] 测试下单读超时:提示核对不提示重下")


# ---------------------------------------------------------------- 等待 → 放场(带时钟)

def test_late_start_within_grace_polls():
    """放场点过了 1 分钟才点开抢(目标日还没进列表):不判死,直接轮询到放场"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", released=False, release_after=4)
        h.warp_clock(h.pub_day(9, 1))
        h.start()
        st = h.join()
        assert st["phase"] == "success", st["log"]
        assert logged(st, "直接轮询"), "放场点刚过应记一条'直接轮询'"
    finally:
        h.close()
    print("[OK] 放场点刚过 1 分钟:宽限内直接轮询,照常抢到")


def test_late_beyond_grace_fails():
    """放场点过了 7 分钟(超过 max_minutes)还没放:明确失败,不空等"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", released=False)
        h.warp_clock(h.pub_day(9, 7))
        h.start()
        st = h.join()
        assert st["phase"] == "failed" and logged(st, "放场时间可能变了"), st["log"]
    finally:
        h.close()
    print("[OK] 放场点过了超过宽限:明确失败")


def test_refreshed_token_used_after_swap():
    """等待期主号 token 失效、页面贴了新 token:复验采纳后,放场探测/拉矩阵用新客户端。
    旧实现把启动时的实例存成 wx0 一直用 → 探测一路 401 到超时(评审 P1)"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", released=False)                     # "A" = 启动时的旧 token
        FakeWx.prep("A2", released=False, release_after=3)   # "A2" = 页面上新贴的 token
        h.cfg["accounts"][0]["token"] = "A"                  # 开抢那一刻 config 里还是旧 token
        web.RECHECK_S = 0                                    # 每圈都复验

        def swap(fx):  # 第 2 次 date_list(= 判断"是否已放场"那次)之后:旧 token 失效、配置换成新 token
            if fx.st["n_date"] == 2:
                fx.st["alive"] = False
                h.cfg["accounts"][0]["token"] = "A2"
        FakeWx.state["A"]["on_date"] = swap
        h.warp_clock(h.pub_day(9, 0) - 40)  # 服务器时间 = 离放场还有 40 秒
        h.start()
        st = h.join()
        assert st["phase"] == "success", f"换 token 后应照常抢到: {st['log']}"
        assert len(FakeWx.state["A2"]["orders"]) == 1, "下单应走新 token 的客户端"
    finally:
        h.close()
    print("[OK] 等待期换 token:探测/下单走新客户端")


def test_api_date_rules():
    """/api/snipe:过去日期拒绝;未来日期进入等待,停止后状态=stopped"""
    h = Harness(mk_cfg(("A",)))
    try:
        c = web.app.test_client()
        r = c.post("/api/snipe", json={"date": "2020-01-01", "fields": ["any"]}).get_json()
        assert "error" in r and "未来日期" in r["error"], r
        soon = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d")
        j = h.start(date=soon, fields=("any",))
        assert j["date"] == soon, j
        time.sleep(0.3)
        assert web.STATE["phase"] == "waiting", web.STATE["phase"]
        c.post("/api/stop")
        st = h.join()
        assert st["phase"] == "stopped", st["phase"]
        assert logged(st, soon), "日志应写明确的目标日期"
    finally:
        h.close()
    print("[OK] /api/snipe:过去日期拒绝、具体日期进等待、可停止")


# ---------------------------------------------------------------- 页面

def test_page_ids_exist():
    """脚本里 $('xxx') 引用的元素 id 必须都在 HTML 里。
    2026-12-04 评审 P1:#countdown 不存在,tick 每秒在它身上抛错,其后的日志、
    「抢到了」弹层、响铃全被跳过——页面看着正常,抢到了却不知道。"""
    html = (web.TOOL_DIR / "templates" / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r"\$\('([A-Za-z0-9_]+)'\)", html))  # 运行时拼接的 tok${i} 不在此列
    have = set(re.findall(r'id="([A-Za-z0-9_]+)"', html))
    missing = sorted(used - have)
    assert used and not missing, f"脚本引用了页面没有的元素: {missing}"
    print(f"[OK] 页面脚本引用的 {len(used)} 个 id 全部存在")


if __name__ == "__main__":
    test_both_order_single_matrix()
    test_stop_mid_round_sends_no_more_orders()
    test_read_timeout_marks_unknown()
    test_rejected_moves_to_next_window()
    test_manual_order_timeout_says_check()
    test_late_start_within_grace_polls()
    test_late_beyond_grace_fails()
    test_refreshed_token_used_after_swap()
    test_api_date_rules()
    test_page_ids_exist()
    print("\n全部通过 ✓")

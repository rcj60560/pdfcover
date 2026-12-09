"""web.py 抢场线程单测:python test_web.py(无需 pytest,不打网络、不碰真 config.json)

用 FakeWx(见 test_snipe.py)顶替 snipe.Wesais、用内存配置顶替 config.json,
把 /api/snipe 起的线程跑到底,锁住 2026-12-04 评审的几条:
  停止后不再发单 / 成功订单即时发布且不丢 / 下单读超时=待核对 /
  首单前只拉一次矩阵 / 等待期换 token 后探测用新客户端 / 放场点刚过给宽限
以及页面:脚本里引用的元素 id 必须都在 HTML 里(#countdown 缺失曾让日志/弹层/响铃被跳过)。
"""
import copy
import json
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
import test_snipe as ts  # noqa: E402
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
                      web.RECHECK_S, web.server_now, snipe.Wesais, web.POST_SNAPSHOT_S,
                      web.SUSPEND_GRACE_S)
        self.dir = Path(tempfile.mkdtemp(prefix="court-booking-test-"))
        web.LOG_DIR = web.EVID_DIR = self.dir
        web.POST_SNAPSHOT_S = ()  # 定点快照要真等 1~30 分钟,默认关;单独的用例里打开
        web.load_cfg = lambda: copy.deepcopy(self.cfg)
        web.save_cfg = lambda cfg: None  # 绝不写真 config.json
        web.client_of = lambda cfg, acc: snipe.Wesais({"venue": cfg["venue"], "token": acc["token"]})
        snipe.Wesais = FakeWx

    def close(self):
        (web.client_of, web.load_cfg, web.save_cfg, web.LOG_DIR, web.EVID_DIR,
         web.RECHECK_S, web.server_now, snipe.Wesais, web.POST_SNAPSHOT_S,
         web.SUSPEND_GRACE_S) = self.saved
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
        first = json.loads(snipe.evidence_paths(h.dir, DATE)["first"].read_text(encoding="utf-8"))
        assert first["release"]["probe"] == 2 and first["el"] > 0, (first["release"], first["el"])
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


# ---------------------------------------------------------------- 取证(放场前后的矩阵 = 证据)


def test_evidence_weekend_locked_morning():
    """周末常态:9-11 全是 0 元已锁、11-13 有价 → 照常抢到 11:00-13:00,同时留下证据:
    首帧(接口原始字段 + 服务器时间)、时间线、人读报告(结论:9-11 首帧全是 0 元已锁)"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.matrix_fn = lambda date: ts.weekend_matrix()
        h.start()
        st = h.join()
        assert st["phase"] == "success", st["log"]
        assert FakeWx.state["A"]["orders"][0][0] == ("S-1#-11:00--12:00", "S-1#-12:00--13:00")
        paths = snipe.evidence_paths(h.dir, DATE)
        first = json.loads(paths["first"].read_text(encoding="utf-8"))
        assert first["slots"]["1#|09:00--10:00"] == {
            "p": "0.00", "lock": True, "st": 206, "overdue": False, "ok": False}, first["slots"]["1#|09:00--10:00"]
        assert first["summary"]["09:00"]["free_locked"] == 2 and first["summary"]["11:00"]["paid_open"] == 2
        assert first["venue"] == VENUE and first["release"] is None  # 目标日早已放场 → 没有放场探测信息
        assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", first["time"]), first["time"]
        assert first["hours"] == "09:00-12:00" and isinstance(first["clock_offset_s"], float)
        entries = snipe.read_jsonl(paths["timeline"])
        assert [e["tag"] for e in entries] == ["first"], entries
        text = paths["report"].read_text(encoding="utf-8")
        assert text.count("点段共 2 格:首帧全部是 0 元(已锁 2、未锁 0)") == 2, text
        assert logged(st, "首帧已存") and logged(st, "报告"), st["log"][-2:]
        grid = [x["m"] for x in st["log"] if x["m"].startswith("[取证] ")]
        assert any("锁=0元已锁" in x for x in grid), grid[-3:]
        rows = {x.split()[1]: x.split()[2:] for x in grid if re.match(r"\[取证\] \s*\d+# ", x)}
        assert rows == {"1#": ["锁", "锁", "可", "可"], "2#": ["锁", "锁", "可", "可"]}, rows
        assert "## 各场地状态(首帧 " in text
    finally:
        h.close()
    print("[OK] 取证:抢场同时留首帧原始字段 + 时间线 + 报告(9-11 全 0 元已锁)")


def test_timeline_records_changes():
    """抢的过程中态势变了(多放开一块 10-11 点的场)→ 时间线多一条 round,报告多一行"""
    h = Harness(mk_cfg(("A", "B")))
    try:
        calls = {"n": 0}

        def changing(date):
            calls["n"] += 1
            extra = [("1#", "10:00--11:00")] if calls["n"] >= 2 else []
            return ts.weekend_matrix(extra_open=extra)

        FakeWx.matrix_fn = changing
        # 第一轮 B 的 6 个候选(两块场的 11-13/11-12/12-13)全被拒 → 进入第二轮
        FakeWx.prep("B", script=[{"code": 400, "message": "已被预订"}] * 6)
        h.start()
        st = h.join()
        assert st["phase"] == "success", st["log"]
        B = FakeWx.state["B"]
        assert B["orders"][-1][0] == ("S-1#-10:00--11:00", "S-1#-11:00--12:00", "S-1#-12:00--13:00"), B["orders"]
        entries = snipe.read_jsonl(snipe.evidence_paths(h.dir, DATE)["timeline"])
        assert [e["tag"] for e in entries] == ["first", "round"], [e["tag"] for e in entries]
        assert entries[0]["summary"]["10:00"]["paid_open"] == 0 and entries[1]["summary"]["10:00"]["paid_open"] == 1
        assert entries[1]["cells"]["1#|10:00--11:00"]["p"] == "36.00"
    finally:
        h.close()
    print("[OK] 取证:态势变化进时间线(不多发请求),报告跟着多一行")


def test_post_monitor_snapshots():
    """抢完后的定点快照:放场后 N 秒各拍一次,时间线标 post,报告跟着更新"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.matrix_fn = lambda date: ts.weekend_matrix()
        h.start()
        h.join()
        web.POST_SNAPSHOT_S = (0, 1)
        base = time.time()
        web.post_monitor(DATE, "09:00-12:00", h.cfg, base, {"probe": 3, "seconds": 0.9},
                         lambda: web.client_of(h.cfg, h.cfg["accounts"][0]))
        entries = snipe.read_jsonl(snipe.evidence_paths(h.dir, DATE)["timeline"])
        assert [e["tag"] for e in entries] == ["first", "post", "post"], [e["tag"] for e in entries]
        assert entries[1]["el"] >= 0 and entries[2]["el"] >= 1, entries[1:]
        text = snipe.evidence_paths(h.dir, DATE)["report"].read_text(encoding="utf-8")
        rows = [x for x in text.splitlines() if x.startswith("| ") and not x.startswith("| 服务器时间")]
        assert len(rows) == 3, rows  # 定点快照即使态势没变也各占一行:过段时间还锁着,正是要点
        st = web.STATE
        assert logged(st, "放场后 1.0 秒快照"), st["log"][-2:]
    finally:
        h.close()
    print("[OK] 取证:抢完后台定点续拍(1/3/5/10/15/20/30 分钟),时间线与报告同步")


class DozingStop(FastStop):
    """第一次 wait() 多睡一会儿,模拟电脑睡眠把进程挂起"""

    def __init__(self, doze):
        super().__init__()
        self.doze = doze

    def wait(self, t=None):
        planned = min(t if t is not None else 0.05, 0.05)
        if self.doze:
            time.sleep(self.doze)
            self.doze = 0
        return self.flag.wait(planned)


def test_suspend_during_wait_is_recorded():
    """等待期电脑睡了一下:日志打[警告]并出红条;发现放场那行写"距放场时刻 N 秒";
    首帧晚了也在日志和报告里点明——事后才分得清"没准时"和"场地锁着"(2026-12-09)"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", released=False, release_after=3)
        FakeWx.matrix_fn = lambda date: ts.weekend_matrix()
        # 离放场还有 0.3 秒(真实速度):这一次等计划 0.3 秒,实际被"睡眠"拖到 0.5 秒以上
        h.warp_clock(h.pub_day(9, 0) - 5.3, speed=1)
        web.SUSPEND_GRACE_S = 0.02
        web.STOP = DozingStop(doze=0.5)
        h.start()
        st = h.join()
        assert st["phase"] == "success", st["log"]
        assert logged(st, "电脑中途睡眠/被挂起"), [x["m"] for x in st["log"] if "警告" in x["m"]]
        assert "睡眠/被挂起" in (st["alarm"] or ""), st["alarm"]
        assert any("距 01-01 09 点放场时刻" in x["m"] and "开轮后" in x["m"] for x in st["log"]), st["log"][:6]
        # 首帧晚了(放场后 186 秒才拍到):日志和报告都要点明"不是放场瞬间"
        late_m = ts.weekend_matrix()
        web.take_evidence(late_m, DATE, "09:00-12:00", h.cfg, web.server_now() - 186.5, None, "first")
        assert logged(web.STATE, "首帧是放场后 186 秒才拍到的,不是放场瞬间"), web.STATE["log"][-3:]
        n_warn = sum("电脑中途睡眠" in x["m"] for x in web.STATE["log"])
        web.check_suspend(time.time() - 30.01, 30)  # 只比计划多 0.01 秒,没超宽限(本用例里是 0.02):不报
        assert sum("电脑中途睡眠" in x["m"] for x in web.STATE["log"]) == n_warn
    finally:
        h.close()
    print("[OK] 电脑中途睡眠:日志[警告]+红条;放场行写距放场时刻;首帧晚了在报告里标明")


def test_keep_awake_during_run():
    """抢场线程起跑即阻止系统睡眠(线程结束自动解除);定点快照线程开头开、结尾关"""
    h = Harness(mk_cfg(("A",)))
    try:
        calls = []
        orig = snipe.keep_awake
        snipe.keep_awake = lambda on=True: calls.append(on)
        try:
            h.start()
            h.join()
            web.POST_SNAPSHOT_S = (0,)
            web.post_monitor(DATE, "09:00-12:00", h.cfg, time.time(), None,
                             lambda: web.client_of(h.cfg, h.cfg["accounts"][0]))
        finally:
            snipe.keep_awake = orig
        assert calls == [True, True, False], calls
    finally:
        h.close()
    print("[OK] 抢场/定点快照期间阻止电脑睡眠(8:52 睡着错过放场的教训)")


def test_post_monitor_started_after_release():
    """走过"等待→放场"的抢场,收尾时会起后台定点快照线程"""
    h = Harness(mk_cfg(("A",)))
    try:
        FakeWx.prep("A", released=False, release_after=3)
        FakeWx.matrix_fn = lambda date: ts.weekend_matrix()
        h.warp_clock(h.pub_day(9, 1))
        started = []
        orig = web.start_post_monitor
        web.start_post_monitor = lambda *a, **k: started.append(a)
        try:
            h.start()
            st = h.join()
        finally:
            web.start_post_monitor = orig
        assert st["phase"] == "success" and len(started) == 1, (st["phase"], started)
        assert started[0][0] == DATE and started[0][3] == h.pub_day(9, 0), started  # 目标日、放场时刻
        assert started[0][4]["probe"] == 1 and started[0][4]["seconds"] >= 0, started[0][4]  # 开轮第 1 次探测就发现放场
    finally:
        h.close()
    print("[OK] 取证:抢场收尾自动起定点快照")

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
    test_evidence_weekend_locked_morning()
    test_timeline_records_changes()
    test_post_monitor_snapshots()
    test_suspend_during_wait_is_recorded()
    test_keep_awake_during_run()
    test_post_monitor_started_after_release()
    test_page_ids_exist()
    print("\n全部通过 ✓")

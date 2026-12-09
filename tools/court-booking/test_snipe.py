"""snipe.py 纯函数单测:python test_snipe.py(无需pytest)

锁住的三个关键行为:
  next_snipe_day  周四/周五才有周末场可抢;错过当天9点顺延到下一个放场日
  windows         滑窗匹配:最早开始优先、场地按序、同起点长段优先、尾段可延1小时
  expand_hours    整点区间解析(原有)
"""
import copy
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import snipe  # noqa: E402


def mk_slot(field, t, price="36.00", lock=False):
    return {"sku": f"S-{field}-{t}", "sku_name": f"多功能馆羽毛球--{field}",
            "time_str": t, "is_lock": lock, "lock_status": 206 if lock else 0,
            "is_overdue": False, "price": price}


def mk_matrix(locked, fields=("1#", "2#")):
    """locked: {(field, time)} 不可订集合;其余 9-14 点槽全部可订"""
    slots = {}
    for f in fields:
        for h in range(9, 14):
            t = f"{h:02d}:00--{h + 1:02d}:00"
            slots[(f, t)] = mk_slot(f, t, lock=((f, t) in locked))
    return {"fields": list(fields), "slots": slots}


def hours_of(slots):
    return f"{slots[0]['time_str'][:5]}-{int(slots[-1]['time_str'][:2]) + 1:02d}:00"


# ---------------------------------------------------------------- next_snipe_day

def test_next_snipe_day():
    cases = [
        # (now,                        expect_snipe_day, expect_target, target_week)
        ("2026-10-29 08:00", "2026-10-29", "2026-10-31", "周六"),  # 周四早 → 抢周六
        ("2026-10-29 10:00", "2026-10-30", "2026-11-01", "周日"),  # 周四9点已过 → 明天抢周日
        ("2026-10-30 08:00", "2026-10-30", "2026-11-01", "周日"),  # 周五早 → 抢周日
        ("2026-10-30 10:00", "2026-11-05", "2026-11-07", "周六"),  # 周五9点已过 → 下周四
        ("2026-10-31 08:00", "2026-11-05", "2026-11-07", "周六"),  # 周六 → 下周四
        ("2026-11-01 08:00", "2026-11-05", "2026-11-07", "周六"),  # 周日 → 下周四
        ("2026-11-04 20:00", "2026-11-05", "2026-11-07", "周六"),  # 周三晚 → 明早周四
    ]
    for now_s, day_s, target_s, week in cases:
        now = datetime.strptime(now_s, "%Y-%m-%d %H:%M")
        day, target, wk = snipe.next_snipe_day(now)
        assert day and day.strftime("%Y-%m-%d") == day_s, \
            f"{now_s}: 期望抢场日 {day_s}, 实际 {day}"
        assert target == target_s, f"{now_s}: 期望目标 {target_s}, 实际 {target}"
        assert wk == week, f"{now_s}: 期望 {week}, 实际 {wk}"
    print("[OK] next_snipe_day: 7 个场景全过")


# ---------------------------------------------------------------- windows 滑窗

def test_windows_normal_day():
    """常态:9-11锁死(0元格),11-12/12-13可订 → 最优=1# 11:00-13:00"""
    locked = {(f, t) for f in ("1#", "2#") for t in
              ("09:00--10:00", "10:00--11:00")}
    m = mk_matrix(locked)
    got = list(snipe.windows("09:00-12:00", m))
    first = got[0]
    assert first[0] == "1#" and hours_of(first[1]) == "11:00-13:00", \
        f"常态最优应为 1# 11:00-13:00, 实际 {first[0]} {hours_of(first[1])}"
    assert ("2#", "11:00-13:00") in [(f, hours_of(s)) for f, s, _ in got], \
        "2# 11:00-13:00 也应是候选"
    print("[OK] windows: 常态(9-11锁)→ 1# 11:00-13:00 优先")


def test_windows_earliest_start_wins():
    """最早开始优先:1# 只剩 12-13,2# 有 11-13 → 选 2# 11-13 而非 1# 12-13"""
    locked = {("1#", "09:00--10:00"), ("1#", "10:00--11:00"), ("1#", "11:00--12:00"),
              ("2#", "09:00--10:00"), ("2#", "10:00--11:00")}
    m = mk_matrix(locked)
    field, slots, _ = next(snipe.windows("09:00-12:00", m))
    assert field == "2#" and hours_of(slots) == "11:00-13:00", \
        f"应为 2# 11:00-13:00, 实际 {field} {hours_of(slots)}"
    print("[OK] windows: 最早开始优先于场地序")


def test_windows_free_slots_open():
    """若 9-10 真有窗口(取证发现):最早可订段从 9 点起;10-11锁 → 只抢 9-10"""
    locked = {("1#", "10:00--11:00"), ("2#", "10:00--11:00"),
              ("2#", "09:00--10:00")}
    m = mk_matrix(locked)
    field, slots, _ = next(snipe.windows("09:00-12:00", m))
    assert field == "1#" and hours_of(slots) == "09:00-10:00", \
        f"应为 1# 09:00-10:00, 实际 {field} {hours_of(slots)}"
    print("[OK] windows: 0元格若有窗口,最早段生效")


def test_windows_all_locked():
    m = mk_matrix({(f, t) for f in ("1#", "2#") for t in
                   [f"{h:02d}:00--{h + 1:02d}:00" for h in range(9, 14)]})
    assert list(snipe.windows("09:00-12:00", m)) == [], "全锁应无候选"
    print("[OK] windows: 全锁返回空")


# ---------------------------------------------------------------- 0元格=内部圈场
# 2026-11-02 周三实战实锤:工作日白天9-14也是0元格(15点起36元);放场首帧 is_lock=false
# 是假窗口,下单28连拒(服务端message为空),数分钟后转锁。bookable 必须排除0元格,
# 否则滑窗在必败格上锚定,耗尽时间窗(当日事故根因)。

def test_bookable_zero_price_fake_window():
    """0元格即使 is_lock=false/lock_status=0(假窗口)也不可订"""
    s = mk_slot("1#", "09:00--10:00", price="0.00", lock=False)
    assert snipe.Wesais.bookable(s) is False, "0元假窗口必须判不可订"
    assert snipe.Wesais.bookable(mk_slot("1#", "15:00--16:00")) is True
    print("[OK] bookable: 0元假窗口拒,有价格可订")


def test_windows_zero_fake_window_anchors_paid():
    """9点格是0元假窗、11点起有价 → 绝不在9点锚定,首选 11:00-13:00(当日事故场景)"""
    slots = {}
    for f in ("1#", "2#"):
        for h in range(9, 14):
            t = f"{h:02d}:00--{h + 1:02d}:00"
            fake = h <= 10  # 9-10点 = 0元假窗(未锁但0元);11点起有价可订
            slots[(f, t)] = mk_slot(f, t, price="0.00" if fake else "36.00")
    m = {"fields": ["1#", "2#"], "slots": slots}
    got = list(snipe.windows("09:00-12:00", m))
    assert got, "11点起有价,应有候选"
    first_f, first_slots, _ = got[0]
    assert hours_of(first_slots) == "11:00-13:00", \
        f"应锚定11点,实际 {first_f} {hours_of(first_slots)}"
    print("[OK] windows: 0元假窗跳过,锚定首个有价段")


def test_windows_weekday_morning_all_free_price():
    """工作日白天全0元(9-14圈场)→ 9-12 窗口内无任何候选(想抢得改15点后窗口)"""
    slots = {}
    for f in ("1#", "2#"):
        for h in range(9, 14):
            t = f"{h:02d}:00--{h + 1:02d}:00"
            slots[(f, t)] = mk_slot(f, t, price="0.00")
    m = {"fields": ["1#", "2#"], "slots": slots}
    assert list(snipe.windows("09:00-12:00", m)) == [], "全0元应无候选"
    print("[OK] windows: 工作日白天全0元 → 9-12窗口为空")


def test_zone_summary():
    """态势分桶:有价可订/0元未锁(假窗)/0元已锁/有价已占——抢场即取证"""
    slots = {}
    # 1#: 9点0元未锁(假窗) 10点0元已锁 11点有价可订;2#: 11点有价已占
    slots[("1#", "09:00--10:00")] = mk_slot("1#", "09:00--10:00", price="0.00")
    slots[("1#", "10:00--11:00")] = mk_slot("1#", "10:00--11:00", price="0.00", lock=True)
    slots[("1#", "11:00--12:00")] = mk_slot("1#", "11:00--12:00")
    taken = mk_slot("2#", "11:00--12:00")
    taken["lock_status"] = 206
    slots[("2#", "11:00--12:00")] = taken
    m = {"fields": ["1#", "2#"], "slots": slots}
    s = snipe.zone_summary("09:00-12:00", m)
    assert "有价可订1[1#11点]" in s and "0元未锁1" in s and "0元已锁1" in s \
        and "有价已占1" in s, f"分桶错误: {s}"
    print("[OK] zone_summary: 四桶计数正确")


def test_windows_field_pref():
    """指定场地偏好:只扫 2#"""
    locked = {("1#", "09:00--10:00"), ("1#", "10:00--11:00"),
              ("2#", "09:00--10:00"), ("2#", "10:00--11:00")}
    m = mk_matrix(locked)
    field, slots, _ = next(snipe.windows("09:00-12:00", m, fields=["2#"]))
    assert field == "2#", "指定 fields 只扫 2#"
    print("[OK] windows: 场地偏好生效")


# ---------------------------------------------------------------- expand_hours

def test_expand_hours():
    assert snipe.expand_hours("19:00-21:00") == ["19:00--20:00", "20:00--21:00"]
    try:
        snipe.expand_hours("19:30-21:00")
        raise AssertionError("非整点应抛 ValueError")
    except ValueError:
        pass
    print("[OK] expand_hours: 原有行为不变")


# ---------------------------------------------------------------- 下单防重(2026-12-04 评审 P1)
# 旧实现:下单超时后 with_retry 换新 request_id 再发——第一单若已成就是两单。
# 现在 place_order:读超时=待核对不再发;连接层失败才重试,且沿用同一个 request_id。

import requests  # noqa: E402
import time  # noqa: E402


class FakeClient:
    """按剧本依次响应 create_order;记录每次的 request_id"""

    def __init__(self, script):
        self.script, self.rids, self.calls = list(script), [], 0

    def create_order(self, skus, request_id=None):
        self.calls += 1
        self.rids.append(request_id)
        r = self.script.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_place_order():
    ok = {"code": 200, "data": {}}
    # 1) 读超时 = 请求已发出、可能已锁场:只发这一次,绝不重试
    c = FakeClient([requests.exceptions.ReadTimeout("rt"), ok])
    st, _ = snipe.place_order(c, ["a"])
    assert st == "unknown" and c.calls == 1, (st, c.calls)
    # 2) 连接层失败(没发出去):重试一次,两次是同一个 request_id
    c = FakeClient([requests.exceptions.ConnectTimeout("ct"), ok])
    st, _ = snipe.place_order(c, ["a"])
    assert st == "ok" and c.calls == 2 and len(set(c.rids)) == 1 and c.rids[0], (st, c.rids)
    # 3) 服务端明确拒绝:不重试,交给调用方换候选
    c = FakeClient([{"code": 500, "message": "已被预订"}])
    st, resp = snipe.place_order(c, ["a"])
    assert st == "reject" and c.calls == 1 and resp["code"] == 500, (st, c.calls)
    # 4) 两次都连不上:error(同一个 request_id)
    c = FakeClient([requests.exceptions.ConnectionError("x"),
                    requests.exceptions.ConnectionError("y")])
    st, _ = snipe.place_order(c, ["a"])
    assert st == "error" and c.calls == 2 and len(set(c.rids)) == 1, (st, c.calls)
    print("[OK] place_order: 读超时=待核对不重发;连接失败同 request_id 重试;拒绝不重试")


def test_create_order_request_id():
    """HTTP 层:create_order 透传 request_id;不传则自生成;下单表单格式不变"""
    wx = object.__new__(snipe.Wesais)
    wx.business_id, wx.stadium_id = "10001939", "13256"
    seen = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"code": 200}

    class Sess:
        def post(self, url, data=None, timeout=None):
            seen.update(url=url, data=dict(data), timeout=timeout)
            return Resp()

    wx.s = Sess()
    wx.create_order(["skuA", "skuB"], request_id="RID123")
    assert seen["data"]["request_id"] == "RID123", seen["data"]
    assert seen["data"]["sku_slice"] == "skuA:1,skuB:1", seen["data"]  # 连场格式(2026-10-29 实证)
    assert seen["url"].endswith("/shop/order/create") and seen["timeout"] == 6
    wx.post("/x")
    rid = seen["data"]["request_id"]
    assert len(rid) == 32 and all(ch in "0123456789abcdef" for ch in rid), rid
    print("[OK] create_order: request_id 透传/自生成,表单格式不变")


# ---------------------------------------------------------------- 命令行备份通道(评审 P2)
# 旧实现 cmd_snipe 启动即 NameError(snipe.expand_hours),且默认 fields=["any"] 被当字面场号。


class FakeWx(snipe.Wesais):
    """命令行/网页共用的假客户端(不打网络;test_web.py 也用)。
    状态按 token 存在 FakeWx.state[token](每次 client_of 都会新建实例,状态跟 token 走):
      orders        [(skus, request_id)]
      script        每次下单的剧本:异常或响应;空=成功
      released      目标日是否已在放场列表(False=还没放)
      release_after date_list 被调到第几次起算放场(模拟"轮询几轮后放场")
      alive         False=date_list 报 40101(token 失效)
      on_order      下单前的钩子(模拟"下单途中点了停止"等),参数是假客户端
      on_date       date_list 取到结果后的钩子(模拟"探测途中换了 token"),参数是假客户端
    类属性 FakeWx.now:server_time() 的返回值(None=真实时间),用来摆"服务器时间"。
    目标日已在放场列表 → 跳过等待直接匹配;9-11 锁死、11-13 可订 → 首选 1# 11:00-13:00。"""
    date = "2099-01-03"
    state = {}
    now = None
    matrix_fn = None  # 自定义矩阵函数 date → matrix(默认:9-10 锁、11-13 可订)
    DEFAULT = {"orders": [], "script": [], "n_matrix": 0, "n_date": 0, "alive": True,
               "released": True, "release_after": None, "on_order": None, "on_date": None}

    def __init__(self, cfg=None, token=""):
        self.token = (cfg or {}).get("token") or token
        self.st = self.state.setdefault(self.token, copy.deepcopy(self.DEFAULT))

    @classmethod
    def reset(cls):
        cls.state.clear()
        cls.now = None
        cls.matrix_fn = None

    @classmethod
    def prep(cls, token, **kw):
        """开抢前预置某 token 的状态(剧本/钩子)"""
        st = cls.state.setdefault(token, copy.deepcopy(cls.DEFAULT))
        st.update(kw)
        return st

    def server_time(self):
        return FakeWx.now if FakeWx.now is not None else time.time()

    def date_list(self):
        self.st["n_date"] += 1
        if not self.st["alive"]:
            raise RuntimeError("getDateList 失败: 请重新登陆 (code=40101)")
        n = self.st["n_date"]
        released = self.st["released"] or (
            self.st["release_after"] is not None and n >= self.st["release_after"])
        if self.st["on_date"]:
            self.st["on_date"](self)
        return [self.date] if released else []

    def matrix(self, date):
        self.st["n_matrix"] += 1
        if FakeWx.matrix_fn:
            return FakeWx.matrix_fn(date)
        locked = {(f, t) for f in ("1#", "2#") for t in ("09:00--10:00", "10:00--11:00")}
        return mk_matrix(locked)

    def create_order(self, skus, request_id=None):
        self.st["orders"].append((tuple(skus), request_id))
        if self.st["on_order"]:
            self.st["on_order"](self)
        if self.st["script"]:
            r = self.st["script"].pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return {"code": 200, "data": {"list": {
            "order": {"order_no": f"T{len(self.st['orders'])}", "pay_price": "36.00"},
            "item": [{"sku_info": "多功能馆羽毛球--1#", "pay_price": "36.00"}]}}}


CLI_CFG = {"token": "t", "venue": {"business_id": "1", "stadium_id": "2", "ground_id": "3"},
           "snipe": {"publish_hour": 9},
           "mission": {"date": FakeWx.date,
                       "wants": [{"hours": "09:00-12:00", "fields": ["any"]}]}}


def _with_fake(fn):
    """把 snipe.Wesais 换成 FakeWx、静音响铃、吞掉命令行输出,跑 fn()。
    返回 (token='t' 的状态, 成功宣告列表, 被吞掉的输出)"""
    import contextlib, io
    saved = snipe.Wesais, snipe.announce_success
    announced, buf = [], io.StringIO()
    FakeWx.reset()
    snipe.Wesais = FakeWx
    snipe.announce_success = lambda *a: announced.append(a)
    try:
        with contextlib.redirect_stdout(buf):
            fn()
    finally:
        snipe.Wesais, snipe.announce_success = saved
    return FakeWx.state["t"], announced, buf.getvalue()


def test_cmd_snipe_runs_and_orders():
    def run():
        snipe.cmd_snipe(dict(CLI_CFG, mission=dict(CLI_CFG["mission"])))  # 旧代码在这行 NameError
    st, announced, _ = _with_fake(run)
    assert announced, "应宣告成功"
    assert [o[0] for o in st["orders"]] == [("S-1#-11:00--12:00", "S-1#-12:00--13:00")], \
        f"默认 any 应抢到 1# 11:00-13:00,实际 {st['orders']}"
    assert st["orders"][0][1], "下单应带 request_id"
    print("[OK] cmd_snipe: 命令行通道跑通,默认 any 不再被当字面场号(1# 11:00-13:00)")


def test_cmd_snipe_ignores_stale_mission_date():
    """config.json 里上次网页版留下的 mission.date 过期了 → 忽略,走自动推导"""
    def run():
        cfg = dict(CLI_CFG, mission={"date": "2020-01-01",
                                     "wants": [{"hours": "09:00-12:00", "fields": ["any"]}]})
        saved = snipe.next_snipe_day
        snipe.next_snipe_day = lambda now=None: (None, FakeWx.date, "周六")
        try:
            snipe.cmd_snipe(cfg)
        finally:
            snipe.next_snipe_day = saved
    st, announced, _ = _with_fake(run)
    assert announced and st["orders"], "过期 mission.date 不该导致失败"
    print("[OK] cmd_snipe: 过期 mission.date 自动忽略")


def test_cmd_snipe_timeout_stops():
    """命令行下单读超时:不再换候选硬试,直接停下提示去小程序核对"""
    def run():
        FakeWx.prep("t", script=[requests.exceptions.ReadTimeout("rt"), {"code": 200}])
        try:
            snipe.cmd_snipe(dict(CLI_CFG, mission=dict(CLI_CFG["mission"])))
            raise AssertionError("读超时应当 sys.exit")
        except SystemExit:
            pass
    st, _, out = _with_fake(run)
    assert "待支付" in out, out[-300:]
    assert len(st["orders"]) == 1, "读超时后不该再下单"
    print("[OK] cmd_snipe: 读超时 → 停下提示核对,不再重发")


def test_cmd_check_without_mission():
    """config.json 没有 mission(或只有过期日期)时 check 不该 KeyError"""
    def run():
        snipe.cmd_check({"token": "t"})  # 旧代码:KeyError: 'mission'
    _with_fake(run)
    print("[OK] cmd_check: 缺 mission 不崩")


# ---------------------------------------------------------------- 取证(放场前后的矩阵 = 证据)


def weekend_matrix(extra_open=()):
    """周末常态:9-11 全是 0 元已锁(内部圈场),11-13 有价可订;extra_open 里的格子额外放开"""
    slots = {}
    for f in ("1#", "2#"):
        for h in range(9, 13):
            t = f"{h:02d}:00--{h + 1:02d}:00"
            if h <= 10:
                slots[(f, t)] = mk_slot(f, t, price="0.00", lock=True)
            else:
                slots[(f, t)] = mk_slot(f, t)
    for f, t in extra_open:
        slots[(f, t)] = mk_slot(f, t)
    return {"fields": ["1#", "2#"], "slots": slots}


def _report_rows(text):
    return [l for l in text.splitlines()
            if l.startswith("| ") and not l.startswith("| 服务器时间")]


def test_evidence_cells_and_summary():
    """格子记接口原始字段;四桶小计与 0 元假窗口分桶正确"""
    cells = snipe.matrix_cells(weekend_matrix())
    assert cells["1#|09:00--10:00"] == {"p": "0.00", "lock": True, "st": 206,
                                        "overdue": False, "ok": False}, cells["1#|09:00--10:00"]
    assert cells["2#|11:00--12:00"]["ok"] is True and cells["2#|11:00--12:00"]["p"] == "36.00"
    summ = snipe.summarize(cells, "09:00-12:00")
    assert list(summ) == ["09:00", "10:00", "11:00", "12:00"], list(summ)
    assert summ["09:00"] == {"paid_open": 0, "paid_taken": 0, "free_locked": 2, "free_open": 0}, summ["09:00"]
    assert summ["11:00"]["paid_open"] == 2 and summ["12:00"]["paid_open"] == 2, summ
    m = weekend_matrix()
    m["slots"][("1#", "09:00--10:00")].update(is_lock=False, lock_status=0)  # 0 元假窗口
    assert snipe.summarize(snipe.matrix_cells(m), "09:00-12:00")["09:00"]["free_open"] == 1
    print("[OK] 取证:格子记原始字段(price/is_lock/lock_status),四桶分桶正确")


def test_first_frame_and_report():
    """首帧落盘带原始字段/服务器时间/四桶;报告的表和结论只由数据推出,密集相同帧并成一行"""
    import tempfile
    out = Path(tempfile.mkdtemp(prefix="court-booking-evidence-"))
    paths = snipe.evidence_paths(out, FakeWx.date)
    trig = datetime.strptime(FakeWx.date, "%Y-%m-%d").timestamp()
    c0 = snipe.matrix_cells(weekend_matrix())
    snipe.write_first_frame(paths["first"], FakeWx.date, "09:00-12:00", {"business_id": "1"}, c0,
                            trig + 0.4, 0.4, {"probe": 3, "seconds": 0.9}, 0.012)
    first = json.loads(paths["first"].read_text(encoding="utf-8"))
    assert first["summary"]["10:00"]["free_locked"] == 2 and first["summary"]["11:00"]["paid_open"] == 2
    assert first["release"] == {"probe": 3, "seconds": 0.9} and first["time"].endswith("00:00.400"), first
    assert first["slots"]["1#|09:00--10:00"]["lock"] is True and first["clock_offset_s"] == 0.012
    # 时间线:首帧 → (两条和首帧相同的密集观察帧,应被并掉) → 1 分钟后 11 点段被订光 → 30 分钟后定点快照
    later = weekend_matrix()
    for f in ("1#", "2#"):
        for t in ("11:00--12:00", "12:00--13:00"):
            later["slots"][(f, t)]["lock_status"] = 206
    c2 = snipe.matrix_cells(later)
    for tag, el, cells in (("first", 0.4, c0), ("observe", 1.0, c0), ("observe", 1.5, c0),
                           ("round", 61.0, c2), ("post", 1800.0, c2)):
        snipe.append_jsonl(paths["timeline"],
                           snipe.timeline_entry(cells, "09:00-12:00", trig + el, el, tag))
    venue = {"business_id": "1", "stadium_id": "2", "ground_id": "3"}
    rp = snipe.write_report(paths["report"], FakeWx.date, "09:00-12:00", venue,
                            snipe.read_jsonl(paths["timeline"]), {"probe": 3, "seconds": 0.9})
    text = rp.read_text(encoding="utf-8")
    rows = _report_rows(text)
    assert len(rows) == 3, rows  # 首帧 / 变化 / 定点快照;两条相同的密集帧不占行
    assert text.count("点段共 2 格:首帧全部是 0 元(已锁 2、未锁 0)") == 2, text  # 09 点、10 点各一条
    assert "仍有 2 格是 0 元,有价可订 0 格" in text and "放场后 30.0 分钟" in text, text
    assert text.count("首帧有价可订 2 格") == 2 and text.count("1.0 分钟)全部被订走") == 2, text
    assert "stadium_id=2" in text and "第 3 次探测" in text
    assert "注意:首帧是放场后" not in text  # 首帧 0.4 秒 = 准时,不该有"晚了"的提示
    late = snipe.write_report(out / "late.md", FakeWx.date, "09:00-12:00", venue,
                              [snipe.timeline_entry(c0, "09:00-12:00", trig + 186.5, 186.5, "first")],
                              {"probe": 1, "seconds": 0.1})
    late_text = late.read_text(encoding="utf-8")
    assert "**注意:首帧是放场后 3.1 分钟才拍到的,不是放场瞬间**" in late_text, late_text[:700]
    assert "## 各场地状态(首帧 " in text and "## 各场地状态(最后一次快照 " in text, text
    last = text[text.index("## 各场地状态(最后一次快照"):]  # 最后一帧:2# 的 11-13 被订走
    assert re.search(r"^\s+2#\s+锁\s+锁\s+占\s+占", last, re.M), last[:300]
    print("[OK] 首帧/时间线/报告:原始字段齐全,结论只由数据推出")


def test_court_grid():
    """逐场状态表:每块场地一行、每个整点一列,单字状态;场地按号数排,缺格记 ·"""
    lines = snipe.court_grid(snipe.matrix_cells(weekend_matrix()), "09:00-12:00").splitlines()
    assert lines[0].split()[:4] == ["09", "10", "11", "12"] and "锁=0元已锁" in lines[0], lines[0]
    assert lines[1].split() == ["1#", "锁", "锁", "可", "可"], lines[1]
    assert lines[2].split() == ["2#", "锁", "锁", "可", "可"], lines[2]
    m = weekend_matrix()
    m["slots"][("2#", "11:00--12:00")]["lock_status"] = 206          # 被订走 → 占
    m["slots"][("1#", "09:00--10:00")].update(is_lock=False, lock_status=0)  # 假窗口 → 假
    del m["slots"][("1#", "12:00--13:00")]                             # 缺格 → ·
    m["fields"].append("10#")
    m["slots"][("10#", "09:00--10:00")] = mk_slot("10#", "09:00--10:00", price="0.00", lock=True)
    lines = snipe.court_grid(snipe.matrix_cells(m), "09:00-12:00").splitlines()
    assert lines[1].split() == ["1#", "假", "锁", "可", "·"], lines[1]
    assert lines[2].split() == ["2#", "锁", "锁", "占", "可"], lines[2]
    assert lines[3].split() == ["10#", "锁", "·", "·", "·"], lines[3]
    print("[OK] 逐场状态表:锁/假/可/占/·,场地按号数排")


def test_keep_awake():
    """阻止系统睡眠:Windows 上开 = ES_CONTINUOUS|ES_SYSTEM_REQUIRED(0x80000001),关 = 0x80000000"""
    if sys.platform != "win32":
        print("[跳过] keep_awake: 非 Windows")
        return
    import ctypes
    calls = []
    orig = ctypes.windll.kernel32.SetThreadExecutionState
    ctypes.windll.kernel32.SetThreadExecutionState = lambda flags: calls.append(flags) or 0
    try:
        snipe.keep_awake(True)
        snipe.keep_awake(False)
    finally:
        ctypes.windll.kernel32.SetThreadExecutionState = orig
    assert calls == [0x80000001, 0x80000000], calls
    print("[OK] keep_awake: 开/关的标志位正确(测试里不打真 API)")


class FakeClock:
    """可拨的钟:sleep 直接推进,不真等"""

    def __init__(self, start):
        self.t = float(start)

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def test_observe_records_evidence():
    """取证观察跑通(此前只在真实放场时跑过、没成功过):等到放场 → 密集快照 → 结论 + 报告"""
    import tempfile
    pub = datetime.strptime(FakeWx.date, "%Y-%m-%d") - timedelta(days=2)
    trig = pub.replace(hour=9).timestamp()
    clock = FakeClock(trig - 30)  # 服务器时间 08:59:30
    FakeWx.reset()
    FakeWx.now = trig - 30
    FakeWx.prep("t", released=False, release_after=3)
    calls = {"n": 0}

    def weekend_then_taken(date):
        calls["n"] += 1
        m = weekend_matrix()
        if calls["n"] > 100:  # 放场后约 1 分钟起,11-13 的有价格全部被订走
            for f in ("1#", "2#"):
                for t in ("11:00--12:00", "12:00--13:00"):
                    m["slots"][(f, t)]["lock_status"] = 206
        return m

    FakeWx.matrix_fn = weekend_then_taken
    saved = snipe.Wesais, snipe.announce_success
    snipe.Wesais = FakeWx
    out = Path(tempfile.mkdtemp(prefix="court-booking-observe-"))
    logs = []
    try:
        concl = snipe.observe({"token": "t", "venue": {"business_id": "1"}, "snipe": {"publish_hour": 9}},
                              FakeWx.date, out_dir=out, after_seconds=120, log=logs.append,
                              clock=clock.now, sleep=clock.sleep)
    finally:
        snipe.Wesais, snipe.announce_success = saved
        FakeWx.reset()
    assert concl["verdict"].startswith("放场即锁"), concl
    assert concl["morning_slots"] == 4 and concl["morning_ever_bookable"] == 0, concl
    assert concl["eleven_left_after"] == 0 and concl["probe"]["probe"] == 2, concl
    lines = [json.loads(x) for x in
             (out / f"{FakeWx.date}-observe.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [x["kind"] for x in lines]
    assert kinds[0] == "start" and kinds[1] == "full" and kinds[-1] == "summary" and "diff" in kinds, kinds[:4]
    assert lines[1]["slots" if "slots" in lines[1] else "cells"]["1#|09:00--10:00"]["lock"] is True
    diff = next(x for x in lines if x["kind"] == "diff")
    assert "2#|11:00--12:00" in diff["changes"] and diff["summary"]["11:00"]["paid_taken"] == 2, diff
    report = (out / f"{FakeWx.date}-report.md").read_text(encoding="utf-8")
    assert report.count("首帧全部是 0 元(已锁 2、未锁 0)") == 2, report
    assert report.count("全部被订走") == 2, report  # 11 点、12 点两个点段
    assert "## 各场地状态(最后一次快照 " in report, report  # 观察记录最后一条带全部格子
    assert any("人读报告" in x for x in logs), logs[-3:]
    print("[OK] 取证观察:等到放场→密集快照→结论'放场即锁'+人读报告")


if __name__ == "__main__":
    test_next_snipe_day()
    test_windows_normal_day()
    test_windows_earliest_start_wins()
    test_windows_free_slots_open()
    test_windows_all_locked()
    test_windows_field_pref()
    test_bookable_zero_price_fake_window()
    test_windows_zero_fake_window_anchors_paid()
    test_windows_weekday_morning_all_free_price()
    test_zone_summary()
    test_expand_hours()
    test_place_order()
    test_create_order_request_id()
    test_cmd_snipe_runs_and_orders()
    test_cmd_snipe_ignores_stale_mission_date()
    test_cmd_snipe_timeout_stops()
    test_cmd_check_without_mission()
    test_evidence_cells_and_summary()
    test_court_grid()
    test_keep_awake()
    test_first_frame_and_report()
    test_observe_records_evidence()
    print("\n全部通过 ✓")

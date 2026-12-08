"""snipe.py 纯函数单测:python test_snipe.py(无需pytest)

锁住的三个关键行为:
  next_snipe_day  周四/周五才有周末场可抢;错过当天9点顺延到下一个放场日
  windows         滑窗匹配:最早开始优先、场地按序、同起点长段优先、尾段可延1小时
  expand_hours    整点区间解析(原有)
"""
import copy
import sys
from datetime import datetime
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
    DEFAULT = {"orders": [], "script": [], "n_matrix": 0, "n_date": 0, "alive": True,
               "released": True, "release_after": None, "on_order": None, "on_date": None}

    def __init__(self, cfg=None, token=""):
        self.token = (cfg or {}).get("token") or token
        self.st = self.state.setdefault(self.token, copy.deepcopy(self.DEFAULT))

    @classmethod
    def reset(cls):
        cls.state.clear()
        cls.now = None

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
    print("\n全部通过 ✓")

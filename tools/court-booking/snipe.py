"""球场秒抢 —— 微赛(wesais)场馆预订自动下单工具(个人自用)。

接口三件套(由 Fiddler 抓包逆向,见 README):
  /field/wxFieldBuyPlan/getDateList   探测放场:每天9点发布 今天+2天 的日期
  /field/wxFieldBuyPlan/getList       场地矩阵:12场 x 13槽,含 sku/价格/is_lock
  /shop/order/create                  下单(锁场约6分钟,超时不付自动取消)

用法:
  python snipe.py check                        体检:验token/对服务器时间/打印场地矩阵
  python snipe.py snipe                        正式抢:等到9点放场自动轮询下单
  python snipe.py test-order 2026-10-30 15 2   试验下单:指定日期/起始时/小时数(不付款,6分钟自动取消)
"""
import json
import re
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows控制台中文/符号防乱码

TOOL_DIR = Path(__file__).resolve().parent
API = "https://api.wesais.com"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/144.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) "
      "NetType/WIFI MiniProgramEnv/Windows WindowsWechat/WMPF "
      "WindowsWechat(0x63090a13) UnifiedPCWindowsWechat(0xf2541f0d) "
      "XWEB/25799 miniProgram/wxd1be887d68ac1b15")


def keep_awake(on: bool = True) -> None:
    """干活期间阻止系统自动睡眠(不点亮屏幕)。ES_CONTINUOUS 在调用线程存活期间一直有效,
    线程结束自动失效。2026-12-09 教训:电源计划"接通电源 5 分钟不动就进入待机",8:52 电脑睡着了,
    9:00 放场那刻没人盯,首帧晚了 186 秒。非 Windows 上是空操作。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000001 if on else 0))
    except Exception:
        pass


# ---------------------------------------------------------------- 客户端

class Wesais:
    def __init__(self, cfg):
        venue = cfg["venue"]
        self.business_id = str(venue["business_id"])
        self.stadium_id = str(venue["stadium_id"])
        self.ground_id = str(venue["ground_id"])
        self.s = requests.Session()
        self.s.trust_env = False  # 直连,不走系统代理(开着Fiddler/VPN时也不受影响)
        self.s.headers.update({
            "Authorization": cfg["token"],
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded",
            "AuthRouter": "",
            "Origin": "https://xcx.wesais.com",
            "Referer": "https://xcx.wesais.com/",
        })

    def post(self, path, timeout=10, request_id=None, **params):
        params.setdefault("business_id", self.business_id)
        params.setdefault("stadium_id", self.stadium_id)
        params["request_id"] = request_id or uuid.uuid4().hex  # 下单重试复用同一个(见 place_order)
        r = self.s.post(API + path, data={k: str(v) for k, v in params.items()},
                        timeout=timeout)
        r.raise_for_status()
        return r.json()

    # ---- 各业务接口 ----

    def server_time(self):
        """服务器时间(epoch秒) —— 用于对表,不依赖本机时钟。"""
        d = self.post("/field/businessBase/getNowTimeStamp")["data"]
        for v in d.values():
            if isinstance(v, (int, float)) and v > 1_600_000_000:
                return float(v)
        raise RuntimeError(f"getNowTimeStamp 响应不认识: {d}")

    def date_list(self):
        d = self.post("/field/wxFieldBuyPlan/getDateList")
        if d.get("code") != 200:
            raise RuntimeError(f"getDateList 失败: {d.get('message')} (code={d.get('code')})")
        return [x["date"] for x in d["data"]["list"]]

    def matrix(self, date):
        """场地矩阵 → {'fields': ['1#',...], 'slots': {(field, time_str): slot}}"""
        d = self.post("/field/wxFieldBuyPlan/getList", ground_id=self.ground_id,
                      time_date=date)
        if d.get("code") != 200:
            raise RuntimeError(f"getList 失败: {d.get('message')} (code={d.get('code')})")
        data = d["data"]
        fields = [f["name"] for f in data["fieldStr"]]
        slots = {}
        for g in data["skuList"]:
            for row in g:
                for slot in row:
                    # sku_name 形如 "多功能馆羽毛球--3#"
                    name = slot["sku_name"].rsplit("--", 1)[-1]
                    slots[(name, slot["time_str"])] = slot
        return {"fields": fields, "slots": slots}

    def create_order(self, skus, request_id=None):
        """下单。skus: sku字符串列表(连续多时段同场)。成功返回订单dict。
        request_id 由 place_order 传入:重试沿用同一个,防重复下单。"""
        d = self.post("/shop/order/create", timeout=6, request_id=request_id,
                      sys_id=13,
                      sku_slice=",".join(f"{sku}:1" for sku in skus),
                      business_type=1301,
                      order_from=2,
                      handle_info='{"date_str":""}',
                      sales_id=0)
        return d

    # ---- 判定辅助 ----

    @staticmethod
    def bookable(slot):
        # price=="0.00"=内部圈场格(周末9-11/工作日白天9-14):放场首帧is_lock常为false的假窗口,
        # 下单必被拒(2026-11-02周三28连拒实锤,服务端message为空),几分钟后转锁——一律不可订
        return (slot["price"] != "0.00"
                and not slot["is_lock"] and slot["lock_status"] == 0
                and not slot["is_overdue"])


# ---------------------------------------------------------------- 目标匹配

def expand_hours(hours):
    """'19:00-21:00' → ['19:00--20:00', '20:00--21:00'](整点小时槽)"""
    a, b = hours.split("-")
    (ha, ma), (hb, mb) = a.split(":"), b.split(":")
    if ma != "00" or mb != "00" or not (0 <= int(ha) < int(hb) <= 24):
        raise ValueError(f"hours 只支持整点递增区间,如 19:00-21:00 : {hours}")
    return [f"{h:02d}:00--{h + 1:02d}:00" for h in range(int(ha), int(hb))]


def want_fields(want):
    """配置里的场地偏好 → windows(fields=...) 参数:去掉 "any"(=不限定),空则 None。
    直接把 ["any"] 传给 windows 会被当成字面场号,一个候选都出不来(2026-12-04 评审 P2)。"""
    fs = [f for f in (want.get("fields") or []) if f and f != "any"]
    return fs or None


def candidates(want, matrix):
    """按偏好顺序产出 (场地, [槽位...]) 生成器,只产出全部槽可订的。"""
    fields = want.get("fields") or ["any"]
    if "any" in fields:
        pool = [f for f in fields if f != "any"] + matrix["fields"]  # 指定场优先,any兜底
    else:
        pool = fields
    unknown = [f for f in pool if f != "any" and f not in matrix["fields"]]
    if unknown:
        print(f"  [warn] 配置里的场地 {unknown} 不在场地列表 {matrix['fields']},已忽略")
    pool = [f for f in dict.fromkeys(pool) if f in matrix["fields"]]
    for field in pool:
        slots = [matrix["slots"].get((field, t)) for t in expand_hours(want["hours"])]
        if all(s is not None and Wesais.bookable(s) for s in slots):
            yield field, slots


def match_all(wants, matrix):
    for want in wants:
        for field, slots in candidates(want, matrix):
            yield want, field, slots


def zone_summary(hours, matrix):
    """目标时段态势一览(抢场即取证):每轮矩阵对窗口内格子分桶计数。
    有价可订=真机会;0元未锁=假窗口(下单必拒,2026-11-02实锤);0元已锁=圈场终态;
    有价已占=放出但被人订走。返回一行摘要,web 盲抢循环里"变化才打"即成时间线。"""
    opens, free_open, free_lock, taken = [], 0, 0, 0
    for f in matrix["fields"]:
        for t in expand_hours(hours):
            s = matrix["slots"].get((f, t))
            if s is None:
                continue
            if s["price"] == "0.00":
                if s["is_lock"] or s["lock_status"]:
                    free_lock += 1
                else:
                    free_open += 1
            elif Wesais.bookable(s):
                opens.append(f"{f}{t[:2]}点")
            else:
                taken += 1
    head = (f"有价可订{len(opens)}"
            f"[{','.join(opens[:6])}{'…' if len(opens) > 6 else ''}] "
            f"0元未锁{free_open} 0元已锁{free_lock} 有价已占{taken}")
    return head


# ---------------------------------------------------------------- 取证(放场前后的矩阵 = 证据)
# 周末 9-11 若是"0 元 + 已锁",谁都订不了——这要拿得出去反馈。证据三件套都落 evidence/:
#   <日期>-first-matrix.json  放场后第一份矩阵(接口原始字段)
#   <日期>-timeline.jsonl     之后每次态势变化 + 结束后定点快照
#   <日期>-report.md          给人看的报告(每次有新快照重写)
# 格子状态记接口原始字段(price/is_lock/lock_status/is_overdue),ok 只是本工具的判定;
# 时间一律用服务器时钟。纯函数、无网络:网页版、命令行、取证观察共用。

BUCKET_NAMES = (("paid_open", "有价可订"), ("paid_taken", "有价已占"),
                ("free_locked", "0元已锁"), ("free_open", "0元未锁"))


def matrix_cells(matrix):
    """矩阵 → {"1#|09:00--10:00": {"p", "lock", "st", "overdue", "ok"}}"""
    return {f"{f}|{t}": {"p": s["price"], "lock": bool(s["is_lock"]),
                        "st": s["lock_status"], "overdue": bool(s["is_overdue"]),
                        "ok": Wesais.bookable(s)}
            for (f, t), s in matrix["slots"].items()}


def hours_of_range(hours):
    """"09:00-12:00" → ["09:00", "10:00", "11:00", "12:00"](含滑窗可延的尾段那一小时)"""
    a, b = hours.split("-")
    return [f"{h:02d}:00" for h in range(int(a[:2]), int(b[:2]) + 1)]


def bucket_counts(cells, hour):
    """某个整点小时段、全部场地的四桶计数(与 zone_summary 同口径)"""
    c = dict.fromkeys((k for k, _ in BUCKET_NAMES), 0)
    for key, v in cells.items():
        if key.split("|", 1)[1][:5] != hour:
            continue
        if v["p"] == "0.00":
            c["free_locked" if (v["lock"] or v["st"]) else "free_open"] += 1
        elif v["ok"]:
            c["paid_open"] += 1
        else:
            c["paid_taken"] += 1
    return c


def summarize(cells, hours):
    """各小时段四桶计数 {"09:00": {...}, ...}——报告的每一行就是它"""
    return {h: bucket_counts(cells, h) for h in hours_of_range(hours)}


def cell_symbol(v):
    """一个格子的单字状态:锁=0元已锁 假=0元未锁 可=有价可订 占=有价已占"""
    if v["p"] == "0.00":
        return "锁" if (v["lock"] or v["st"]) else "假"
    return "可" if v["ok"] else "占"


def court_grid(cells, hours):
    """各场地 × 各整点小时段的单字状态表(多行文本)。证据报告和日志都用它——
    "每块场地是什么状态"一眼看得出来,不用翻 JSON。"""
    hs = hours_of_range(hours)
    grid = {}
    for key, v in cells.items():
        c, t = key.split("|", 1)
        grid[(c, t[:5])] = cell_symbol(v)

    def court_key(c):
        num = re.sub(r"\D", "", c)
        return (int(num) if num else 0, c)

    lines = ["      " + " ".join(h[:2] for h in hs)
             + "   锁=0元已锁 假=0元未锁 可=有价可订 占=有价已占 ·=无此格"]
    for c in sorted({c for c, _ in grid}, key=court_key):
        lines.append(f"{c:>5} " + " ".join(f" {grid.get((c, h), '·')} " for h in hs))
    return "\n".join(lines)


def fmt_server_time(ts):
    """服务器时间戳 → "2026-12-10 09:00:00.439\""""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def fmt_elapsed(el):
    if el is None:
        return "—"
    return f"{el:.1f} 秒" if el < 60 else f"{el / 60:.1f} 分钟"


def timeline_entry(cells, hours, ts, el=None, tag="round"):
    """时间线的一条:服务器时间、距放场秒数、四桶小计、全部格子的原始状态"""
    return {"ts": round(ts, 3), "time": fmt_server_time(ts), "tag": tag,
            "el": None if el is None else round(el, 1),
            "summary": summarize(cells, hours), "cells": cells}


def evidence_paths(directory, date):
    d = Path(directory)
    return {"first": d / f"{date}-first-matrix.json",
            "timeline": d / f"{date}-timeline.jsonl",
            "report": d / f"{date}-report.md"}


def append_jsonl(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def read_jsonl(path):
    path = Path(path)
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def write_first_frame(path, date, hours, venue, cells, ts, el=None, release=None,
                      clock_offset=0.0):
    """放场后第一份矩阵落盘:原始字段 + 服务器时间 + 四桶小计。返回路径。"""
    rec = {"date": date, "kind": "first-matrix", "ts": round(ts, 3),
           "time": fmt_server_time(ts), "clock_offset_s": round(clock_offset, 3),
           "hours": hours, "venue": dict(venue or {}), "release": release,
           "el": None if el is None else round(el, 1),
           "summary": summarize(cells, hours), "slots": cells}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def write_report(path, date, hours, venue, entries, release=None):
    """时间线 → 给人看的 Markdown 报告,每次有新快照重写。
    entries = timeline_entry 列表(取证观察传不带 cells 的也行,只要有 summary)。"""
    entries = [e for e in entries if e.get("summary")]
    if not entries:
        return None
    hs = hours_of_range(hours)
    venue = venue or {}
    lines = [
        f"# 球场放场取证 · {date}", "",
        f"- 场馆:微赛 wesais,business_id={venue.get('business_id')} "
        f"stadium_id={venue.get('stadium_id')} ground_id={venue.get('ground_id')}",
        f"- 关注时段:{hours}(按整点格统计,一格 = 一块场地的一小时)",
        "- 时间为服务器时钟(接口 getNowTimeStamp 校准);格子状态取自接口"
        " /field/wxFieldBuyPlan/getList 的原始字段(price / is_lock / lock_status / is_overdue)",
        "- 四桶:有价可订 = 有价格且可订;有价已占 = 有价格但已被订或锁;"
        "0元已锁 / 0元未锁 = 价格 0.00 的格子(有价格与否是接口返回的,不是本工具判断的)",
    ]
    if release:
        lines.append(f"- 放场探测:开轮后第 {release.get('probe')} 次探测发现目标日进入可订日期列表,"
                     f"距开轮 {release.get('seconds')} 秒")
    first_el = entries[0].get("el")
    if first_el is not None and first_el > 30:
        lines.append(f"- **注意:首帧是放场后 {fmt_elapsed(first_el)}才拍到的,不是放场瞬间**;"
                     f"放场后头 {fmt_elapsed(first_el)}没有数据(通常是电脑中途睡眠或开抢晚了,见日志)"
                     f"——本报告只能说明从 {entries[0]['time'][11:19]} 起的状态")
    # 表格只列"有信息量"的行:首帧、每次变化、定点快照、最后一帧;密集观察里连续相同的帧并成一行
    rows = []
    for i, e in enumerate(entries):
        dense = e.get("tag") in ("round", "observe")
        same_as_prev = i > 0 and entries[i - 1]["summary"] == e["summary"]
        if dense and same_as_prev and i != len(entries) - 1:
            continue
        rows.append(e)
    lines += ["", "| 服务器时间 | 距放场 | " + " | ".join(f"{h} 点段" for h in hs) + " |",
              "|---|---|" + "---|" * len(hs)]
    for e in rows:
        row = ["、".join(f"{name} {e['summary'].get(h, {}).get(k, 0)}" for k, name in BUCKET_NAMES)
               for h in hs]
        lines.append(f"| {e['time'][11:23]} | {fmt_elapsed(e.get('el'))} | " + " | ".join(row) + " |")
    first, last = entries[0], entries[-1]
    for title, e in (("首帧", first), ("最后一次快照", last)):
        if e.get("cells"):
            lines += ["", f"## 各场地状态({title} {e['time']})", "", "```text",
                      court_grid(e["cells"], hours), "```"]
    lines += ["", "## 结论(只由上表推出)", ""]
    for h in hs:
        c0 = first["summary"].get(h, {})
        total = sum(c0.values())
        if not total:
            continue
        c1 = last["summary"].get(h, {})
        free0 = c0["free_locked"] + c0["free_open"]
        if free0 == total:
            lines.append(
                f"- {h} 点段共 {total} 格:首帧全部是 0 元(已锁 {c0['free_locked']}、未锁 {c0['free_open']});"
                f"到 {last['time'][11:19]}(放场后 {fmt_elapsed(last.get('el'))})仍有 "
                f"{c1['free_locked'] + c1['free_open']} 格是 0 元,有价可订 {c1['paid_open']} 格。")
        elif c0["paid_open"]:
            gone = next((e for e in entries[1:] if not e["summary"].get(h, {}).get("paid_open")), None)
            if gone:
                lines.append(f"- {h} 点段:首帧有价可订 {c0['paid_open']} 格,"
                             f"到 {gone['time'][11:19]}(放场后 {fmt_elapsed(gone.get('el'))})全部被订走。")
            else:
                lines.append(f"- {h} 点段:首帧有价可订 {c0['paid_open']} 格,"
                             f"到 {last['time'][11:19]} 仍有 {c1['paid_open']} 格可订。")
    lines += [
        "",
        f"原始数据:同目录 {date}-first-matrix.json(首帧全部格子)、{date}-timeline.jsonl(逐次快照)。",
        "本工具不对 0 元格下单。0 元格能否下单:2026-11-02 实测同一请求对有价格格下单成功、"
        "对 0 元格连续被拒,见当天 logs/snipe-20261102.log。",
    ]
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- 盲抢(周末场)

WEEKS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def next_snipe_day(now=None):
    """最近的"有周末场可抢"的放场日:该日+2 是周六/周日且该日 9 点未过。
    周四 9 点放周六、周五 9 点放周日;错过当天 9 点自动顺延到下一个放场日。
    返回 (snipe_day: datetime, target_date: str, 周几),无(8天内无)返回 (None, None, None)。"""
    now = now or datetime.now()
    for i in range(8):
        d = (now + timedelta(days=i)).replace(hour=9, minute=0, second=0, microsecond=0)
        t = d + timedelta(days=2)
        if t.weekday() >= 5 and now < d:
            return d, t.strftime("%Y-%m-%d"), WEEKS[t.weekday()]
    return None, None, None


def windows(hours, matrix, fields=None):
    """盲抢滑窗:在 hours 区间内按 (最早开始 → 场地序 → 同起点长段优先) 产出
    所有"整段全部可订"的连续段,区间尾段可向后延 1 小时(9-12 实际可中 11-13)。
    常态下 9-11 是 0 元锁格,首个命中即 11:00-13:00;若取证发现 9-11 有窗口,
    同一逻辑天然会抢到最早段。yield (field, slots, "11:00-13:00")。"""
    a, b = hours.split("-")
    ha, hb = int(a[:2]), int(b[:2])
    lo, hi = ha, min(hb + 1, 22)
    pool = fields or matrix["fields"]
    for s in range(lo, hi):
        for field in pool:
            for e in range(hi, s, -1):
                ts = [f"{h:02d}:00--{h + 1:02d}:00" for h in range(s, e)]
                slots = [matrix["slots"].get((field, t)) for t in ts]
                if all(x is not None and Wesais.bookable(x) for x in slots):
                    yield field, slots, f"{s:02d}:00-{e:02d}:00"


def with_retry(fn, tries=3, delay=0.4, what="请求"):
    """网络层异常重试(code!=200 的业务失败不适用)。"""
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as ex:
            last = ex
            if i < tries - 1:
                time.sleep(delay)
    raise RuntimeError(f"{what}连续{tries}次失败: {last}")


def place_order(client, skus):
    """下单(防重复下单)。返回 (status, resp):
      "ok"      下单成功(code=200),resp 为响应
      "reject"  服务端明确拒绝(code!=200,如格子被占),resp 为响应——可换下一个候选
      "unknown" 请求已发出但没等到响应(读超时):可能已经锁场,不能再对它下单;
                resp 为异常,去小程序「待支付」核对
      "error"   连接层失败(请求没发出去/响应不是JSON),同一 request_id 重试一次仍失败
    同一次下单的重试复用同一个 request_id(服务端可据此去重),绝不换新单号重发——
    旧实现超时后 with_retry 换新 request_id 再发,第一单若已成就是两单(2026-12-04 评审 P1)。"""
    rid = uuid.uuid4().hex
    for attempt in (1, 2):
        try:
            resp = client.create_order(skus, request_id=rid)
            return ("ok" if resp.get("code") == 200 else "reject"), resp
        except requests.exceptions.ReadTimeout as ex:  # 已发出,等响应超时
            return "unknown", ex
        except (requests.exceptions.RequestException, ValueError) as ex:
            if attempt == 2:
                return "error", ex
            time.sleep(0.3)


# ---------------------------------------------------------------- 输出辅助

def print_matrix(matrix, date):
    fields = matrix["fields"]
    print(f"\n=== {date} 场地矩阵 ({len(fields)}场x{13}槽) ===")
    print("  [√36]=可订(价格)  x=已订/锁  .=未开放")
    head = "          " + "".join(f"{f:>7s}" for f in fields)
    print(head)
    times = sorted({t for (_, t) in matrix["slots"]})
    for t in times:
        cells = []
        for f in fields:
            slot = matrix["slots"].get((f, t))
            if slot is None:
                cells.append("      ?")
            elif Wesais.bookable(slot):
                p = slot["price"].rstrip("0").rstrip(".")
                cells.append(f"     √{p or '0'}")
            elif slot["is_overdue"]:
                cells.append("      过")
            elif slot["price"] == "0.00":
                cells.append("      .")
            else:
                cells.append("      x")
        print(f"  {t}  " + "".join(cells))


def announce_success(order_no, items, pay):
    print()
    print("=" * 62)
    print("  【抢到了!】快去小程序付款(6分钟内,超时自动取消)")
    print(f"  订单号: {order_no}   应付: ¥{pay}")
    for it in items:
        print(f"  · {it['sku_info']}  ¥{it['pay_price']}")
    print("=" * 62)
    try:
        import winsound
        for _ in range(12):
            winsound.Beep(1318, 220)
            time.sleep(0.06)
    except Exception:
        pass


def fail(msg):
    print(f"[FAIL] {msg}")
    sys.exit(1)


# ---------------------------------------------------------------- 三个命令

def load_config():
    cfg_path = TOOL_DIR / "config.json"
    if not cfg_path.exists():
        fail("没有 config.json —— 复制 config.example.json 为 config.json,"
             "把 Fiddler 抓的 Authorization 贴进 token 字段(见 README)")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not cfg.get("token") and cfg.get("accounts"):  # 多账号配置 → CLI 用 A 账号
        cfg["token"] = cfg["accounts"][0]["token"]
    return cfg


def cmd_check(cfg):
    wx = Wesais(cfg)
    # 1. token 活性
    dates = wx.date_list()
    print(f"[OK] token 有效,可订日期: {dates}")
    # 2. 对时
    server = wx.server_time()
    offset = server - time.time()
    print(f"[OK] 服务器时间 {datetime.fromtimestamp(server):%H:%M:%S}"
          f" (本机偏差 {offset:+.2f}s)")
    # 3. 目标日期矩阵(mission.date 可缺省/是旧日期——只在该日期已放场时打印)
    date = (cfg.get("mission") or {}).get("date")
    if date and date in dates:
        m = wx.matrix(date)
        print_matrix(m, date)
        got = list(match_all((cfg.get("mission") or {}).get("wants")
                             or [{"hours": "09:00-12:00"}], m))
        print(f"\n当前偏好下可立即下单的组合: {len(got)} 个")
        for want, field, slots in got[:5]:
            print(f"  · {want['hours']} {field} "
                  f"(¥{'/'.join(s['price'] for s in slots)})")
    else:
        print(f"[..] 目标日期 {date or '(config.json 未填 mission.date)'} "
              f"还未放场(放场后重跑可见矩阵)")


def cmd_snipe(cfg):
    keep_awake()  # 等放场、下单期间别让电脑睡(本进程退出自动解除)
    wx = Wesais(cfg)
    want = (cfg.get("mission") or {}).get("wants", [{}])[0]
    hours = want.get("hours", "09:00-12:00")
    expand_hours(hours)  # 区间合法性前置校验
    fields = want_fields(want)
    # 目标日期:mission.date 指定 > 自动推导下一个周末放场日。
    # mission.date 是上次网页版开抢留下的,过期就忽略(否则拿着旧日期直接判"放场点已过")
    date = (cfg.get("mission") or {}).get("date")
    if date and date <= datetime.now().strftime("%Y-%m-%d"):
        print(f"[目标] config.json 里的 mission.date={date} 已过期,忽略,改自动推导")
        date = None
    if not date:
        day, date, week = next_snipe_day()
        if not date:
            fail("今天起 8 天内没有周末场放场日(只有周四 9 点放周六、周五 9 点放周日),"
                 "或手动在 config.json 的 mission.date 指定日期")
        print(f"[目标] {week} {date}(今天 {(datetime.now() + timedelta(days=2)).strftime('%m-%d')}"
              f" +2 天规则自动推导)")
    else:
        week = WEEKS[datetime.strptime(date, "%Y-%m-%d").weekday()]
        print(f"[目标] {week} {date}(config.json 的 mission.date 指定)")
    sc = cfg.get("snipe", {})
    publish_h = sc.get("publish_hour", 9)
    fast_ms = sc.get("fast_interval_ms", 350)
    fast_s = sc.get("fast_seconds", 30)
    slow_ms = sc.get("slow_interval_ms", 1000)
    max_min = sc.get("max_minutes", 5)

    print(f"[1/3] 验 token...", end=" ")
    with_retry(wx.date_list, what="验token")
    print("OK")
    offset = 0.0  # 服务器时间偏差(走到下面的等待分支会被重新对表)

    if date in wx.date_list():
        print(f"[!] {date} 已在放场列表里(可能已放场),直接进入匹配")
    else:
        # 等到放场日 8:59:55(按服务器时间)再开始密集轮询;过了放场点就直接开轮
        server = with_retry(wx.server_time, what="对时")
        offset = server - time.time()
        now = datetime.fromtimestamp(server)
        pub_day = datetime.strptime(date, "%Y-%m-%d") - timedelta(days=2)
        trig = pub_day.replace(hour=publish_h, minute=0, second=0, microsecond=0)
        if now < trig:
            target_epoch = server + (trig - now).total_seconds() - 5
            print(f"[2/3] 服务器时间 {now:%m-%d %H:%M:%S},{date} 由 {pub_day:%m-%d}"
                  f" {publish_h}:00 放场,等到 {publish_h - 1}:59:55 开始轮询"
                  f"(约{(trig - now).total_seconds() / 60:.0f}分钟,期间别关窗口)")
            while True:
                remain = target_epoch - (time.time() + offset)
                if remain <= 0:
                    break
                time.sleep(min(remain, 30))
        # 密集轮询等放场
        t0 = time.time() + offset
        print(f"[2/3] 轮询 getDateList 等待 {date} 出现...", flush=True)
        n = 0
        while True:
            n += 1
            try:
                hit = date in wx.date_list()
            except Exception as ex:
                print(f"\n  探测异常({ex}),继续", flush=True)
                hit = False
            if hit:
                print(f"\n[!!] {date} 放场了!第{n}次探测,耗时{time.time()+offset-t0:.1f}s")
                break
            el = time.time() + offset - t0
            if el > fast_s:
                if el > max_min * 60:
                    fail(f"{max_min}分钟内未见 {date} 放场,放弃(确认放场时间是否变了)")
                time.sleep(slow_ms / 1000)
            else:
                time.sleep(fast_ms / 1000)
                print(".", end="", flush=True)

    # 放场后:滑窗盲抢(最早连续可订段;被拒/被秒则换下一个,最多2分钟)
    print("[3/3] 拉取场地矩阵滑窗下单...", flush=True)
    t0 = time.time()
    tried = set()
    paths = evidence_paths(TOOL_DIR / "evidence", date)
    last_summ, first_frame = None, False
    while time.time() - t0 < 120:
        try:
            m = wx.matrix(date)
        except Exception as ex:
            print(f"  矩阵未就绪({ex}),1s后重试")
            time.sleep(1)
            continue
        # 顺手留证(不多发请求):首帧落盘,之后四桶计数每变一次追加时间线,报告重写
        cells = matrix_cells(m)
        summ = summarize(cells, hours)
        tag = "first" if not first_frame else ("round" if summ != last_summ else None)
        if tag:
            now_s = time.time() + offset
            if tag == "first":
                first_frame = True
                write_first_frame(paths["first"], date, hours, cfg.get("venue"), cells, now_s)
                print(f"  [取证] 首帧已存 {paths['first']}")
            append_jsonl(paths["timeline"], timeline_entry(cells, hours, now_s, None, tag))
            write_report(paths["report"], date, hours, cfg.get("venue"),
                         read_jsonl(paths["timeline"]))
            last_summ = summ
        for field, slots, hs in windows(hours, m, fields=fields):
            skus = tuple(s["sku"] for s in slots)
            if skus in tried:
                continue
            tried.add(skus)
            status, resp = place_order(wx, list(skus))
            if status == "ok":
                try:
                    lst = resp["data"]["list"]
                    announce_success(lst["order"]["order_no"], lst["item"],
                                     lst["order"]["pay_price"])
                    return
                except (KeyError, TypeError):
                    fail(f"  code=200 但响应结构异常({str(resp)[:200]})——订单可能已经建成,"
                         "去小程序「待支付」看一眼,别重跑")
            elif status == "reject":
                print(f"  下单失败({hs} {field}): "
                      f"{resp.get('message')} (code={resp.get('code')}),换下一个")
            elif status == "unknown":
                fail(f"下单请求超时({hs} {field})——订单可能已经建成,不再重试。"
                     "立刻去小程序「待支付」看一眼:有就付款,没有再重新开抢")
            else:
                print(f"  下单请求异常({hs} {field}): {resp},换下一个")
        print("  本轮无可订组合,0.8s后重拉矩阵...", flush=True)
        time.sleep(0.8)
    fail("2分钟内未抢到(时段全被占或未开放),明早再战或调低偏好")


def cmd_test_order(cfg, date, start_hour, n_hours, fields="any"):
    """试验性下单:验证连续多时段的下单格式。不付款,6分钟自动取消。"""
    wx = Wesais(cfg)
    dates = wx.date_list()
    if date not in dates:
        fail(f"{date} 不在可订日期 {dates} 里")
    m = wx.matrix(date)
    hours = f"{start_hour:02d}:00-{start_hour + n_hours:02d}:00"
    for field, slots in candidates({"hours": hours, "fields": fields.split(",")}, m):
        skus = [s["sku"] for s in slots]
        print(f"选定: {date} {field} {hours} sku={skus}")
        status, resp = place_order(wx, skus)
        print(f"响应[{status}]: {json.dumps(resp, ensure_ascii=False, default=str)[:800]}")
        if status == "ok":
            lst = resp["data"]["list"]
            announce_success(lst["order"]["order_no"], lst["item"],
                             lst["order"]["pay_price"])
            print(">>> 这是试验单!去小程序取消它(或等6分钟自动取消)")
        elif status == "unknown":
            fail(">>> 下单请求超时:试验单可能已经建成,去小程序「待支付」取消/核对")
        return
    fail("没找到连续可订的场地做试验")


# ---------------------------------------------------------------- 取证观察

def observe(cfg, date=None, out_dir=None, after_seconds=120, log=print, hours="09:00-12:00",
            clock=None, sleep=None):
    """放场取证(只探测不下单):等到 9 点放场,之后密集快照矩阵,落盘
    evidence/<日期>-observe.jsonl,并生成 <日期>-report.md。回答核心问题:
      9-11 的 0 元格是"放场即锁"(从未可订 → 疑似内部圈场,证据可交有关部门)
                  还是"有过可订窗口"(拼手速,盲抢应纳入 0 元格)。
    clock() / sleep() 可注入(测试用);默认服务器校准时钟 + time.sleep。返回结论 dict。"""
    wx = Wesais(cfg)
    if not date:
        date = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
    out = Path(out_dir) if out_dir else TOOL_DIR / "evidence"
    out.mkdir(parents=True, exist_ok=True)
    fp = out / f"{date}-observe.jsonl"
    paths = evidence_paths(out, date)
    sc = cfg.get("snipe", {})
    publish_h = sc.get("publish_hour", 9)
    max_min = sc.get("max_minutes", 5)
    sleep = sleep or time.sleep

    def emit(obj):
        with fp.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    log(f"[取证] 目标 {date},观察放场瞬间矩阵,evidence 落盘 {fp.name}")
    server = with_retry(wx.server_time, what="对时")
    offset = server - time.time()
    clock = clock or (lambda: time.time() + offset)
    now = datetime.fromtimestamp(clock())
    probe = None
    if date in with_retry(wx.date_list, what="验token"):
        log(f"[取证] {date} 已放场,直接快照现有状态(非放场瞬间)")
    else:
        pub_day = datetime.strptime(date, "%Y-%m-%d") - timedelta(days=2)
        trig = pub_day.replace(hour=publish_h, minute=0, second=0, microsecond=0)
        if now >= trig:
            fail(f"{date} 未放场且放场时刻({pub_day:%m-%d} {publish_h}:00)已过,"
                 f"取证要在放场前启动")
        target_epoch = clock() + (trig - now).total_seconds() - 10  # 提前10s到位
        log(f"[取证] 服务器时间 {now:%m-%d %H:%M:%S},等到 {pub_day:%m-%d}"
            f" {publish_h - 1}:59:50 就位")
        while True:
            remain = target_epoch - clock()
            if remain <= 0:
                break
            sleep(min(remain, 30))
        t0 = clock()
        n = 0
        while True:
            n += 1
            try:
                if date in wx.date_list():
                    probe = {"probe": n, "seconds": round(clock() - t0, 1)}
                    log(f"[取证] {date} 放场!第{n}次探测,耗时{clock() - t0:.1f}s")
                    break
            except Exception as ex:
                log(f"[取证] 探测异常({ex}),继续")
            if clock() - t0 > max_min * 60:
                fail(f"{max_min}分钟内未见放场,取证中止(放场时间可能变了)")
            sleep(0.35)

    # 放场后密集快照:前 30s 每 0.5s,之后每 2s。首帧存全部格子,之后只存变化;每条都带四桶小计
    t0 = clock()
    prev, records, cells = None, [], {}
    bookable_since = {}   # "场|时段" -> 首次可订的时刻(秒,自发现放场起)
    locked_at = {}        # "场|时段" -> 从可订变锁的时刻(被抢时刻)
    emit({"ts": round(t0, 3), "time": fmt_server_time(t0), "kind": "start", "date": date})
    while True:
        el = clock() - t0
        if el > after_seconds:
            break
        try:
            m = wx.matrix(date)
        except Exception as ex:
            log(f"[取证] 矩阵未就绪({ex})")
            sleep(0.3)
            continue
        cells = matrix_cells(m)
        for key, v in cells.items():
            if v["ok"]:
                bookable_since.setdefault(key, el)
            elif key in bookable_since and key not in locked_at:
                locked_at[key] = el
        entry = timeline_entry(cells, hours, clock(), el, "observe")
        records.append({k: v for k, v in entry.items() if k != "cells"})
        if prev is None:
            emit(dict(entry, kind="full"))
        else:
            diff = {k: v for k, v in cells.items() if prev.get(k) != v}
            if diff:
                emit({"ts": entry["ts"], "time": entry["time"], "el": entry["el"],
                      "kind": "diff", "summary": entry["summary"], "changes": diff})
        prev = cells
        sleep(0.5 if el < 30 else 2.0)
    if records:
        records[-1] = entry  # 最后一条带全部格子:报告里要出"最后一次快照"的逐场状态

    # 分析:9-11(0元格)是否曾可订;11-12 秒杀进度
    def hour_of(key):
        return key.split("|", 1)[1]

    morning = [k for k in cells if hour_of(k).startswith(("09:00", "10:00"))]
    opened = [k for k in morning if k in bookable_since]
    eleven = [k for k in cells if hour_of(k).startswith("11:00")]
    eleven_left = sum(1 for k in eleven if cells[k]["ok"])
    conclusion = {
        "date": date, "kind": "summary", "probe": probe,
        "morning_slots": len(morning), "morning_ever_bookable": len(opened),
        "verdict": "放场即锁(从未可订)→ 疑似内部圈场,证据在此"
        if morning and not opened else
        (f"曾有{len(opened)}个0元格可订,窗口见 windows"
         if opened else "无9-11槽数据"),
        "eleven_left_after": eleven_left,
    }
    if opened:
        conclusion["windows"] = [
            {"slot": k, "opened_at": round(bookable_since[k], 1),
             "locked_at": round(locked_at[k], 1) if k in locked_at else None}
            for k in sorted(opened)]
    emit(dict(ts=round(clock(), 3), time=fmt_server_time(clock()), **conclusion))
    report = write_report(paths["report"], date, hours, cfg.get("venue"), records, probe)
    log(f"[取证] 结论: {conclusion['verdict']};11-12格剩余可订 {eleven_left}/{len(eleven)}")
    log(f"[取证] 证据文件: {fp}")
    if report:
        log(f"[取证] 人读报告: {report}")
    return conclusion


def cmd_observe(cfg):
    observe(cfg)


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return
    cmd = sys.argv[1]
    if cmd == "test-order":
        if len(sys.argv) not in (5, 6):
            fail("用法: python snipe.py test-order <日期> <起始时> <小时数> [场地偏好]\n"
                 "例:   python snipe.py test-order 2026-10-31 19 2 4#,5#,any")
        fields = sys.argv[5] if len(sys.argv) == 6 else "any"
        cmd_test_order(load_config(), sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), fields)
        return
    cfg = load_config()
    fn = {"check": cmd_check, "snipe": cmd_snipe, "observe": cmd_observe}.get(cmd)
    if not fn:
        fail(f"不认识的命令 {cmd}(可用: check / snipe / observe / test-order)")
    try:
        fn(cfg)
    except KeyboardInterrupt:
        print("\n[已停止] 手动中断。若中断的那一下正好在下单,去小程序「待支付」确认一下。")


if __name__ == "__main__":
    main()

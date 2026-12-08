"""页面走查的假后端:真 web.py + FakeWx,端口 8901。不打网络、不写真的 config.json。
服务器时间摆在 2099-01-01 08:47(离放场 13 分钟),目标日 2099-01-03(周六)。
由 e2e_page.py 自动拉起,一般不用手跑。"""
import copy
import sys
import tempfile
from datetime import datetime
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOL_DIR))
import requests  # noqa: E402
import snipe  # noqa: E402
import web  # noqa: E402
from test_snipe import FakeWx  # noqa: E402

NAMES = ("A主号", "B小号")
CFG = {"venue": {"business_id": "1", "stadium_id": "2", "ground_id": "3"}, "token": NAMES[0],
       "accounts": [{"name": n, "token": n, "hours": "09:00-12:00", "field": "any"} for n in NAMES],
       "snipe": {"publish_hour": 9, "fast_interval_ms": 350, "fast_seconds": 30,
                 "slow_interval_ms": 1000, "max_minutes": 5}}

tmp = Path(tempfile.mkdtemp(prefix="court-booking-e2e-"))
web.LOG_DIR = web.EVID_DIR = tmp
web.load_cfg = lambda: copy.deepcopy(CFG)
web.save_cfg = lambda cfg: None
snipe.Wesais = FakeWx
FakeWx.reset()
for n in NAMES:
    FakeWx.prep(n, released=False)
FakeWx.now = datetime(2099, 1, 1, 8, 47, 0).timestamp()


@web.app.route("/_test/release")
def _release():
    """让目标日放场"""
    for st in FakeWx.state.values():
        st["released"] = True
    return "ok"


@web.app.route("/_test/unknown")
def _unknown():
    """让主号下一次下单读超时"""
    FakeWx.prep(NAMES[0], script=[requests.exceptions.ReadTimeout("rt")])
    return "ok"


if __name__ == "__main__":
    print("fake backend on 8901, logs/evidence ->", tmp, flush=True)
    web.app.run(host="127.0.0.1", port=8901, threaded=True)

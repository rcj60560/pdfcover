"""页面端到端走查(真浏览器):python e2e_page.py
需要 playwright(pip install playwright && playwright install chromium);
不在 test_snipe.py / test_web.py 里,单独跑。自己拉起 8901 假后端,结束后关掉。

走三幕:点开抢 → 等待放场(徽标/倒计时/日志/停止可点)→ 停止;
放场 → 两号各得一单 → 「抢到了」弹层(订单一到就弹)→ 关掉后不再弹;
主号下单读超时 → 红条报警 + 弹层里的"待核对"。2026-12-04 评审 P1「页面轮询抛错,
日志/付款弹窗/响铃被跳过」就靠它盯:截图落在临时目录,路径会打印。
"""
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8901"
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 直连,不走系统代理(Fiddler)
OUT = Path(tempfile.mkdtemp(prefix="court-booking-e2e-shots-"))

log = open(OUT / "fake-server.log", "w", encoding="utf-8")
srv = subprocess.Popen([sys.executable, str(HERE / "e2e_fake_server.py")], stdout=log,
                       stderr=subprocess.STDOUT, cwd=str(HERE))
try:
    for _ in range(60):
        try:
            http.open(BASE + "/api/state", timeout=1).read()
            break
        except Exception:
            time.sleep(0.25)
    else:
        raise SystemExit("假后端没起来,看 " + str(OUT / "fake-server.log"))

    with sync_playwright() as p:
        b = p.chromium.launch(args=["--no-proxy-server"])
        pg = b.new_page(viewport={"width": 820, "height": 1150})
        errs = []
        pg.on("pageerror", lambda e: errs.append("pageerror: " + str(e)))
        pg.on("console", lambda m: errs.append("console.error: " + m.text) if m.type == "error" else None)
        pg.on("dialog", lambda d: d.accept())
        pg.goto(BASE + "/")
        pg.wait_for_function("document.getElementById('targetTxt').textContent.includes('周末场')",
                             timeout=15000)
        # 让"自动"提交假客户端认识的目标日(等价于页面上选了 2099-01-03)
        pg.evaluate("healthInfo.target = '2099-01-03'")

        # ---- 第一幕:点开抢 → 等待放场:徽标/倒计时/日志都要出来,停止可点
        pg.click("#btnStart")
        pg.wait_for_function("document.getElementById('phase').textContent.includes('等待')",
                             timeout=10000)
        pg.wait_for_timeout(2500)
        phase, cd, lg = pg.text_content("#phase"), pg.text_content("#countdown"), pg.text_content("#log")
        stop_on, start_off = pg.is_enabled("#btnStop"), pg.is_disabled("#btnStart")
        print(f"[1] phase={phase!r} countdown={cd!r} stop_enabled={stop_on} start_disabled={start_off}")
        assert re.search(r"\d{1,2}:\d{2}(:\d{2})?", cd), "倒计时没显示"
        assert "等到 01-01 09:00:00" in lg, "日志没显示"
        assert stop_on and start_off, "等待期间按钮状态不对"
        pg.screenshot(path=str(OUT / "1-waiting.png"), full_page=True)

        # ---- 停止 → 已停止,按钮复原,倒计时收起
        pg.click("#btnStop")
        pg.wait_for_function("document.getElementById('phase').textContent.includes('已停止')",
                             timeout=10000)
        pg.wait_for_timeout(1500)
        assert pg.is_disabled("#btnStop") and pg.is_enabled("#btnStart")
        assert pg.evaluate("document.getElementById('countdown').classList.contains('on')") is False
        print("[1] 停止 -> phase =", pg.text_content("#phase"))

        # ---- 第二幕:放场 → 两号各得一单 → 「抢到了」弹层(订单一到就弹,不等收尾)
        http.open(BASE + "/_test/release").read()
        pg.click("#btnStart")
        pg.wait_for_function("document.getElementById('overlay').style.display === 'flex'",
                             timeout=15000)
        pg.wait_for_timeout(1500)
        ov = pg.text_content("#ovList")
        print("[2] overlay:", " | ".join(x.strip() for x in ov.strip().splitlines()))
        assert "A主号" in ov and "B小号" in ov and ov.count("订单") == 2, ov
        pg.screenshot(path=str(OUT / "2-success.png"), full_page=True)
        pg.wait_for_function("document.getElementById('phase').textContent.includes('成功')",
                             timeout=10000)
        lg = pg.text_content("#log")
        assert lg.count("[OK] A主号") == 1 and lg.count("[OK] B小号") == 1, lg[-400:]
        pg.click("#overlay button")  # 关掉弹层后不再反复弹
        pg.wait_for_timeout(2200)
        assert pg.evaluate("document.getElementById('overlay').style.display") == "none", "关掉后又弹了"

        # ---- 第三幕:主号下单读超时 → 红条报警 + 弹层里"待核对";小号照常
        http.open(BASE + "/_test/unknown").read()
        pg.click("#btnStart")
        pg.wait_for_function("document.getElementById('alarm').textContent.includes('待核对')",
                             timeout=15000)
        pg.wait_for_timeout(1500)
        alarm, ov = pg.text_content("#alarm"), pg.text_content("#ovList")
        print("[3] alarm:", alarm.strip())
        print("[3] overlay:", " | ".join(x.strip() for x in ov.strip().splitlines()))
        assert "A主号" in alarm and "B小号" in ov and "A主号" in ov and "待核对" in ov
        assert alarm.count("⚠") == 1, alarm
        pg.screenshot(path=str(OUT / "3-unknown.png"), full_page=True)

        real_errs = [e for e in errs if "favicon" not in e]
        print("page errors:", real_errs or "none")
        assert not real_errs, real_errs
        b.close()
    print("E2E OK · 截图在", OUT)
finally:
    srv.terminate()
    try:
        srv.wait(5)
    except Exception:
        srv.kill()

#!/usr/bin/env python3
"""Pella.app 免费服务器自动续期。

流程：登录面板 -> 打开服务器详情页 -> 领取所有可用的 "Claim 16 Hours" 链接
（每条 +16 小时，每天刷新两条）-> 读新的剩余有效期 -> 点 RESTART 重启一次
（领完不重启节点不恢复；面板上没有一键 Redeploy，New Deploy 要重新传 zip，
RESTART 即等效操作）-> TG 通知。
环境变量：PELLA_COOKIE / TG_BOT_TOKEN / TG_CHAT_ID / SERVER_URL / CHROMIUM_PATH（可选，浏览器路径）
"""
import asyncio
import datetime as dt
import json
import os
import re
import sys

import requests

PELLA_COOKIE = os.environ.get("PELLA_COOKIE", "")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
SERVER_URL = os.environ.get(
    "SERVER_URL", "https://www.pella.app/server/51b4682180514daa8f65cc052a16487c"
)


def short_expiry(s):
    """API 的 expiry 形如 '13:30:19 16/12/2026'（UTC），换算成剩余时长。"""
    m = re.search(r"(\d{1,2}):(\d{2}):(\d{2})\s+(\d{1,2})/(\d{1,2})/(\d{4})", s or "")
    if not m:
        return s or "未读到"
    hh, mm, ss, dd, mo, yy = (int(x) for x in m.groups())
    try:
        end = dt.datetime(yy, mo, dd, hh, mm, ss, tzinfo=dt.timezone.utc)
    except ValueError:
        return s
    left = end - dt.datetime.now(dt.timezone.utc)
    total_min = int(left.total_seconds() // 60)
    if total_min <= 0:
        return "已到期"
    d, rem = divmod(total_min, 1440)
    h, mi = divmod(rem, 60)
    if d:
        return f"{d}天{h}小时"
    return f"{h}小时{mi}分钟"


def tg_send(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("TG 未配置，跳过通知")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=20,
        )
        print("TG 通知状态:", r.status_code, r.text[:200])
    except Exception as e:
        print("TG 通知失败:", e)


JS_FIND_BUTTON = """(label) => {
    const btns = [...document.querySelectorAll("button")].filter(b => b.offsetParent !== null);
    const exact = btns.find(b => b.textContent.trim() === label);
    if (exact) return exact;
    const starts = btns.find(b => {
        const t = b.textContent.trim();
        return t.startsWith(label) && !t.includes("with Google");
    });
    return starts || null;
}"""

JS_API = """async (path, method) => {
    // 前端的每个请求都带 Clerk 的 Bearer，这里照抄同样的鉴权方式
    let auth = "";
    try {
        if (window.Clerk && window.Clerk.session) {
            const t = await window.Clerk.session.getToken();
            if (t) auth = "Bearer " + t;
        }
    } catch (e) {}
    const opt = { method: method || "GET", credentials: "include", headers: {} };
    if (auth) opt.headers["Authorization"] = auth;
    if (method === "POST") {
        opt.headers["Content-Type"] = "application/json";
        opt.body = "{}";
    }
    // 页面必须在 pella 同源下，否则跨域直接 Failed to fetch；
    // 即使跨域也不许把异常抛给 Python —— 抛出会让整个 main() 崩掉。
    try {
        const r = await fetch("https://api.pella.app" + path, opt);
        return JSON.stringify({ status: r.status, body: await r.text() });
    } catch (e) {
        return JSON.stringify({ status: 0, body: String(e) });
    }
}"""

JS_LOGGED_IN = """() => {
    const t = document.body.innerText || "";
    // 登录页/未登录只会出现 LOGIN / SIGN UP，且没有侧边导航
    if (/SIGN UP|LOG IN|LOGIN/i.test(t)) return false;
    const nav = [...document.querySelectorAll("a,button,div")]
        .some(el => /^(Overview|Manage|Files|Addons|Backups|Settings)$/.test(el.textContent.trim()));
    return nav || /RESTART|START/i.test(t);
}"""


async def find_handle(page, js, arg=None):
    """用 JS 找元素，返回 ElementHandle 或 None。"""
    handle = await page.evaluateHandle(js, arg) if arg is not None else await page.evaluateHandle(js)
    element = handle.asElement()
    if element is None:
        await handle.dispose()
        return None
    return element


async def main():
    from pyppeteer import launch

    if not PELLA_COOKIE:
        print("缺少 PELLA_COOKIE")
        sys.exit(2)

    browser = await launch(
        headless=True,
        executablePath=os.environ.get("CHROMIUM_PATH") or None,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--window-size=1280,900",
        ],
    )
    page = await browser.newPage()
    await page.setViewport({"width": 1280, "height": 900})
    claimed = 0
    expiry_before = ""
    expiry_after = ""
    try:
        # ---- 登录（注入 Clerk 会话 cookie __client，替代邮箱密码登录）----
        # pyppeteer 的 page.setCookie 在导航前会静默丢弃 cookie，这里走 CDP。
        print("注入 cookie")
        session = await page.target.createCDPSession()
        ok = await session.send("Network.setCookie", {
            "name": "__client",
            "value": PELLA_COOKIE,
            "domain": ".pella.app",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        })
        if not ok.get("success"):
            print("cookie 注入失败")
            await page.screenshot({"path": "login_fail.png"})
            tg_send("Pella 续期失败：cookie 注入失败。")
            sys.exit(1)
        print("打开服务器页", SERVER_URL)
        await page.goto(SERVER_URL, {"waitUntil": "networkidle2", "timeout": 60000})
        await asyncio.sleep(3)
        logged_in = False
        for _ in range(30):
            if "/server/" not in page.url:
                break  # 被重定向走 = 未登录
            logged_in = await page.evaluate(JS_LOGGED_IN)
            if logged_in:
                break
            await asyncio.sleep(1)
        if "/server/" not in page.url or not logged_in:
            print("cookie 已失效（未登录，当前 URL:", page.url, "）")
            await page.screenshot({"path": "login_fail.png"})
            tg_send("🇺🇸 Pella 续期通知\n❌ 续期失败：cookie 已失效（未登录），请重新从浏览器导出 PELLA_COOKIE。")
            sys.exit(1)
        print("登录成功，当前 URL:", page.url)

        # ---- 数据一律读 API：页面文字是 JS 渲染的，抓不到也不能当失效 ----
        server_id = SERVER_URL.rstrip("/").rsplit("/", 1)[-1]

        async def api(path, method="GET"):
            raw = await page.evaluate(JS_API, path, method)
            try:
                return json.loads(raw)
            except Exception:
                return {"status": 0, "body": str(raw)}

        def detail():
            return api("/server/detailed?id=" + server_id)

        info = await detail()
        if info.get("status") != 200:
            print("读取服务器信息失败:", info.get("status"), str(info.get("body"))[:200])
            await page.screenshot({"path": "login_fail.png"})
            tg_send(
                "🇺🇸 Pella 续期通知\n"
                f"❌ 读取服务器信息失败（HTTP {info.get('status')}）\n"
                "🖥️ 服务器 pella-node 仍在运行，下次定时再试。"
            )
            sys.exit(1)
        data = json.loads(info["body"])
        expiry_before = data.get("expiry") or ""
        status = data.get("status") or "?"
        links = data.get("renew_links") or []
        print("服务器状态:", status, "| 到期:", expiry_before)
        print("续期链接:", [(l.get("reward"), l.get("claimed")) for l in links])

        # ---- 结算：真正给到期时间加小时的是这个 POST，不是 claimed 翻真 ----
        # 前端在打开服务器页时无条件 POST 一次；原项目靠主 page goto(link) 后
        # 重挂载触发它。我们用独立页签开广告页（保住主 page 同源），所以得自己调。
        # 放在 pending 判断之前：上一次 claim 过却没结算的，这次也要补上。
        async def settle():
            r = await api("/server/renew/update?id=" + server_id, "POST")
            ok, text = False, ""
            try:
                b = json.loads(r.get("body") or "{}")
                ok = bool(b.get("success"))
                text = str(b.get("text") or "")
            except Exception:
                text = str(r.get("body"))[:200]
            print("结算 renew/update: HTTP", r.get("status"), "| success:", ok, "|", text)
            return ok, text

        settled, upd_text = await settle()

        pending = [l for l in links if not l.get("claimed")]
        if not pending and not settled:
            msg = (
                "🇺🇸 Pella 续期通知\n"
                "⏳ 暂无可领取的链接（今日额度已领完）\n"
                f"⏱ 到期时间：{short_expiry(expiry_before)}\n"
                f"🖥️ 服务器状态：{status}"
            )
            print(msg)
            tg_send(msg)
            return

        # ---- 逐条领取：门禁页单独开一个 tab，主 page 必须留在 pella 同源，
        # ---- 否则后续 fetch 全变跨域（线上就是死在这），崩溃前还打印了一堆假成功。
        for item in pending:
            url = item.get("link") or ""
            print("领取 %d 小时: %s" % (item.get("reward") or 0, url))
            if not url:
                continue
            gate = None
            try:
                gate = await browser.newPage()
                await gate.goto(url, {"waitUntil": "domcontentloaded", "timeout": 60000})
            except Exception as e:
                print("打开链接失败:", e)
                if gate:
                    try:
                        await gate.close()
                    except Exception:
                        pass
                continue
            # 门禁页要人点/过盾，这里只等 credited，等不到就如实报告
            credited = False
            for _ in range(12):
                await asyncio.sleep(5)
                chk = await detail()
                if chk.get("status") != 200:
                    continue
                d2 = json.loads(chk["body"])
                got = [l for l in (d2.get("renew_links") or [])
                       if l.get("id") == item.get("id") and l.get("claimed")]
                if got:
                    claimed += 1
                    credited = True
                    print("链接已标记领取 +%d 小时" % (item.get("reward") or 0))
                    break
            if not credited:
                print("等待超时，链接仍未标记为已领取（广告门禁未通过）")
            try:
                await gate.close()
            except Exception:
                pass

        # ---- 领到新的之后再结算一次 ----
        if pending:
            settled, upd_text = await settle()

        # ---- 重新读一次真实到期时间 ----
        info2 = await detail()
        if info2.get("status") == 200:
            expiry_after = (json.loads(info2["body"]).get("expiry") or "")
        print("领取后到期时间:", expiry_after)

        # ---- 领到了才重启，否则节点不恢复 ----
        restarted = False
        restart_note = ""
        if claimed > 0 or settled:
            restart_btn = await find_handle(page, JS_FIND_BUTTON, "RESTART")
            if restart_btn:
                await restart_btn.click()
                print("已点 RESTART，等 60 秒让服务器恢复...")
                await asyncio.sleep(60)
                restarted = True
                restart_note = "🔄 已点 RESTART，节点重启恢复中。"
            else:
                print("没找到 RESTART 按钮，未重启")
                restart_note = "⚠️ 没找到 RESTART 按钮，节点可能仍需手动重启。"

        if claimed == 0 and not settled:
            msg = (
                "🇺🇸 Pella 续期通知\n"
                "⚠️ 有可领取链接，但广告门禁未通过（需要人工完成验证）\n"
                f"⏱ 到期时间：{short_expiry(expiry_before)}\n"
                f"🖥️ 服务器状态：{status}"
            )
        elif not settled:
            msg = (
                "🇺🇸 Pella 续期通知\n"
                f"⚠️ 已领取 {claimed} 条链接，但结算未通过（{upd_text or 'renew/update 未返回 success'}）\n"
                f"⏱ 到期时间：{short_expiry(expiry_before)} → {short_expiry(expiry_after)}\n"
                f"🖥️ 服务器状态：{status}"
            )
        else:
            msg = (
                "🇺🇸 Pella 续期通知\n"
                f"✅ 续期成功：领取 {claimed} 条链接\n"
                f"⏱ 到期时间：{short_expiry(expiry_before)} → {short_expiry(expiry_after)}\n"
                f"{restart_note}\n"
                f"🖥️ 服务器状态：{status}"
            )
        print(msg)
        tg_send(msg)
    finally:
        await browser.close()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())

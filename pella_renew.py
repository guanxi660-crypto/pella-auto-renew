#!/usr/bin/env python3
"""Pella.app 免费服务器自动续期。

流程：登录面板 -> 打开服务器详情页 -> 领取所有可用的 "Claim 16 Hours" 链接
（每条 +16 小时，每天刷新两条）-> 读新的剩余有效期 -> 点 RESTART 重启一次
（领完不重启节点不恢复；面板上没有一键 Redeploy，New Deploy 要重新传 zip，
RESTART 即等效操作）-> TG 通知。
环境变量：PELLA_COOKIE / TG_BOT_TOKEN / TG_CHAT_ID / SERVER_URL
"""
import asyncio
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
    """页面写的是 'Your server is expiring in -45 Hours 50 Minutes.'，
    老版是 'Your server expires in 2D 5H 30M.'，两种都认。"""
    m = re.search(r"(?:is expiring|expires) in\s*(.+?)\.", s or "", re.I)
    if not m:
        return s or "未读到"
    t = m.group(1)
    t = re.sub(r"(\d+)\s*Days?", r"\1天", t)
    t = re.sub(r"(\d+)\s*Hours?", r"\1小时", t)
    t = re.sub(r"(\d+)\s*Minutes?", r"\1分钟", t)
    t = re.sub(r"(\d+)D\b", r"\1天", t)
    t = re.sub(r"(\d+)H\b", r"\1小时", t)
    t = re.sub(r"(\d+)M\b", r"\1分钟", t)
    return t.strip()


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


JS_LOGGED_IN = """() => {
    const t = document.body.innerText || "";
    // 登录页/未登录只会出现 LOGIN / SIGN UP，且没有侧边导航
    if (/SIGN UP|LOG IN|LOGIN/i.test(t)) return false;
    const nav = [...document.querySelectorAll("a,button,div")]
        .some(el => /^(Overview|Manage|Files|Addons|Backups|Settings)$/.test(el.textContent.trim()));
    return nav || /RESTART|START/i.test(t);
}"""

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

JS_EXPIRY = """() => {
    const m = document.body.innerText.match(/Your server (?:is expiring|expires) in[^\\n]*/i);
    return m ? m[0].trim() : "";
}"""

JS_CLAIM_LINKS = """() => {
    // 新版按钮文案是 "Add 24 Hours (cuty)" / "Add 32 Hours"，老版是 "Claim 24 Hours"
    const links = [...document.querySelectorAll("a")].filter(a =>
        a.offsetParent !== null && /^(Add|Claim)\\s+\\d+\\s*Hours?/i.test(a.textContent.trim())
    );
    return links.map(a => a.getAttribute("href")).filter(Boolean);
}"""


async def find_handle(page, js, arg=None):
    """用 JS 找元素，返回 ElementHandle 或 None。"""
    handle = await page.evaluateHandle(js, arg) if arg is not None else await page.evaluateHandle(js)
    element = handle.asElement()
    if element is None:
        await handle.dispose()
        return None
    return element


async def wait_for(page, js, timeout=30000, poll=1000):
    """轮询 JS 直到返回真值，返回该值；超时返回 None。"""
    waited = 0
    while waited < timeout:
        val = await page.evaluate(js)
        if val:
            return val
        await asyncio.sleep(poll / 1000)
        waited += poll
    return None


async def main():
    from pyppeteer import launch

    if not PELLA_COOKIE:
        print("缺少 PELLA_COOKIE")
        sys.exit(2)

    browser = await launch(
        headless=True,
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

        # 打开服务器页确认登录态：未登录会被重定向走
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

        # ---- 服务器详情页：读剩余时间，找可领取的链接 ----
        print("打开服务器页", SERVER_URL)
        await page.goto(SERVER_URL, {"waitUntil": "networkidle2", "timeout": 60000})
        await asyncio.sleep(3)
        expiry_before = await page.evaluate(JS_EXPIRY) or ""
        print("领取前剩余时间:", expiry_before)
        links = await page.evaluate(JS_CLAIM_LINKS)
        print("找到可领取的链接:", len(links), links)
        if not links:
            msg = (
                "🇫🇷 Pella 续期通知\n"
                "⏳ 暂无可领取的链接（两条都已领过或未刷新）\n"
                f"⏱ 剩余时间：{short_expiry(expiry_before)}\n"
                "🖥️ 服务器 pella-node 仍在运行，下次定时再试。"
            )
            print(msg)
            tg_send(msg)
            return

        # ---- 逐条领取 ----
        for href in links:
            url = href if href.startswith("http") else "https://www.pella.app" + href
            print("领取:", url)
            await page.goto(url, {"waitUntil": "networkidle2", "timeout": 60000})
            ok = await wait_for(
                page,
                "() => document.body.innerText.includes('Server renewed succesfully')",
                timeout=30000,
            )
            if ok:
                claimed += 1
                print("领取成功")
            else:
                txt = (await page.evaluate("() => document.body.innerText"))[:300]
                print("领取未确认成功，页面文字:", txt)

        # ---- 回详情页读新的剩余时间 ----
        await page.goto(SERVER_URL, {"waitUntil": "networkidle2", "timeout": 60000})
        await asyncio.sleep(3)
        expiry_after = await page.evaluate(JS_EXPIRY) or ""
        print("领取后剩余时间:", expiry_after)

        # ---- 领完点 RESTART 重启一次，否则节点不恢复 ----
        restarted = False
        restart_note = ""
        if claimed > 0:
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

        if claimed == 0:
            msg = (
                "🇫🇷 Pella 续期通知\n"
                "⚠️ 有可领取的链接，但广告页需人工点击/过盾，本次未领到\n"
                f"⏱ 剩余时间：{short_expiry(expiry_before)} → {short_expiry(expiry_after)}\n"
                "🖥️ 服务器 pella-node 仍在运行。"
            )
        else:
            msg = (
                "🇫🇷 Pella 续期通知\n"
                f"✅ 续期成功：领取 {claimed} 条链接\n"
                f"⏱ 剩余时间：{short_expiry(expiry_before)} → {short_expiry(expiry_after)}\n"
                f"{restart_note}\n"
                "🖥️ 服务器 pella-node 仍在运行。"
            )
        print(msg)
        tg_send(msg)
    finally:
        await browser.close()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())

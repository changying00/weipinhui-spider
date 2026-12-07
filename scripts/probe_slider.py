"""单次拖动 + 全量网络监控：看清 SDK 校验请求与结果
使用假账号（13800138000 / Test123456）"""
import asyncio
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import vip_login_huadong as m  # noqa: E402

URL = 'https://passport.vip.com/login?src=https%3A%2F%2Fwww.vip.com%2F'
t0 = time.time()


def log(*a):
    msg = ' '.join(str(x) for x in a)
    try:
        print(f'[{time.time() - t0:6.1f}s]', msg)
    except UnicodeEncodeError:
        print(f'[{time.time() - t0:6.1f}s]', msg.encode('ascii', 'replace').decode())


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(viewport={'width': 1080, 'height': 1280})
        page = await context.new_page()

        images = []

        def on_request(req):
            if req.method == 'POST' and 'captcha-pc.vip.com' in req.url:
                try:
                    data = req.post_data or ''
                except Exception:
                    data = '?'
                if '/check' in req.url:
                    log('REQ CHECK 全文:', data)
                else:
                    log('REQ POST', req.url[:80], 'data=', data[:300])

        async def on_response(resp):
            url = resp.url
            interesting = ('getImage' in url or 'getURL' in url or '/check' in url
                           or 'postLogin' in url)
            if not interesting:
                return
            try:
                body = await resp.body()
            except Exception:
                body = b''
            text = body.decode('utf-8', 'replace').replace('\n', ' ')
            if 'getImage' in url:
                log('RESP', resp.status, url[:60], f'{len(body)}B')
            elif 'postLogin' in url or 'getURL' in url or '/check' in url:
                log('RESP 全文', resp.status, url[:60], '->', text)
            if 'getImage' in url and body and not any(i['url'] == url for i in images):
                images.append({'url': url, 'body': body})

        page.on('request', on_request)
        page.on('response', on_response)

        await page.goto(URL, wait_until='domcontentloaded', timeout=60000)
        await page.wait_for_timeout(2500)
        await page.locator('div.J-tab-nav-item[data-current-item="form"]').click()
        await page.wait_for_timeout(800)
        await page.get_by_placeholder('手机号/用户名/绑定邮箱').fill('13800138000')
        await page.locator('input#J_login_pwd').fill('Test123456')
        agree = page.locator('#J_login_agree')
        if not await agree.is_checked():
            await page.locator('label[for="J_login_agree"]').first.click()
        await page.locator('button#J_login_submit').click()
        log('已提交登录，等验证码')

        for _ in range(30):
            await page.wait_for_timeout(1000)
            if await page.locator('[class*="vipsc"]').count():
                break

        rect = await page.evaluate("""() => {
            const t = document.querySelector('[class*="vipsc_rslider_track"]');
            const r = t && t.getBoundingClientRect();
            return r ? [r.left, r.top, r.width, r.height] : null;
        }""")
        if rect:
            tx, ty = rect[0] + 40, rect[1] + rect[3] / 2
            await page.mouse.move(tx - 100, ty - 100, steps=8)
            await page.mouse.move(tx, ty, steps=8)
            await page.wait_for_timeout(1200)

        # 识别
        distance = await m.solve_slider(page, images)
        handle = await m.find_drag_handle(page)
        box = await handle.bounding_box()
        log('拖动距离:', round(distance, 1), '按钮盒:', box)

        # 单次拖动（计算出的距离），上传前截图
        start_x = box['x'] + box['width'] / 2
        start_y = box['y'] + box['height'] / 2
        await page.mouse.move(start_x, start_y, steps=5)
        await page.wait_for_timeout(300)
        await page.mouse.down()
        await page.wait_for_timeout(150)
        for x in m.make_track(distance):
            await page.mouse.move(start_x + x, start_y)
            await page.wait_for_timeout(random_ms())
        await page.wait_for_timeout(400)
        await page.screenshot(path='data/probe_before_up.png')
        await page.mouse.up()
        log('已松开鼠标')

        await page.wait_for_timeout(1200)
        await page.screenshot(path='data/probe_after_up.png')
        state = await page.evaluate("""() => {
            const t = document.querySelector('[class*="vipsc_rslider_toast"]');
            const pz = document.querySelector('img[class*="vipsc_rslider_puzzle"]');
            const btn = document.querySelector('[class*="vipsc_rslider_btn"]');
            return {
                toast: t ? t.className + ' | ' + t.textContent.trim() : '',
                pzLeft: pz ? pz.style.left : null,
                btnLeft: btn ? btn.style.left : null,
            };
        }""")
        log('状态:', state)
        await page.wait_for_timeout(3000)
        await browser.close()


def random_ms():
    import random
    return random.randint(8, 22)


asyncio.run(main())

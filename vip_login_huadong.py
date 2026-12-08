import asyncio
import math
import os
import random
from pathlib import Path

import cv2
import ddddocr
import numpy as np
from playwright.async_api import async_playwright

DATA_DIR = Path(__file__).parent / 'data'


async def human_pause(page, low=300, high=800):
    """随机停一下，模拟人操作之间的间隔（固定 sleep 反而有规律）"""
    await page.wait_for_timeout(random.randint(low, high))


async def human_type(locator, text):
    """逐字输入、对数正态节奏（偶尔停顿），代替固定 100ms 的机械输入。"""
    await locator.click(delay=random.randint(60, 150))
    for char in str(text):
        await locator.press_sequentially(char, delay=0)
        delay = min(0.55, max(0.04, random.lognormvariate(math.log(0.11), 0.45)))
        await asyncio.sleep(delay)
        if random.random() < 0.045:
            await asyncio.sleep(random.uniform(0.3, 0.9))


def crop_by_alpha(data: bytes):
    """从透明 PNG 里裁出滑块本体，返回 (裁剪后的图片字节, 裁剪框)"""
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None or img.ndim < 3 or img.shape[2] < 4:
        return data, None
    ys, xs = np.where(img[:, :, 3] > 0)
    if len(xs) == 0:
        return data, None
    x1, y1, x2, y2 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
    ok, buf = cv2.imencode('.png', img[y1:y2 + 1, x1:x2 + 1])
    return buf.tobytes(), (x1, y1, x2, y2)


def locate_notch(bg_img, mask):
    """用滑块轮廓（mask）在背景的暗色区域里找拼图缺口，返回 (score, x, y)"""
    if bg_img.ndim == 3 and bg_img.shape[2] == 4:
        bg_img = bg_img[:, :, :3]
    gray = cv2.cvtColor(bg_img, cv2.COLOR_BGR2GRAY) if bg_img.ndim == 3 else bg_img

    best = (0.0, 0, 0)
    for th in (70, 90, 110, 130):
        dark = (gray < th).astype(np.float32)
        res = cv2.matchTemplate(dark, mask, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        if score > best[0]:
            best = (float(score), int(loc[0]), int(loc[1]))
    return best


def find_notch_blob(gray, piece_w, piece_h, piece_y):
    """缺口是背景上的实心暗色拼图形状：找尺寸≈滑块、y≈滑块、填充率高的暗色连通域
    返回 (x, y, 描述) 或 None"""
    best = None
    for th in (70, 85, 100, 115, 130):
        n, _labels, stats, _ = cv2.connectedComponentsWithStats((gray < th).astype(np.uint8), 8)
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if not (0.65 * piece_w <= w <= 1.5 * piece_w and
                    0.65 * piece_h <= h <= 1.5 * piece_h):
                continue
            fill = area / float(w * h)
            if fill < 0.45:
                continue
            dy = abs((y + h / 2.0) - (piece_y + piece_h / 2.0))
            if dy > max(8.0, 0.6 * piece_h):
                continue
            score = fill - 0.02 * dy - 0.01 * (abs(w - piece_w) + abs(h - piece_h))
            if best is None or score > best[0]:
                best = (score, int(x), int(y), f'th={th} {w}x{h} fill={fill:.2f} dy={dy:.1f}')
    if best is None:
        return None
    return best[1], best[2], best[3]


async def solve_slider(page, captured=None) -> float:
    """识别滑块验证码，返回页面坐标下需要拖动的距离（CSS 像素）
    原理：滑块是带透明轮廓的 PNG，缺口是背景上的深色拼图剪影 ->
    用滑块 alpha 轮廓匹配背景暗色区域（比 ddddocr 边缘匹配更准）
    """
    captured = captured or []
    DATA_DIR.mkdir(exist_ok=True)

    # 元素几何信息（背景 canvas + 滑块 img）
    info = await page.evaluate("""() => {
        const bg = document.querySelector('canvas[class*="vipsc_rslider_bg_img"]');
        const pz = document.querySelector('img[class*="vipsc_rslider_puzzle"]');
        const r1 = bg.getBoundingClientRect(), r2 = pz.getBoundingClientRect();
        return {
            bg_natural: [bg.width, bg.height],
            bg_rect: [r1.left, r1.top, r1.width, r1.height],
            pz_natural: [pz.naturalWidth, pz.naturalHeight],
            pz_rect: [r2.left, r2.top, r2.width, r2.height],
            src: pz.src,
        };
    }""")
    print('元素信息:', info)

    # 滑块图：优先用网络监听捕获的响应体（服务器慢，避免二次请求），没有就重新下载
    piece_bytes = None
    for item in captured:
        if item['url'] == info['src']:
            piece_bytes = item['body']
            print('使用捕获的滑块原图')
            break
    if not piece_bytes:
        print('未捕获到滑块原图，重新请求 src')
        piece_bytes = await (await page.request.get(info['src'])).body()
    (DATA_DIR / 'captcha_debug_piece_raw.png').write_bytes(piece_bytes)

    # 背景图：canvas 截图（截图前先隐藏滑块图层），尺寸与页面显示一致
    box = await page.locator('canvas[class*="vipsc_rslider_bg_img"]').bounding_box()
    if box is None:
        raise RuntimeError('取不到 canvas 位置')
    await page.evaluate(
        "document.querySelector('img[class*=\"vipsc_rslider_puzzle\"]').style.visibility = 'hidden'")
    await page.wait_for_timeout(100)
    bg_bytes = await page.screenshot(clip=box)
    await page.evaluate(
        "document.querySelector('img[class*=\"vipsc_rslider_puzzle\"]').style.visibility = ''")
    (DATA_DIR / 'captcha_debug_bg.png').write_bytes(bg_bytes)
    bg_img = cv2.imdecode(np.frombuffer(bg_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if bg_img is None:
        raise RuntimeError('背景截图解码失败')

    # 滑块：解码 + alpha 轮廓裁剪
    piece_img = cv2.imdecode(np.frombuffer(piece_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if piece_img is None:
        raise RuntimeError('滑块图解码失败')
    print('滑块图 shape:', piece_img.shape, '背景图 shape:', bg_img.shape)

    crop_box = None
    if piece_img.ndim == 3 and piece_img.shape[2] == 4:
        ys, xs = np.where(piece_img[:, :, 3] > 0)
        if len(xs):
            x1, y1, x2, y2 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
            crop_box = (x1, y1, x2, y2)
            piece_img = piece_img[y1:y2 + 1, x1:x2 + 1]
    (DATA_DIR / 'captcha_debug_piece_crop.png').write_bytes(
        cv2.imencode('.png', piece_img)[1].tobytes())
    print('滑块裁剪框(原图坐标):', crop_box)

    # 尺度统一：滑块自然尺寸 -> 页面 CSS -> 背景图像素
    pz_scale = (info['pz_rect'][2] / info['pz_natural'][0]) if info['pz_natural'][0] else 1.0
    bg_scale = info['bg_rect'][2] / bg_img.shape[1]
    match_scale = pz_scale / bg_scale

    # 滑块轮廓 mask（有 alpha 用 alpha，没有就退回 ddddocr）
    if crop_box is not None:
        mask = (piece_img[:, :, 3] > 0).astype(np.uint8) * 255
    else:
        g = cv2.cvtColor(piece_img[:, :, :3] if piece_img.ndim == 3 else piece_img, cv2.COLOR_BGR2GRAY)
        mask = (g < 250).astype(np.uint8) * 255  # 近似：非纯白区域视为滑块
    if abs(match_scale - 1.0) > 0.02:
        mask = cv2.resize(mask, None, fx=match_scale, fy=match_scale,
                          interpolation=cv2.INTER_NEAREST)
        print(f'滑块轮廓缩放 {match_scale:.3f} 倍')

    # 缺口定位：优先找"实心暗色块"（缺口是纯色拼图剪影，尺寸≈滑块、y≈滑块）
    bg_rect, pz_rect = info['bg_rect'], info['pz_rect']
    gray = cv2.cvtColor(bg_img[:, :, :3] if bg_img.ndim == 3 else bg_img, cv2.COLOR_BGR2GRAY)
    blob = find_notch_blob(gray,
                           pz_rect[2] / bg_scale,
                           pz_rect[3] / bg_scale,
                           (pz_rect[1] - bg_rect[1]) / bg_scale)
    if blob:
        notch_x, notch_y, desc = blob
        print(f'暗色块定位: 缺口=({notch_x},{notch_y}), {desc}')
    else:
        mask_f = (mask > 0).astype(np.float32)
        score, notch_x, notch_y = locate_notch(bg_img, mask_f)
        print(f'轮廓匹配兜底: score={score:.3f}, 缺口=({notch_x},{notch_y})')
        if score < 0.15:
            ocr = ddddocr.DdddOcr(det=False, ocr=False, show_ad=False)
            res = ocr.slide_match(
                cv2.imencode('.png', piece_img)[1].tobytes(), bg_bytes, simple_target=True)
            notch_x, notch_y = res['target'][0], res['target'][1]
            print('ddddocr 兜底匹配:', res)

    # 缺口在画布坐标系里的目标位置（CSS px，相对图片区左边缘）
    bg_rect, pz_rect = info['bg_rect'], info['pz_rect']
    target_left = notch_x * bg_scale
    piece_left0 = (pz_rect[0] - bg_rect[0]) + (crop_box[0] * pz_scale if crop_box else 0)
    print(f'缺口目标位置(相对图片区) x={target_left:.1f}, 滑块初始 x={piece_left0:.1f}, '
          f'拼图需移动 {target_left - piece_left0:.1f}px')

    # 可视化
    vis = bg_img.copy()
    if vis.ndim == 3 and vis.shape[2] == 4:
        vis = vis[:, :, :3]
    cv2.rectangle(vis, (notch_x, notch_y),
                  (notch_x + mask.shape[1], notch_y + mask.shape[0]), (0, 0, 255), 2)
    cv2.imwrite(str(DATA_DIR / 'captcha_debug_match.png'), vis)
    return target_left


async def find_drag_handle(page):
    """找拖动条上的滑块按钮（这个 SDK 的类名没文档，用候选选择器兜底）"""
    candidates = [
        '.vipsc_rslider_btn',
        '[class*="vipsc_rslider"][class*="btn"]',
        '[class*="vipsc_rslider"][class*="handle"]',
        '[class*="vipsc_rslider"][class*="block"]',
    ]
    for sel in candidates:
        loc = page.locator(sel)
        count = await loc.count()
        for i in range(count):
            item = loc.nth(i)
            try:
                # 用布局盒判断，不用 Playwright 的 is_visible（这个面板上判定不可靠）
                box = await item.bounding_box()
                if box and box['width'] > 0 and box['height'] > 0:
                    print(f'拖动按钮: {sel} -> {await item.get_attribute("class")}')
                    return item
            except Exception:
                pass

    # 找不到就把页面上所有相关元素打出来，方便补选择器
    dump = await page.evaluate("""() => [...document.querySelectorAll('[class*="vipsc_rslider"]')]
        .map(e => ({tag: e.tagName, cls: e.className,
                    w: Math.round(e.getBoundingClientRect().width),
                    h: Math.round(e.getBoundingClientRect().height),
                    visible: e.offsetParent !== null}))""")
    print('没找到拖动按钮，页面上的 vipsc_rslider 元素：')
    for d in dump:
        print('   ', d)
    return None


async def drag_slider(page, handle, target_left: float):
    """按住滑块按钮，把拼图拖到 target_left（相对图片区左边缘的 CSS px）

    注意：SDK 里 拼图.left = il + 按钮位移 × scaleRatio × ss，拼图不是 1:1 跟随按钮。
    这里先拖一小段实测倍率，再按倍率补足剩余距离，避免依赖内部参数推算。
    """
    box = await handle.bounding_box()
    if box is None:
        raise RuntimeError('拖动按钮不可见')
    # 起点在按钮内部随机偏移，不要每次都在正中心
    start_x = box['x'] + box['width'] * random.uniform(0.30, 0.70)
    start_y = box['y'] + box['height'] * random.uniform(0.35, 0.65)

    geom = await page.evaluate("""() => {
        const track = document.querySelector('[class*="vipsc_rslider_track"]');
        const btn = document.querySelector('[class*="vipsc_rslider_btn"]');
        const pz = document.querySelector('img[class*="vipsc_rslider_puzzle"]');
        return {
            max_w: (track && btn) ? track.offsetWidth - btn.offsetWidth : 0,
            il: pz ? parseFloat(pz.style.left || '0') : 0,
        };
    }""")
    max_w = geom['max_w'] or 254
    il = geom['il']

    # 先移到按钮附近，再落点；不要瞬移
    await page.mouse.move(
        start_x - random.uniform(20, 80),
        start_y - random.uniform(10, 50),
        steps=random.randint(4, 8),
    )
    await human_pause(page, 120, 320)
    await page.mouse.move(start_x, start_y, steps=random.randint(2, 5))
    await human_pause(page, 150, 380)
    await page.mouse.down()
    await human_pause(page, 90, 240)

    # 先走一小段，实测「按钮位移 -> 拼图位移」倍率（分步发事件，每步都有间隔）
    probe = random.uniform(35, 55)
    probe_steps = random.randint(4, 8)
    for index in range(1, probe_steps + 1):
        await page.mouse.move(
            start_x + probe * index / probe_steps,
            start_y + random.uniform(-1.0, 1.0),
        )
        await page.wait_for_timeout(random.randint(10, 28))
    await page.wait_for_timeout(random.randint(90, 160))
    left_now = await page.evaluate(
        "(() => { const e = document.querySelector('img[class*=\"vipsc_rslider_puzzle\"]');"
        " return e ? parseFloat(e.style.left || '0') : null; })()")

    factor = 1.0
    if left_now is not None and probe > 0:
        factor = (left_now - il) / probe
    if not (0.1 <= factor <= 5.0):
        print(f'位移倍率异常 {factor:.2f}，按 1.0 处理')
        factor = 1.0
    print(f'拼图位移倍率 {factor:.3f}（探测 {probe:.1f}px，拼图到 {left_now}px）')

    cur_left = left_now if left_now is not None else il + probe * factor
    total = probe + (target_left - cur_left) / factor
    total = max(0.0, min(total, max_w - 0.5))
    print(f'按钮目标位移 {total:.1f}px（上限 {max_w}px）')

    # 从 probe 位置缓动到 total（先略过冲，再回拉）
    remain = total - probe
    if abs(remain) >= 1:
        steps = max(6, int(abs(remain) / 5))
        for i in range(1, steps + 1):
            t = i / steps
            x = probe + remain * (1 - (1 - t) ** 3)
            await page.mouse.move(start_x + x, start_y + random.uniform(-1.2, 1.2))
            await page.wait_for_timeout(random.randint(9, 26))

        overshoot = 0.0
        if total < max_w - 8 and random.random() < 0.55:
            overshoot = random.uniform(2.0, 6.0)
            await page.mouse.move(
                start_x + total + overshoot,
                start_y + random.uniform(-1.0, 1.0),
            )
            await human_pause(page, 70, 180)
            await page.mouse.move(
                start_x + total,
                start_y + random.uniform(-1.0, 1.0),
            )
            await page.wait_for_timeout(random.randint(40, 110))

    await human_pause(page, 220, 520)
    await page.mouse.up()
    await page.wait_for_timeout(random.randint(80, 220))


async def slider_verify(page, captured=None, max_attempts: int = 1) -> bool:
    """识别 + 拖动 + 判断结果。默认只尝试 1 次，失败不刷新、不重试。"""
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        try:
            target_left = await solve_slider(page, captured)
        except Exception as e:
            print(f'第 {attempt} 次：识别失败 {type(e).__name__}: {e}')
            return False
        if target_left <= 5:
            print(f'第 {attempt} 次：目标位置异常 {target_left:.1f}px')
            return False

        handle = await find_drag_handle(page)
        if handle is None:
            return False

        await drag_slider(page, handle, target_left)
        await page.wait_for_timeout(random.randint(1200, 1800))

        toast_cls = await page.evaluate(
            """() => { const t = document.querySelector('[class*="vipsc_rslider_toast"]');
                      return t ? t.className : ''; }""")
        print(f'第 {attempt} 次结果 toast: {toast_cls}')
        if 'toast_success' in toast_cls and 'show' in toast_cls:
            return True

        # 面板消失也视为通过（验证通过后可能直接关闭面板/跳转登录）
        if await page.locator('img[class*="vipsc_rslider_puzzle"]').count() == 0:
            print('验证码面板已消失，视为通过')
            return True

        # 默认只尝试 1 次：失败不刷新、不重试，避免连续挑战放大风险
        if attempt >= max(1, int(max_attempts)):
            print('验证码未通过，按策略停止（不刷新、不重试）')
            break

        # 失败：刷新验证码，等新图加载后再重试
        refresh = page.locator('[class*="vipsc_rslider_img_refresh"]')
        if await refresh.count() > 0:
            old_src = await page.evaluate(
                "(() => { const e = document.querySelector('img[class*=\"vipsc_rslider_puzzle\"]');"
                " return e ? e.src : ''; })()")
            await refresh.first.click()
            print('已点击刷新，等待新验证码...')
            new_src = old_src
            for _ in range(15):
                await page.wait_for_timeout(1000)
                new_src = await page.evaluate(
                    "(() => { const e = document.querySelector('img[class*=\"vipsc_rslider_puzzle\"]');"
                    " return e ? e.src : ''; })()")
                if new_src and new_src != old_src:
                    break
            print('新验证码 src:', (new_src or '')[:80])
            # 鼠标保持在滑块条上，确保图片区展开
            rect = await page.evaluate("""() => {
                const t = document.querySelector('[class*="vipsc_rslider_track"]');
                const r = t && t.getBoundingClientRect();
                return r ? [r.left, r.top, r.width, r.height] : null;
            }""")
            if rect:
                await page.mouse.move(rect[0] + 40, rect[1] + rect[3] / 2, steps=5)
            await human_pause(page, 800, 1500)
    return False


async def main():
    async with async_playwright() as p:
        # 测试脚本也用真实 Chrome，不用 bundled Chromium
        browser = await p.chromium.launch(
            headless=False,
            channel='chrome',
            args=['--disable-blink-features=AutomationControlled'],
            ignore_default_args=['--enable-automation'],
        )
        context = await browser.new_context(
            no_viewport=True,
            locale='zh-CN',
            timezone_id='Asia/Shanghai',
        )
        # 创建页面
        page = await context.new_page()

        # 监听验证码图片请求，把响应体缓存下来（服务器很慢，识别时直接复用，不再二次请求）
        captcha_images = []

        async def on_response(resp):
            url = resp.url
            if 'captcha-pc.vip.com' not in url:
                return
            try:
                body = await resp.body()
            except Exception:
                body = b''
            print(f'[captcha-pc] {resp.status} {len(body)}B {url[:130]}')
            if 'getImage' in url and body and not any(it['url'] == url for it in captcha_images):
                captcha_images.append({'url': url, 'body': body})
                print(f'  捕获验证码图片: {resp.status} {len(body)} bytes')

        def on_request_failed(req):
            if 'captcha-pc.vip.com' in req.url:
                print('[captcha-pc 请求失败]', req.url[:130], req.failure)

        page.on('response', on_response)
        page.on('requestfailed', on_request_failed)

        # 前往页面
        try:
            await page.goto('https://passport.vip.com/login?src=https%3A%2F%2Fwww.vip.com%2F',
                            wait_until='load')
            # 点击账号密码登录
            await page.locator('div.J-tab-nav-item[data-current-item="form"]').click(delay=random.randint(80, 100))

            # 输入账号信息
            user_input = page.get_by_placeholder('手机号/用户名/绑定邮箱')
            pwd_input = page.locator('input#J_login_pwd')

            # 账号密码从环境变量读取（独立测试脚本，默认用假账号触发验证码）
            await human_type(user_input, os.getenv('VIP_USERNAME', '13800138000'))
            await human_pause(page)
            await human_type(pwd_input, os.getenv('VIP_PASSWORD', 'Test123456'))
            await human_pause(page)
            # 协议按钮（登录表单的同意协议，默认未勾选）
            agree = page.locator('#J_login_agree')
            if not await agree.is_checked():
                await page.locator('label[for="J_login_agree"]').first.click(delay=random.randint(80, 100))
            print('协议已勾选:', await agree.is_checked())
            # 登录按钮
            login_in = page.locator('button#J_login_submit')
            await login_in.click(delay=random.randint(80, 100))
            await page.wait_for_timeout(800)
            # 表单如果被拦截，会显示提示文字
            form_tip = await page.evaluate(
                "() => [...document.querySelectorAll('.J_form_tip')].map(e => e.textContent.trim()).filter(Boolean).join(' | ')")
            if form_tip:
                print('表单提示:', form_tip)

            # 等验证码控件出现（点击登录后才动态创建，最长等 120 秒）
            print('等待验证码控件...')
            attached = False
            for i in range(60):
                if await page.locator('[class*="vipsc_rslider_track"]').count() > 0:
                    attached = True
                    break
                if i and i % 10 == 0:
                    print(f'  已等待 {i * 2} 秒...')
                await page.wait_for_timeout(2000)
            if not attached:
                print('等待验证码控件超时')
                await page.screenshot(path=str(DATA_DIR / 'debug_captcha_timeout.png'))
                info = await page.evaluate("""() => {
                    const els = [...document.querySelectorAll('[class*="vipsc"]')];
                    return {
                        url: location.href,
                        vipsc_count: els.length,
                        first: els.slice(0, 10).map(e =>
                            e.tagName + '.' + e.className),
                        body_snippet: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 300),
                    };
                }""")
                print('页面状态:', info)
                return
            print('验证码控件已出现，已捕获图片:', len(captcha_images), '张')

            # 悬停滑块条，展开验证码图片区
            rect = await page.evaluate("""() => {
                const t = document.querySelector('[class*="vipsc_rslider_track"]');
                const r = t && t.getBoundingClientRect();
                return r ? [r.left, r.top, r.width, r.height] : null;
            }""")
            if rect:
                tx, ty = rect[0] + 40, rect[1] + rect[3] / 2
                await page.mouse.move(tx - 100, ty - 100, steps=8)
                await page.mouse.move(tx, ty, steps=8)
                print('已悬停滑块条，展开图片区')
            await page.wait_for_timeout(1200)

            # 等拼图元素挂载
            try:
                await page.wait_for_selector('img[class*="vipsc_rslider_puzzle"]',
                                             state='attached', timeout=30000)
                print('拼图元素已挂载')
            except Exception as e:
                print('等待拼图元素超时:', type(e).__name__)
                await page.screenshot(path=str(DATA_DIR / 'debug_captcha_timeout.png'))
                return
            await page.wait_for_timeout(500)

            # 识别 + 拖动验证
            passed = await slider_verify(page, captcha_images)
            print('滑块验证通过' if passed else '滑块验证未通过')

            if passed:
                # 验证码通过后，再次点击“登录”按钮提交登录
                await human_pause(page, 500, 1000)
                try:
                    await login_in.click(delay=random.randint(80, 100))
                    print('验证码已通过，已再次点击登录，等待登录结果...')
                except Exception as e:
                    print('再次点击登录失败（可能已自动提交）:', type(e).__name__)
                try:
                    await page.wait_for_url('**/www.vip.com/**', timeout=20000)
                    print('登录成功，已跳转:', page.url[:100])
                except Exception:
                    print('未检测到跳转，当前 URL:', page.url[:100])
                await page.wait_for_timeout(1500)
                await page.screenshot(path=str(DATA_DIR / 'login_result.png'))
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())

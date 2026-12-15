import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vip_stealth import launch_cloak_browser  # noqa: E402

URL = 'https://passport.vip.com/login?src=https%3A%2F%2Fwww.vip.com%2F%3Ftfs_fp_token%3DcwEAAzVqMawEjqbYk9p_uQZDAoKk6pbLE4OLL42GypFgNL68MeHdCKXTW0j-piCo7nocz5nOgiI6CkgpWc0UkDiV4t7YqGE%26wq%3D1%26waken_from%3Dweixiangke%26waken_uuid%3D1796619841691_d863093427d90bcd%26chanTag%3D6a3a10924df88ee933df88a06f4c50be%26app_no_failed%3D1%26nchl_param%3Dshare%26auto_wakeup%3D1%26tra_from%3Dtra%253AC01V4n18slj06d52%253A%2540_%25401796619840538%253Amig_code%253A6a3a10924df88ee933df88a06f4c50be%253Aac014n18sl000036bzr5y311ylrmhzfx%26st_name%3Dmst_tfs_punish_login'


async def main():
    browser = await launch_cloak_browser(headless=True)
    try:
        page = await browser.new_page()
        try:
            await page.goto(URL, wait_until='domcontentloaded', timeout=60000)
        except Exception as e:
            print('goto 未完成，继续检查当前页面:', type(e).__name__)
        await page.wait_for_timeout(5000)
        print('URL:', page.url)

        html = await page.content()
        print('页面长度:', len(html))
        print('vipsc_rsilder 出现次数:', html.count('vipsc_rsilder'))
        print('J_login_submit 出现次数:', html.count('J_login_submit'))
        open('data/login_probe.html', 'w', encoding='utf-8').write(html)

        # 切到"账户登录"tab
        try:
            await page.locator('div.J-tab-nav-item[data-current-item="form"]').click(timeout=5000)
            await page.wait_for_timeout(1500)
            html2 = await page.content()
            open('data/login_probe_form.html', 'w', encoding='utf-8').write(html2)
            print('切换账号tab后 vipsc_rsilder 次数:', html2.count('vipsc_rsilder'))

            # 协议 label 和 checkbox 的现状
            info = await page.evaluate("""() => {
                const form = document.querySelector('#J_login_form');
                const cbs = [...document.querySelectorAll('#J_login_form input[type=checkbox]')]
                    .map(c => ({id: c.id, checked: c.checked, cls: c.className}));
                return {cbs};
            }""")
            print('checkbox 状态:', info)
        except Exception as e:
            print('切换tab失败:', e)

        await page.screenshot(path='data/login_probe.png', full_page=False)
    finally:
        await browser.close()


asyncio.run(main())

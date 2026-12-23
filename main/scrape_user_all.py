# -*- coding: utf-8 -*-
"""
抖音用户主页批量抓取工具

流程：
  1. 默认从配置表 YOUDAO_NOTE_URL 指定的有道云笔记分享链接读取抖音用户主页分享链接
     （分享短链）；笔记获取失败时回退读取配置表 LOCAL_URL_FILE 指向的本地文件；
     解析出用户主页地址与 sec_uid
  2. 登录态：优先使用配置库 douyin.db 中已保存的抖音 cookies；
     没有 cookies 或 cookies 失效（或指定 --login / --login-only）时，打开可见浏览器窗口，
     由用户扫码登录，成功后把 cookies 保存回 douyin.db
  3. 后台无头浏览器（注入数据库 cookies）打开用户主页，拦截作品列表接口
     /aweme/v1/web/aweme/post/，持续向下滚动加载，收集主页内全部作品链接：
     视频 -> {DOUYIN_BASE_URL}/video/<aweme_id>
     图文 -> {DOUYIN_BASE_URL}/note/<aweme_id>
     结果写入配置表 USER_WORKS_FILE 指定的文件
  4. 复用 scraper.py 的去重/下载流程（UrlProcessor、BrowserManager、FileStorageManager、
     SyncManager、_scan_dedup_registry 等），以无头模式批量抓取全部作品；
     已抓取过的作品（按 URL 与作品 ID 双重判断）自动跳过
  5. 文件管理按博主名增加一层：抓取期间文件放在配置表 DOWNLOAD_TEMP_DIR 下的
     {博主名}/videos、{博主名}/images，抓取完成后整体移动到配置表 DOUYIN_DIR 下

所有地址/路径（站点地址、笔记地址、本地链接文件、Chrome 路径、临时/最终目录）均从配置表读取。

用法：
  python main/scrape_user_all.py                 # 默认从有道云笔记取链接 -> 采集主页作品 -> 批量抓取
  python main/scrape_user_all.py --login-only    # 只扫码登录并保存 cookies
  python main/scrape_user_all.py --collect-only  # 只采集作品链接
  python main/scrape_user_all.py --from-links    # 跳过主页访问，直接用链接文件批量抓取
  python main/scrape_user_all.py --login         # 强制重新扫码登录
  python main/scrape_user_all.py --max-works 5   # 调试：只处理前 5 个作品
  python main/scrape_user_all.py --note-url ""   # 不使用有道云笔记，改用本地 --source-file

后台静默运行（不弹出控制台窗口）：
  pythonw.exe main/scrape_user_all.py
"""

import os
import sys

# 用 pythonw.exe（无控制台窗口）启动时 stdout/stderr 为 None，
# 重定向到空设备即可；日志统一由 common.logger 的按日文件处理器写入
# logs/YYYY-MM-DD.log（并自动清理 7 天前的旧日志）
if sys.stdout is None or sys.stderr is None:
    _null_stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _null_stream
    if sys.stderr is None:
        sys.stderr = _null_stream

# 后台进程日志重定向到文件时，强制使用 UTF-8，避免 emoji/中文编码失败
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

import argparse
import asyncio
import re
import shutil
import sqlite3
import subprocess
import time
from collections import OrderedDict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from playwright.async_api import async_playwright
from playwright._impl._errors import TargetClosedError

from api.youdao import fetch_note_text
from common.logger import log
from common.utils import normalize_url, scan_existing_md5s
from common.video_dedup import VideoDedupChecker
from common.image_dedup import ImageDedupChecker
from core.browser_manager import BrowserManager
from core.downloader import curl_direct_env
from core.file_storage import FileStorageManager
from core.url_processor import UrlProcessor
from data.db_sync_manager import SyncManager
from data.db_utils import DBUtils, FileLock
from entity.scrape_stats import ScrapeStats

# ============================================================
# 常量
# ============================================================

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

STEALTH_SCRIPT = """
    Object.defineProperty(navigator, 'webdriver', { get: () => false });
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
    Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
"""

# 用户主页作品列表接口
DOUYIN_POST_API = "/aweme/v1/web/aweme/post/"
# 用户主页资料接口（含抖音号 unique_id / short_id，作品列表接口的 author 不含这两项）
DOUYIN_PROFILE_API = "/aweme/v1/web/user/profile/other/"

_DOUYIN_BASE: str | None = None


def _get_config(key: str, default: str = "") -> str:
    """从配置表读取配置项（懒加载，所有地址/路径统一走配置）"""
    try:
        import config
        value = getattr(config, key, None)
        if value is None:
            return default
        return str(value).strip()
    except Exception:
        return default


def _douyin_base() -> str:
    """抖音站点基础地址（配置表 DOUYIN_BASE_URL）"""
    global _DOUYIN_BASE
    if _DOUYIN_BASE is None:
        base = _get_config("DOUYIN_BASE_URL").rstrip("/")
        if not base:
            log("  ⚠️ 配置表未维护 DOUYIN_BASE_URL，无法构造抖音站内地址", "error")
        _DOUYIN_BASE = base
    return _DOUYIN_BASE


def _user_homepage_url(sec_uid: str) -> str:
    """用户主页地址：{DOUYIN_BASE_URL}/user/{sec_uid}"""
    return f"{_douyin_base()}/user/{sec_uid}"


def _work_url(kind: str, aweme_id: str) -> str:
    """作品地址：{DOUYIN_BASE_URL}/{kind}/{aweme_id}（kind: video/note）"""
    return f"{_douyin_base()}/{kind}/{aweme_id}"

# 页面内滚动脚本：优先滚动可滚动的最大容器，同时滚动 window
_SCROLL_DOWN_SCRIPT = """
() => {
    let best = null;
    let bestDelta = 0;
    const nodes = document.querySelectorAll('div, main, section');
    for (const el of nodes) {
        const style = getComputedStyle(el);
        if (/(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 80) {
            const delta = el.scrollHeight - el.clientHeight;
            if (delta > bestDelta) {
                bestDelta = delta;
                best = el;
            }
        }
    }
    const target = best || document.scrollingElement || document.documentElement;
    const before = target.scrollTop;
    target.scrollTop = target.scrollHeight;
    try {
        window.scrollTo(0, document.body.scrollHeight);
    } catch (e) {}
    return {
        tag: target.tagName,
        className: String(target.className || '').slice(0, 80),
        before: before,
        after: target.scrollTop,
        scrollHeight: target.scrollHeight,
        clientHeight: target.clientHeight,
    };
}
"""

# DOM 兜底：只从用户主页「作品」列表容器 [data-e2e="user-post-list"] 内收集作品链接，
# 避免把页面其他区域（推荐/导航等）的链接误当成用户作品
_DOM_LINKS_SCRIPT = """
() => {
    const out = [];
    const seen = new Set();
    const push = (type, id) => {
        if (!id || !/^\\d{15,22}$/.test(id)) return;
        const key = type + ':' + id;
        if (seen.has(key)) return;
        seen.add(key);
        out.push({ type: type, id: id });
    };
    const postList = document.querySelector('[data-e2e="user-post-list"]');
    if (!postList) return out;
    postList.querySelectorAll('a[href]').forEach((a) => {
        const href = a.getAttribute('href') || '';
        const m = href.match(/\\/(video|note)\\/(\\d{15,22})/);
        if (m) push(m[1], m[2]);
    });
    return out;
}
"""


# ============================================================
# 浏览器 / cookies 工具
# ============================================================

def _chrome_path() -> str | None:
    """获取可用的 Chrome 可执行文件路径（配置表 CHROME_PATH）"""
    chrome = _get_config("CHROME_PATH")
    if chrome and Path(chrome).exists():
        return chrome
    if chrome:
        log(f"  ⚠️ 配置的 CHROME_PATH 不存在: {chrome}")
    return None


def _sanitize_cookie(c: dict) -> dict | None:
    """把数据库中的 cookie 转为 Playwright add_cookies 接受的格式"""
    name = c.get("name") or ""
    if not name:
        return None
    cookie = {
        "name": name,
        "value": c.get("value") or "",
        "domain": c.get("domain") or ".douyin.com",
        "path": c.get("path") or "/",
        "secure": bool(c.get("secure")),
        "httpOnly": bool(c.get("httpOnly")),
    }
    same_site_map = {"strict": "Strict", "lax": "Lax", "none": "None"}
    same_site = same_site_map.get(str(c.get("sameSite") or "").strip().lower())
    if same_site:
        cookie["sameSite"] = same_site
    expires = c.get("expires")
    if isinstance(expires, (int, float)) and expires > 0:
        cookie["expires"] = float(expires)
    return cookie


def _prepare_db_cookies(db: DBUtils, domain: str = ".douyin.com") -> list[dict]:
    """读取数据库 cookies，过滤已过期的条目"""
    raw = db.get_cookies(domain)
    result = []
    now = time.time()
    for c in raw:
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires < now:
            continue
        cookie = _sanitize_cookie(c)
        if cookie:
            result.append(cookie)
    return result


def _has_login_cookie(cookies: list[dict]) -> bool:
    """判断 cookies 中是否包含登录态 cookie"""
    names = {c.get("name") for c in cookies if c.get("value")}
    return bool(names & {"sessionid", "sessionid_ss"})


async def _save_context_cookies(db: DBUtils, context, label: str = "") -> list[dict]:
    """把浏览器上下文的抖音 cookies 保存到数据库"""
    raw = await context.cookies(_douyin_base())
    douyin_cookies = [c for c in raw if "douyin" in (c.get("domain") or "")]
    if douyin_cookies:
        db.save_cookies(douyin_cookies)
        log(f"  [{label}] 已保存 {len(douyin_cookies)} 条 cookies 到数据库")
    else:
        log(f"  [{label}] 未获取到任何抖音 cookies")
    return douyin_cookies


async def _launch_context(p, headless: bool, db: DBUtils, max_viewport: bool = False):
    """启动浏览器并创建注入数据库 cookies 的上下文，返回 (browser, context)"""
    launch_kwargs: dict = {
        "headless": headless,
        "args": [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-blink-features=AutomationControlled",
        ],
    }
    if max_viewport:
        launch_kwargs["args"].append("--start-maximized")
    chrome = _chrome_path()
    if chrome:
        launch_kwargs["executable_path"] = chrome
        log(f"  使用浏览器: {chrome}")
    else:
        log("  使用 Playwright 自带浏览器")
    log(f"  Headless: {headless}")
    browser = await p.chromium.launch(**launch_kwargs)
    context = await browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 850},
        locale="zh-CN",
    )
    cookies = _prepare_db_cookies(db)
    if cookies:
        try:
            await context.add_cookies(cookies)
            log(f"  已注入 {len(cookies)} 条数据库 cookies")
        except Exception as e:
            log(f"  ⚠️ 注入数据库 cookies 失败（忽略）: {e}")
    return browser, context


# ============================================================
# 链接解析
# ============================================================

def _extract_share_url(text: str) -> str | None:
    """从文本（如 tmp.txt 分享文案）中提取抖音链接"""
    urls = re.findall(r"https?://[^\s]+", text or "")
    douyin_urls = [
        u.rstrip(".,;:!?）)】]}'\"") for u in urls
        if "douyin.com" in u or "iesdouyin.com" in u
    ]
    return douyin_urls[0] if douyin_urls else None


def _extract_sec_uid(url: str) -> str:
    """从 URL 中提取用户 sec_uid（兼容 /user/、/share/user/、sec_uid= 参数）"""
    if not url:
        return ""
    patterns = [
        r"/user/([A-Za-z0-9_\-]{20,})",
        r"/share/user/([A-Za-z0-9_\-]{20,})",
        r"[?&]sec_uid=([A-Za-z0-9_\-]{20,})",
    ]
    for pattern in patterns:
        m = re.search(pattern, url)
        if m and m.group(1) not in ("self",):
            return m.group(1)
    return ""


def _extract_aweme_id(url: str) -> str:
    """从作品链接中提取作品 aweme_id（兼容 video/note/slides 及 modal_id 参数）"""
    if not url:
        return ""
    for pattern in (
        r"/(?:video|note|slides)/(\d{15,22})",
        r"[?&](?:modal_id|aweme_id)=(\d{15,22})",
    ):
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return ""


def _resolve_redirect_chain(url: str) -> str:
    """用 curl 跟随短链重定向，返回最终 location（或链中带 sec_uid 的地址）"""
    curl = shutil.which("curl.exe") or shutil.which("curl") or "curl"
    try:
        proc = subprocess.run(
            [curl, "-sIL", "--noproxy", "*", "--max-time", "20", "-A", USER_AGENT, url],
            capture_output=True, text=True, timeout=30, encoding="utf-8", errors="ignore",
            env=curl_direct_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        log(f"  ⚠️ 解析短链接失败: {e}")
        return url
    locations = re.findall(r"(?im)^location:\s*(\S+)", proc.stdout or "")
    for loc in locations:
        if _extract_sec_uid(loc):
            return loc
    return locations[-1] if locations else url


def resolve_homepage(target_url: str) -> tuple[str, str]:
    """把分享链接/用户链接解析为 (用户主页地址, sec_uid)"""
    sec_uid = _extract_sec_uid(target_url)
    if not sec_uid:
        resolved = _resolve_redirect_chain(target_url)
        log(f"  短链接跳转: {resolved[:160]}")
        sec_uid = _extract_sec_uid(resolved)
    if sec_uid:
        return _user_homepage_url(sec_uid), sec_uid
    # 无法解析出 sec_uid 时原样返回，交给浏览器打开后再识别
    return target_url, ""


# ============================================================
# 登录
# ============================================================

async def interactive_login(db: DBUtils, timeout: int = 300) -> list[dict]:
    """打开可见浏览器，等待用户扫码登录，成功后保存 cookies 到数据库"""
    log("\n" + "=" * 60)
    log("  需要登录：正在打开浏览器，请用抖音 App 扫码登录")
    log("=" * 60)
    async with async_playwright() as p:
        browser, context = await _launch_context(p, headless=False, db=db, max_viewport=True)
        page = await context.new_page()
        await page.add_init_script(STEALTH_SCRIPT)
        try:
            await page.goto(f"{_douyin_base()}/", wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"  打开抖音首页超时/失败: {e}")
        try:
            await page.bring_to_front()
        except Exception:
            pass
        log(f"  浏览器窗口已打开，等待扫码登录（超时 {timeout} 秒）...")
        deadline = time.time() + timeout
        last_report = time.time()
        logged_in = False
        while time.time() < deadline:
            await asyncio.sleep(2)
            try:
                raw = await context.cookies(_douyin_base())
            except Exception:
                raw = []
            if _has_login_cookie(raw):
                await asyncio.sleep(2)
                try:
                    raw = await context.cookies(_douyin_base())
                except Exception:
                    pass
                if _has_login_cookie(raw):
                    logged_in = True
                    break
            if time.time() - last_report >= 15:
                log("  仍在等待扫码登录...")
                last_report = time.time()
        if not logged_in:
            log("  ⚠️ 等待登录超时，未检测到登录 cookie")
            try:
                await browser.close()
            except Exception:
                pass
            return []
        log("  已检测到登录成功！")
        saved = await _save_context_cookies(db, context, "LOGIN")
        # 等待页面完成登录后的 cookie 刷新
        await asyncio.sleep(3)
        try:
            saved = await _save_context_cookies(db, context, "LOGIN")
        except Exception:
            pass
        try:
            await browser.close()
        except Exception:
            pass
        log("  LOGIN_OK")
        return saved


# ============================================================
# 主页作品采集
# ============================================================

def _extract_author_code(author: dict) -> str:
    """从作者信息中提取抖音号：优先 unique_id，为空则取 short_id（与 metadata.py 规则一致）"""
    if not isinstance(author, dict):
        return ""
    unique_id = str(author.get("unique_id") or "").strip()
    if unique_id:
        return unique_id
    short_id = author.get("short_id")
    if isinstance(short_id, bool) or short_id is None:
        return ""
    if isinstance(short_id, int):
        return str(short_id) if short_id > 0 else ""
    sid = str(short_id).strip()
    if sid.isdigit():
        return sid if int(sid) > 0 else ""
    return sid


def _classify_aweme(aw: dict) -> dict | None:
    """把作品列表接口返回的单条作品转换为 {aweme_id, url, kind, desc, ...}"""
    if not isinstance(aw, dict):
        return None
    aweme_id = str(aw.get("aweme_id") or aw.get("note_id") or "").strip()
    if not aweme_id or not re.fullmatch(r"\d{15,22}", aweme_id):
        return None
    images = aw.get("images") or []
    aweme_type = aw.get("aweme_type")
    media_type = aw.get("media_type")
    is_image = bool(images) or aweme_type == 68
    kind = "note" if is_image else "video"
    author = aw.get("author") or {}
    return {
        "aweme_id": aweme_id,
        "url": _work_url(kind, aweme_id),
        "kind": kind,
        "desc": str(aw.get("desc") or "").replace("\n", " ")[:80],
        "aweme_type": aweme_type,
        "media_type": media_type,
        "image_count": len(images),
        "create_time": aw.get("create_time"),
        "source": "api",
        "author_code": _extract_author_code(author),
        "author_nickname": str(author.get("nickname") or "").strip(),
        "author_sec_uid": str(author.get("sec_uid") or "").strip(),
    }


async def collect_works(
    homepage_url: str,
    db: DBUtils,
    max_works: int = 0,
    max_scrolls: int = 400,
) -> tuple[list[dict], str, str]:
    """后台无头模式打开用户主页，滚动加载并采集全部作品链接。

    返回 (works, author_name, author_code)：
      author_name 为主页博主昵称，author_code 为博主抖音号（unique_id 优先，空则 short_id）。
    """
    log("\n" + "=" * 60)
    log(f"  后台无头模式采集主页作品: {homepage_url}")
    log("=" * 60)
    async with async_playwright() as p:
        browser, context = await _launch_context(p, headless=True, db=db)
        page = await context.new_page()
        await page.add_init_script(STEALTH_SCRIPT)

        post_responses = []
        profile_responses = []

        def _on_response(response):
            if DOUYIN_POST_API in response.url:
                post_responses.append(response)
            elif DOUYIN_PROFILE_API in response.url:
                profile_responses.append(response)

        page.on("response", _on_response)

        try:
            await page.goto(homepage_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"  ⚠️ 打开主页失败: {e}")
            await browser.close()
            return [], ""

        # 等待第一页作品接口返回
        for _ in range(20):
            if post_responses:
                break
            await asyncio.sleep(1)
        await asyncio.sleep(2)

        try:
            page_info = await page.evaluate("""
                () => {
                    const txt = (document.body && document.body.innerText) ? document.body.innerText : '';
                    const hasQr = !!document.querySelector(
                        '#login-panel-new, [id*="login-panel"], [class*="login-panel"], canvas[class*="qr"]'
                    );
                    const hasLoginText = txt.includes('扫码登录') || txt.includes('验证码登录');
                    let authorName = '';
                    const info = document.querySelector('[data-e2e="user-info"]');
                    if (info && info.innerText) {
                        const first = info.innerText.split('\\n').map(s => s.trim()).filter(Boolean)[0] || '';
                        if (first) authorName = first;
                    }
                    if (!authorName) {
                        const h1 = document.querySelector('h1');
                        if (h1) authorName = (h1.innerText || '').trim();
                    }
                    if (!authorName) {
                        const mt = (document.title || '').match(/^(.+?)的抖音/);
                        if (mt) authorName = mt[1].trim();
                    }
                    return {
                        url: window.location.href,
                        title: document.title || '',
                        hasQr: hasQr,
                        hasLoginText: hasLoginText,
                        authorName: authorName,
                        bodyText: txt.slice(0, 200),
                    };
                }
            """)
        except Exception as e:
            log(f"  ⚠️ 读取页面状态失败: {e}")
            page_info = {}
        log(f"  当前页面地址: {page_info.get('url', page.url)}")
        log(f"  页面标题: {page_info.get('title', '')}")
        author_name = (page_info.get("authorName") or "").strip()
        if author_name:
            log(f"  博主昵称: {author_name}")
        if page_info.get("hasQr") or page_info.get("hasLoginText"):
            log("  ⚠️ 页面出现登录/扫码提示，当前 cookies 可能未登录或已失效")

        items: "OrderedDict[str, dict]" = OrderedDict()
        dom_items: "OrderedDict[str, dict]" = OrderedDict()
        processed = 0
        profile_processed = 0
        author_code = ""
        api_batches = 0
        last_has_more = None
        no_new_rounds = 0
        scroll_rounds = 0

        async def _drain_profile_responses() -> None:
            """资料接口：提取博主抖音号（unique_id 优先，空则 short_id）与昵称兜底"""
            nonlocal profile_processed, author_code, author_name
            while profile_processed < len(profile_responses):
                presp = profile_responses[profile_processed]
                profile_processed += 1
                if presp.status != 200:
                    log(f"  [PROFILE] 响应状态 {presp.status}: {presp.url[:140]}")
                    continue
                try:
                    pdata = await presp.json()
                except Exception as e:
                    log(f"  [PROFILE] 解析 JSON 失败: {e}")
                    continue
                user = pdata.get("user") or {}
                pcode = _extract_author_code(user)
                if pcode and not author_code:
                    author_code = pcode
                    log(f"  博主抖音号: {author_code}")
                pnick = str(user.get("nickname") or "").strip()
                if pnick and not author_name:
                    author_name = pnick
                    log(f"  博主昵称(资料接口): {author_name}")

        while scroll_rounds < max_scrolls:
            round_new = 0
            await _drain_profile_responses()
            while processed < len(post_responses):
                resp = post_responses[processed]
                processed += 1
                if resp.status != 200:
                    log(f"  [API] 响应状态 {resp.status}: {resp.url[:140]}")
                    continue
                try:
                    data = await resp.json()
                except Exception as e:
                    log(f"  [API] 解析 JSON 失败: {e}")
                    continue
                api_batches += 1
                last_has_more = data.get("has_more")
                aweme_list = data.get("aweme_list") or []
                batch_new = 0
                for aw in aweme_list:
                    info = _classify_aweme(aw)
                    if not info:
                        continue
                    if info["aweme_id"] not in items:
                        items[info["aweme_id"]] = info
                        batch_new += 1
                round_new += batch_new
                log(
                    f"  [API] 第 {api_batches} 批: 返回 {len(aweme_list)} 条, 新增 {batch_new}, "
                    f"累计 {len(items)} 条, has_more={last_has_more}, "
                    f"max_cursor={data.get('max_cursor')}"
                )
            got_new = round_new

            # DOM 兜底扫描
            try:
                dom_links = await page.evaluate(_DOM_LINKS_SCRIPT)
                for d in dom_links or []:
                    aid = str(d.get("id") or "")
                    if aid and aid not in dom_items:
                        kind = d.get("type") or "video"
                        dom_items[aid] = {
                            "aweme_id": aid,
                            "url": _work_url(kind, aid),
                            "kind": kind,
                            "desc": "",
                            "source": "dom",
                        }
            except Exception:
                pass

            total_now = len(items) + sum(1 for k in dom_items if k not in items)
            if max_works and total_now >= max_works:
                log(f"  已达到 --max-works {max_works}，停止滚动")
                break
            if last_has_more == 0:
                log("  API 返回 has_more=0，已到达全部作品末尾")
                break
            if got_new == 0:
                no_new_rounds += 1
            else:
                no_new_rounds = 0
            if last_has_more is None and no_new_rounds >= 6:
                log(f"  等待 {no_new_rounds} 轮滚动仍无作品接口响应，停止")
                break
            if last_has_more is not None and got_new == 0 and no_new_rounds >= 8:
                log(f"  连续 {no_new_rounds} 轮滚动无新增作品，停止")
                break

            scroll_rounds += 1
            try:
                scroll_info = await page.evaluate(_SCROLL_DOWN_SCRIPT)
                if scroll_rounds <= 3 or scroll_rounds % 10 == 0:
                    log(
                        f"  [滚动 {scroll_rounds}] 容器={scroll_info.get('tag')}."
                        f"{scroll_info.get('className', '')} "
                        f"top {scroll_info.get('before')}->{scroll_info.get('after')} / "
                        f"height {scroll_info.get('scrollHeight')} "
                        f"client {scroll_info.get('clientHeight')}"
                    )
            except Exception:
                pass
            try:
                await page.mouse.move(640, 500)
                await page.mouse.wheel(0, 2200)
            except Exception:
                pass
            await asyncio.sleep(2.0)
            if scroll_rounds % 10 == 0:
                log(f"  ...已滚动 {scroll_rounds} 次，当前作品 {total_now} 条")

        # 滚动结束后再补处理一次资料接口（可能晚于循环结束才返回）
        await _drain_profile_responses()

        # 合并 DOM 兜底结果
        merged = OrderedDict(items)
        dom_added = 0
        for aid, d in dom_items.items():
            if aid not in merged:
                merged[aid] = d
                dom_added += 1
        if dom_added:
            log(f"  DOM 兜底补充 {dom_added} 条接口未覆盖的作品")

        works = list(merged.values())
        if max_works:
            works = works[:max_works]

        # 保存刷新后的 cookies（msToken/ttwid 等）
        try:
            await _save_context_cookies(db, context, "COLLECT")
        except Exception as e:
            log(f"  保存刷新后的 cookies 失败（忽略）: {e}")

        try:
            await browser.close()
        except Exception:
            pass

        video_count = sum(1 for w in works if w.get("kind") == "video")
        note_count = sum(1 for w in works if w.get("kind") == "note")
        log(f"  共采集到 {len(works)} 个作品（视频 {video_count}，图文 {note_count}）")
        return works, author_name, author_code


# ============================================================
# 批量抓取（复用 scraper.py 流程）
# ============================================================

def _is_aweme_processed(db: DBUtils, aweme_id: str) -> bool:
    """按作品 ID 检查历史库中是否已处理过（兼容此前短链接抓取的记录）"""
    if not aweme_id:
        return False
    conn = sqlite3.connect(db.db_file, timeout=10)
    try:
        like = f"%{aweme_id}%"
        for table in ("details_page", "details_page_skipped"):
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE url LIKE ? LIMIT 1", (like,)
            ).fetchone()
            if row:
                return True
        row = conn.execute(
            "SELECT 1 FROM details_page_final_url WHERE final_url LIKE ? OR short_url LIKE ? LIMIT 1",
            (like, like),
        ).fetchone()
        return row is not None
    except Exception:
        return False
    finally:
        conn.close()


def _check_url_in_db(db: DBUtils, url: str) -> str:
    """链接级去重检查，返回已处理原因；返回空字符串表示未处理。

    依次检查：
      1. details_page（成功记录）URL 精确匹配
      2. details_page_skipped（跳过记录）URL 精确匹配
      3. details_page_final_url（长链接映射）精确匹配
      4. 按作品 aweme_id 匹配三张表（兼容短链接/带 query 参数的长链接历史记录）
    """
    normalized = normalize_url(url)
    if db.get_info(normalized):
        return "details_page 已处理"
    if db.get_skipped_info(normalized):
        return "details_page_skipped 已跳过"
    if db.get_by_final_url(normalized):
        return "details_page_final_url 已处理"
    aweme_id = _extract_aweme_id(normalized)
    if aweme_id and _is_aweme_processed(db, aweme_id):
        return "作品ID历史记录已处理"
    return ""


def filter_pending_urls(db: DBUtils, url_list: list[str]) -> tuple[list[str], int]:
    """链接级去重：过滤掉数据库中已处理的 URL，返回 (待抓取列表, 跳过数量)"""
    pending = []
    skipped = 0
    seen = set()
    reasons: dict[str, int] = {}
    for url in url_list:
        normalized = normalize_url(url)
        if normalized in seen:
            skipped += 1
            continue
        seen.add(normalized)
        reason = _check_url_in_db(db, normalized)
        if reason:
            skipped += 1
            reasons[reason] = reasons.get(reason, 0) + 1
            log(f"  跳过({reason}): {normalized}", "debug")
            continue
        pending.append(normalized)
    if reasons:
        detail = ", ".join(f"{k}={v}" for k, v in reasons.items())
        log(f"  链接级去重命中: {detail}")
    return pending, skipped


def _unique_dirs(*dirs) -> list[Path]:
    """去重后的目录列表（保持顺序，跳过 None/空值，Windows 路径不区分大小写）"""
    result: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        if not d:
            continue
        p = Path(d)
        key = str(p).rstrip("\\/").lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(p)
    return result


def _blogger_scan_dirs(storage: "BloggerFileStorageManager") -> tuple[list[Path], list[Path]]:
    """批量抓取专用：汇总所有需要参与媒体去重的目录。

    除当前博主的最终/临时目录与配置的历史下载目录外，还扫描配置表 DOUYIN_DIR
    最终根目录下所有博主文件夹的 videos/images（以及旧平铺目录），
    避免跨博主/历史目录的重复文件漏检。
    """
    import config

    image_candidates: list = [
        storage.final_image_dir,
        storage.temp_image_dir,
        getattr(config, "DOWNLOAD_IMAGE_DIR", None),
    ]
    video_candidates: list = [
        storage.final_video_dir,
        storage.temp_video_dir,
        getattr(config, "DOWNLOAD_VIDEO_DIR", None),
    ]
    final_base = getattr(storage, "_final_base", None)
    if final_base and final_base.exists():
        for sub in final_base.iterdir():
            if not sub.is_dir():
                continue
            if sub.name == "videos":
                video_candidates.append(sub)
            elif sub.name == "images":
                image_candidates.append(sub)
            else:
                v_dir = sub / "videos"
                i_dir = sub / "images"
                if v_dir.is_dir():
                    video_candidates.append(v_dir)
                if i_dir.is_dir():
                    image_candidates.append(i_dir)
    return _unique_dirs(*image_candidates), _unique_dirs(*video_candidates)


def _scan_batch_dedup_registry(storage: "BloggerFileStorageManager"):
    """批量抓取专用媒体去重注册表扫描（覆盖所有博主目录）。"""
    import config

    log("\n[0/6] 扫描已有文件 MD5（含所有博主目录），用于去重...")
    image_dirs, video_dirs = _blogger_scan_dirs(storage)
    log(f"  图片扫描源({len(image_dirs)}):")
    for d in image_dirs:
        log(f"    - {d}")
    log(f"  视频扫描源({len(video_dirs)}):")
    for d in video_dirs:
        log(f"    - {d}")

    md5_registry: set[str] = set()
    for d in video_dirs + image_dirs:
        md5_registry |= scan_existing_md5s(d)
    log(f"  已有 {len(md5_registry)} 个文件，将跳过重复下载")

    video_dedup = VideoDedupChecker()
    video_hash_registry: dict[str, list[str]] = {}
    video_cache_dir = getattr(config, "DOUYIN_DIR", None)
    for d in video_dirs:
        video_hash_registry.update(video_dedup.scan_existing(d, cache_dir=video_cache_dir))
    log(f"  视频 pHash 注册表合计 {len(video_hash_registry)} 条（{len(video_dirs)} 个目录）")

    image_dedup = ImageDedupChecker()
    image_hash_registry: dict[str, str] = {}
    for d in image_dirs:
        image_hash_registry.update(image_dedup.scan_existing(d))
    log(f"  图片 pHash 注册表合计 {len(image_hash_registry)} 条（{len(image_dirs)} 个目录）")
    if not image_dedup.available:
        log("  ⚠️ 图片 pHash 不可用，本次相似图片去重（保留较大/清晰）不会生效！", "error")
    return md5_registry, video_hash_registry, image_hash_registry


class BloggerFileStorageManager(FileStorageManager):
    """主播批量抓取专用文件管理器：在公共 FileStorageManager 基础上按博主名增加一层目录。

    - 抓取期间临时目录: {temp_base}/{博主名}/videos、{temp_base}/{博主名}/images
    - 抓取完成后整体移动: {final_base}/{博主名}/videos、{final_base}/{博主名}/images
    - 未传 blogger_folder 时退回公共 FileStorageManager 默认行为
    """

    def __init__(
        self,
        temp_base: Path | None = None,
        final_base: Path | None = None,
        blogger_folder: str | None = None,
    ):
        # 目录统一从配置表读取：DOWNLOAD_TEMP_DIR（临时根目录）/ DOUYIN_DIR（最终根目录）
        if temp_base is None:
            temp_base = Path(_get_config("DOWNLOAD_TEMP_DIR"))
        if final_base is None:
            final_base = Path(_get_config("DOUYIN_DIR"))
        self._temp_base = Path(temp_base)
        self._final_base = Path(final_base)
        self.blogger_folder = blogger_folder
        if blogger_folder:
            self.temp_blogger_dir = self._temp_base / blogger_folder
            self.final_blogger_dir = self._final_base / blogger_folder
            self.temp_video_dir = self.temp_blogger_dir / "videos"
            self.temp_image_dir = self.temp_blogger_dir / "images"
            self.final_video_dir = self.final_blogger_dir / "videos"
            self.final_image_dir = self.final_blogger_dir / "images"
        else:
            self.temp_blogger_dir = None
            self.final_blogger_dir = None
            super().__init__(temp_base=self._temp_base, final_base=self._final_base)

    def setup(self) -> None:
        if not self.blogger_folder:
            super().setup()
            return
        self.temp_video_dir.mkdir(parents=True, exist_ok=True)
        self.temp_image_dir.mkdir(parents=True, exist_ok=True)
        self._clean_partial_files(self.temp_video_dir, "视频")
        self._clean_partial_files(self.temp_image_dir, "图片")
        has_temp_video = any(f.is_file() for f in self.temp_video_dir.iterdir())
        has_temp_image = any(f.is_file() for f in self.temp_image_dir.iterdir())
        if has_temp_video or has_temp_image:
            log("\n检测到临时目录有残留文件（上次采集未完成），检查是否与目标目录重复...")
            self._dedup_temp_with_final(self.temp_video_dir, self.final_video_dir, "视频")
            self._dedup_temp_with_final(self.temp_image_dir, self.final_image_dir, "图片")
            log("临时目录去重校验完成\n")

    def move_all_to_final(self) -> dict:
        if not self.blogger_folder:
            return super().move_all_to_final()
        log(f"\n{'=' * 60}")
        log("  移动博主文件夹到最终目录...")
        log(f"{'=' * 60}")
        log(f"  博主临时目录: {self.temp_blogger_dir}")
        log(f"  博主最终目录: {self.final_blogger_dir}")
        self._final_base.mkdir(parents=True, exist_ok=True)
        self.final_blogger_dir.mkdir(parents=True, exist_ok=True)
        video_result = self._move_dir(self.temp_video_dir, self.final_video_dir, "视频")
        image_result = self._move_dir(self.temp_image_dir, self.final_image_dir, "图片")
        # 清理空的临时子目录与博主临时目录（博主文件夹整体移动完成）
        for d in (self.temp_video_dir, self.temp_image_dir, self.temp_blogger_dir):
            if d is None or not d.exists():
                continue
            try:
                d.rmdir()
            except OSError:
                pass
        log(f"  博主文件夹已整体移动至: {self.final_blogger_dir}")
        return {"video": video_result, "image": image_result}


async def batch_scrape(url_list: list[str], original_db: str,
                       blogger_folder: str = "", max_works: int = 0) -> None:
    """批量抓取作品链接（复用 scraper.py 的存储、下载管线 + 独立链接级去重）。

    blogger_folder 非空时，文件按 {博主名}/videos 与 {博主名}/images 组织，
    抓取完成后将博主文件夹整体移动到配置表 DOUYIN_DIR 最终目录下。

    去重与落库（全部在进程锁内执行）：
      1. recover_pending() 先把上次中断遗留的本地库新增记录合并回源库
      2. filter_pending_urls() 基于恢复后的源库做链接级去重（URL / 长链接 / 作品ID）
      3. 拷贝本地临时库；每处理完一个 URL 由 UrlProcessor 立即写入本地库
      4. 处理前逐个 URL 再次核对本地库，避免同一批次内重复抓取
      5. 结束时 merge_to_original() 合并回源库；异常中断下次启动自动恢复
    """
    if not url_list:
        log("\n  没有需要抓取的新作品（全部已处理或已跳过）")
        return

    data_dir_cfg = _get_config("LOCAL_DATA_DIR")
    if not data_dir_cfg:
        log("  ⚠️ 配置表未维护 LOCAL_DATA_DIR，无法创建本地临时库目录", "error")
        return
    data_dir = Path(data_dir_cfg)
    data_dir.mkdir(parents=True, exist_ok=True)
    process_lock = FileLock(str(data_dir / "scraper.process"), timeout=0.5)
    if not process_lock.acquire():
        log("  检测到另一个爬虫正在运行，退出（避免重复下载）")
        return

    sync_mgr = SyncManager(original_db, data_dir)
    temp_db = None
    import config

    try:
        # 1) 进程锁内恢复上次中断遗留的本地库数据，避免并发时误恢复其他进程正在写的库
        sync_mgr.recover_pending()

        # 2) 链接级去重：基于恢复后的源库过滤已处理/已跳过/长链接/同作品ID记录
        pending, skipped_count = filter_pending_urls(DBUtils(original_db), url_list)
        if max_works:
            pending = pending[:max_works]
        log(f"\n  作品总数 {len(url_list)}，已处理跳过 {skipped_count}，待抓取 {len(pending)}")
        if not pending:
            log("  没有需要抓取的新作品（全部已处理或已跳过）")
            return

        total_pending = len(pending)
        temp_db = sync_mgr.copy_to_local()
        config.DB_FILE = temp_db

        log(f"\n共 {total_pending} 个新作品待处理\n")

        storage = BloggerFileStorageManager(blogger_folder=blogger_folder or None)
        storage.setup()
        if storage.blogger_folder:
            log(f"  博主临时目录: {storage.temp_blogger_dir}")
            log(f"  博主最终目录: {storage.final_blogger_dir}")
        md5_registry, video_hash_registry, image_hash_registry = _scan_batch_dedup_registry(storage)

        stats = ScrapeStats(url_total=total_pending)
        processor = UrlProcessor(
            db=DBUtils(),
            md5_registry=md5_registry,
            video_hash_registry=video_hash_registry,
            image_hash_registry=image_hash_registry,
            temp_video_dir=storage.temp_video_dir,
            temp_image_dir=storage.temp_image_dir,
        )

        extra_skipped = 0
        async with BrowserManager(headless=True, use_cookies=True) as bm:
            last_final_url = None
            for url_idx, target_url in enumerate(pending, 1):
                # 链接级去重：逐个 URL 处理前再次核对本地库（含本次已处理的 URL、长链接与作品 ID）
                dup_reason = _check_url_in_db(DBUtils(), target_url)
                if dup_reason:
                    extra_skipped += 1
                    log(f"\n  [{url_idx}/{total_pending}] 跳过({dup_reason}): {target_url}")
                    continue
                try:
                    ctx, last_final_url = await processor.process(
                        page=bm.page,
                        target_url=target_url,
                        url_idx=url_idx,
                        url_total=total_pending,
                        collected_requests=bm.collected_requests,
                        detail_responses=bm.detail_responses,
                        stats=stats,
                        last_final_url=last_final_url,
                    )
                except ConnectionError:
                    log(f"\n  ⚠️ 浏览器连接断开，停止处理剩余 {total_pending - url_idx} 个 URL")
                    break
                except TargetClosedError:
                    log(f"\n  ⚠️ 浏览器页面被关闭或崩溃，停止处理剩余 {total_pending - url_idx} 个 URL")
                    break
                if ctx is None:
                    continue
                # 每个作品处理完即落库（details_page 或 details_page_skipped），这里做一次确认
                normalized_target = normalize_url(target_url)
                check_db = DBUtils()
                if check_db.get_info(normalized_target) or check_db.get_skipped_info(normalized_target):
                    log(f"  链接已记录到数据库: {normalized_target}")
                else:
                    log(f"  ⚠️ 未找到链接的数据库记录: {normalized_target}", "warning")

        storage.move_all_to_final()
        stats.skipped_url_count = skipped_count + extra_skipped
        stats.print_final_summary("user_home")

    finally:
        if temp_db:
            log("\n  正在将新增数据合并回百度网盘...")
            try:
                sync_mgr.merge_to_original(temp_db)
                log(f"  新增数据已合并至: {original_db}")
            except Exception as e:
                log(f"  ⚠️ 数据合并失败: {e}", "error")
                log(f"  本地库完整保留在 {temp_db}，下次启动自动恢复")
        process_lock.release()


# ============================================================
# 主入口
# ============================================================

def _read_links_file(path: Path) -> tuple[list[str], dict]:
    """读取作品链接文件，返回 (links, meta)。

    支持文件头部的元信息注释行，如：
        # author: 博主昵称
        # sec_uid: <sec_uid>
        # homepage: <用户主页地址>
    """
    if not path.exists():
        log(f"  ⚠️ 作品链接文件不存在: {path}")
        return [], {}
    links = []
    meta: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = re.match(r"#\s*([A-Za-z_]+)\s*[:=]\s*(.+)", line)
            if m:
                meta[m.group(1).lower()] = m.group(2).strip()
            continue
        m = re.match(r"https?://[^\s]+", line)
        if m:
            links.append(m.group(0))
    return links, meta


def _safe_blogger_folder(name: str) -> str:
    """把博主昵称转为 Windows 合法文件夹名"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "", name or "")
    cleaned = cleaned.strip().strip(". ")
    if not cleaned:
        return "未知博主"
    return cleaned[:50].rstrip(". ")


def _resolve_blogger_name_from_db(db: DBUtils, url_list: list[str]) -> str:
    """从历史数据库记录中反查博主昵称（兼容旧版无元信息头的链接文件）"""
    conn = sqlite3.connect(db.db_file, timeout=10)
    try:
        for url in url_list:
            aweme_id = _extract_aweme_id(url)
            if not aweme_id:
                continue
            like = f"%{aweme_id}%"
            row = conn.execute(
                "SELECT album_name FROM details_page WHERE url LIKE ? AND album_name != '' LIMIT 1",
                (like,),
            ).fetchone()
            if row and row[0]:
                return str(row[0]).strip()
            row = conn.execute(
                "SELECT d.album_name FROM details_page_final_url f "
                "JOIN details_page d ON d.url = f.short_url "
                "WHERE f.final_url LIKE ? AND d.album_name != '' LIMIT 1",
                (like,),
            ).fetchone()
            if row and row[0]:
                return str(row[0]).strip()
    except Exception:
        pass
    finally:
        conn.close()
    return ""


def _record_collected_homepage(
    db: DBUtils,
    author_name: str,
    author_code: str,
    homepage_url: str,
    collection_url: str,
) -> None:
    """把采集过的主页维护到 album 表（按 album_url 去重：存在则更新，不存在则插入）"""
    if not homepage_url:
        return
    if collection_url and "/user/" in collection_url:
        collection_url = ""
    date_id = time.strftime("%Y-%m-%d")
    try:
        action = db.upsert_album(
            name=author_name,
            path_name=_safe_blogger_folder(author_name) if author_name else "",
            album_url=homepage_url,
            album_collection_url=collection_url,
            album_code=author_code,
            date_id=date_id,
        )
        log(
            f"  主页已维护到 album 表（{action}）: {author_name or '(未知博主)'} "
            f"code={author_code or '-'} 刷新日期={date_id} url={homepage_url}"
        )
    except Exception as e:
        log(f"  ⚠️ 维护 album 表失败（忽略）: {e}")


def _lookup_album_code_from_db(db: DBUtils, url_list: list[str], blogger_name: str = "") -> str:
    """从历史库（details_page / details_page_skipped）反查博主抖音号 album_code，
    用于 --from-links 模式（链接文件无抖音号信息）维护 album 表。"""
    conn = sqlite3.connect(db.db_file, timeout=10)
    try:
        for url in url_list:
            aweme_id = _extract_aweme_id(url)
            if not aweme_id:
                continue
            like = f"%{aweme_id}%"
            for table in ("details_page", "details_page_skipped"):
                row = conn.execute(
                    f"SELECT album_code FROM {table} WHERE url LIKE ? "
                    "AND album_code IS NOT NULL AND album_code != '' LIMIT 1",
                    (like,),
                ).fetchone()
                if row and row[0]:
                    return str(row[0]).strip()
        if blogger_name:
            for table in ("details_page", "details_page_skipped"):
                row = conn.execute(
                    f"SELECT album_code FROM {table} WHERE album_name=? "
                    "AND album_code IS NOT NULL AND album_code != '' "
                    "ORDER BY create_time DESC LIMIT 1",
                    (blogger_name,),
                ).fetchone()
                if row and row[0]:
                    return str(row[0]).strip()
    except Exception:
        pass
    finally:
        conn.close()
    return ""


async def async_main(args) -> None:
    log("=" * 60)
    log("  抖音用户主页作品批量抓取工具")
    log("=" * 60)

    db = DBUtils()

    if args.login_only:
        saved = await interactive_login(db, timeout=args.login_timeout)
        if not saved:
            log("  ⚠️ 登录未成功")
        return

    # 解析输入链接：--url 优先，其次有道云笔记分享内容，最后回退本地 --source-file
    target_url = args.url
    if not target_url and not args.from_links:
        note_url = args.note_url
        if note_url is None:
            note_url = db.get_config("YOUDAO_NOTE_URL") or ""
            if note_url:
                log("  从配置表读取有道云笔记地址: YOUDAO_NOTE_URL")
            else:
                log("  ⚠️ 配置表未维护 YOUDAO_NOTE_URL，跳过有道云笔记")
        note_url = (note_url or "").strip()
        if note_url:
            log(f"  从有道云笔记获取输入内容: {note_url}")
            note_text = fetch_note_text(note_url)
            if note_text:
                target_url = _extract_share_url(note_text)
                if target_url:
                    log(f"  有道云笔记中解析到抖音链接: {target_url}")
                else:
                    log("  ⚠️ 有道云笔记正文中未找到抖音链接")
            else:
                log("  ⚠️ 有道云笔记正文获取失败或为空")
            if not target_url:
                log(f"  回退到本地输入文件: {args.source_file}")
        if not target_url:
            source_file = Path(args.source_file)
            if not source_file.exists():
                log(f"  ⚠️ 输入文件不存在: {source_file}")
                return
            target_url = _extract_share_url(source_file.read_text(encoding="utf-8"))
            if not target_url:
                log(f"  ⚠️ 输入文件中未找到抖音链接: {source_file}")
                return
    if target_url:
        log(f"  输入链接: {target_url}")

    homepage_url, sec_uid = "", ""
    if not args.from_links:
        homepage_url, sec_uid = resolve_homepage(target_url)
        log(f"  用户主页: {homepage_url}")
        log(f"  sec_uid: {sec_uid or '(未解析)'}")

    # 登录：数据库无登录 cookies 或强制登录时弹窗扫码
    cookies = _prepare_db_cookies(db)
    if args.login or not _has_login_cookie(cookies):
        if cookies:
            log(f"  数据库 cookies 缺少登录态（共 {len(cookies)} 条）")
        else:
            log("  数据库中没有可用 cookies")
        saved = await interactive_login(db, timeout=args.login_timeout)
        if not saved:
            log("  ⚠️ 未完成登录，退出")
            return
    else:
        log(f"  使用数据库已有登录 cookies（共 {len(cookies)} 条）")

    # 采集作品链接
    works: list[dict] = []
    blogger_name = ""
    if args.from_links:
        links, meta = _read_links_file(Path(args.links_file))
        blogger_name = meta.get("author", "")
        works = [
            {"aweme_id": _extract_aweme_id(u), "url": u, "kind": "note" if "/note/" in u else "video"}
            for u in links
        ]
        log(f"  从链接文件读取到 {len(works)} 个作品: {args.links_file}")
        if blogger_name:
            log(f"  链接文件标记博主: {blogger_name}")
        # 链接文件头部元信息（author/sec_uid/homepage）维护 album 表
        meta_homepage = (meta.get("homepage") or "").strip()
        meta_sec_uid = (meta.get("sec_uid") or "").strip()
        if not meta_homepage and meta_sec_uid:
            meta_homepage = _user_homepage_url(meta_sec_uid)
        if meta_homepage:
            meta_code = _lookup_album_code_from_db(db, [w["url"] for w in works], blogger_name)
            _record_collected_homepage(db, blogger_name, meta_code, meta_homepage, "")
        else:
            log("  ⚠️ 链接文件缺少 homepage/sec_uid 元信息，跳过维护 album 表")
    else:
        if not sec_uid and "/user/" not in homepage_url:
            log("  ⚠️ 未能从输入链接解析出用户主页 sec_uid，无法采集作品")
            return
        author_name = ""
        author_code = ""
        works, author_name, author_code = await collect_works(
            homepage_url, db,
            max_works=args.max_works,
            max_scrolls=args.max_scrolls,
        )
        if not works and not args.login:
            log("  ⚠️ 未采集到作品，可能登录已失效，尝试重新扫码登录...")
            saved = await interactive_login(db, timeout=args.login_timeout)
            if saved:
                works, author_name, author_code = await collect_works(
                    homepage_url, db,
                    max_works=args.max_works,
                    max_scrolls=args.max_scrolls,
                )
        blogger_name = author_name or ""
        if works:
            # 兜底：昵称/抖音号在页面与资料接口都缺失时，用作品接口 author 信息和历史库补齐
            if not author_code:
                for w in works:
                    if w.get("author_code"):
                        author_code = w["author_code"]
                        break
            if not author_code:
                author_code = _lookup_album_code_from_db(
                    db, [w["url"] for w in works], blogger_name
                )
            if not blogger_name:
                for w in works:
                    nick = (w.get("author_nickname") or "").strip()
                    if nick:
                        blogger_name = nick
                        break
            # 采集过的主页维护到 album 表
            _record_collected_homepage(db, blogger_name, author_code, homepage_url, target_url)
            links_file = Path(args.links_file)
            links_file.parent.mkdir(parents=True, exist_ok=True)
            header = []
            if blogger_name:
                header.append(f"# author: {blogger_name}")
            if sec_uid:
                header.append(f"# sec_uid: {sec_uid}")
            if homepage_url:
                header.append(f"# homepage: {homepage_url}")
            links_file.write_text(
                "\n".join(header + [w["url"] for w in works]) + "\n", encoding="utf-8"
            )
            log(f"  作品链接已写入: {links_file}")
            for i, w in enumerate(works[:5], 1):
                desc = (w.get("desc") or "")[:40]
                log(f"    [{i}] {w['url']}  {desc}")
            if len(works) > 5:
                log(f"    ... 共 {len(works)} 条")

    if args.collect_only:
        log("\n  --collect-only 模式，跳过批量抓取")
        return

    if not works:
        log("\n  ⚠️ 没有可抓取的作品")
        return

    url_list = [w["url"] for w in works]
    if not blogger_name:
        blogger_name = _resolve_blogger_name_from_db(db, url_list)
        if blogger_name:
            log(f"  从历史数据库解析博主名: {blogger_name}")
    blogger_folder = _safe_blogger_folder(blogger_name)
    if blogger_name:
        log(f"  博主文件夹名: {blogger_folder}")
    else:
        log(f"  ⚠️ 未解析到博主名，使用默认文件夹名: {blogger_folder}")

    await batch_scrape(url_list, db.db_file, blogger_folder, args.max_works)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抖音用户主页全部作品批量抓取工具")
    parser.add_argument("--url", default="", help="抖音主页分享链接或用户主页链接（默认从有道云笔记/本地 tmp.txt 读取）")
    parser.add_argument(
        "--note-url",
        default=None,
        help="有道云笔记分享链接（默认取配置表 YOUDAO_NOTE_URL；传空字符串则改用 --source-file）",
    )
    source_file_default = _get_config("LOCAL_URL_FILE")
    links_file_default = _get_config("USER_WORKS_FILE")
    parser.add_argument(
        "--source-file",
        default=source_file_default,
        help="输入链接文件（默认取配置表 LOCAL_URL_FILE，有道云笔记不可用时回退）",
    )
    parser.add_argument(
        "--links-file",
        default=links_file_default,
        help="采集到的作品链接输出文件（默认取配置表 USER_WORKS_FILE）",
    )
    parser.add_argument("--login", action="store_true", help="强制重新扫码登录并保存 cookies")
    parser.add_argument("--login-only", action="store_true", help="只扫码登录并保存 cookies，然后退出")
    parser.add_argument("--login-timeout", type=int, default=300, help="等待扫码登录超时秒数（默认 300）")
    parser.add_argument("--collect-only", action="store_true", help="只采集作品链接，不批量抓取")
    parser.add_argument("--from-links", action="store_true", help="不访问用户主页，直接读取 --links-file 批量抓取")
    parser.add_argument("--max-works", type=int, default=0, help="最多处理前 N 个作品（0 表示全部）")
    parser.add_argument("--max-scrolls", type=int, default=400, help="主页最多滚动次数（默认 400）")
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(async_main(parse_args()))

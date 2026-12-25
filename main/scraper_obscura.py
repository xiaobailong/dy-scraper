# -*- coding: utf-8 -*-
"""
抖音网页内容抓取工具 (Obscura 版本)

与 main/scraper.py 的区别：仅把浏览器后端从 Playwright 自带/本地 Chromium
换成 Obscura (Rust 无头浏览器) 的 CDP 服务；URL 过滤、去重注册表、
UrlProcessor 管线、下载、数据库合并、收尾等全部复用已有模块。

运行: python main/scraper_obscura.py
"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_PROJECT_ROOT, 'src'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common.logger import log
from core.browser_manager import BrowserManager
from core.url_processor import UrlProcessor
from core.file_storage import FileStorageManager
from data.db_utils import DBUtils, FileLock
from data.db_sync_manager import SyncManager
from entity.scrape_stats import ScrapeStats
from api.douyin_detail import create_detail_response_collector
from playwright.async_api import async_playwright
from playwright._impl._errors import Error as PlaywrightError, TargetClosedError

# 直接复用原版 scraper.py 的步骤函数，避免重复实现
from scraper import _fetch_urls, _scan_dedup_registry, _finalize


# ============================================================
# Obscura 配置（优先读环境变量，不写入敏感信息）
# ============================================================

OBSCURA_EXE = os.environ.get(
    "OBSCURA_EXE",
    r"D:\Tools\DevTools\web\obscura\obscura.exe",
)
CDP_PORT = int(os.environ.get("OBSCURA_CDP_PORT", "9222"))
STORAGE_DIR = Path(os.environ.get("OBSCURA_STORAGE_DIR", str(Path(_PROJECT_ROOT) / "data" / "obscura_profile")))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


# ============================================================
# Obscura CDP 页面适配
# ============================================================

class _ObscuraPage:
    """轻量 Page 代理：仅适配 Obscura 未完整实现的 wait_for_selector。

    其余属性/方法（goto / reload / url / evaluate / on / title 等）原样透传，
    保证 UrlProcessor、metadata 等现有代码块无需修改即可运行。
    """

    def __init__(self, page):
        self._page = page

    def __getattr__(self, name):
        return getattr(self._page, name)

    async def wait_for_selector(self, selector: str, *, timeout: float | None = None,
                                state: str = "visible", **kwargs):
        """Obscura 的 waitForSelector 查询不支持，改用 Runtime.evaluate 轮询。"""
        timeout_ms = 15000 if timeout is None else int(timeout)
        await self._page.wait_for_function(
            "(sel) => !!document.querySelector(sel)",
            arg=selector,
            timeout=timeout_ms,
        )
        return None


# ============================================================
# Obscura 浏览器管理器（复用 BrowserManager 的 cookies 注入与接口）
# ============================================================

class ObscuraBrowserManager(BrowserManager):
    """启动（或复用）Obscura CDP 服务，并通过 Playwright connect_over_cdp 驱动。

    用法与原 BrowserManager 完全一致：
        async with ObscuraBrowserManager() as bm:
            await bm.page.goto("https://...")
            # bm.collected_requests / bm.detail_responses 自动收集
    """

    def __init__(self, use_cookies: bool = True, port: int = CDP_PORT):
        super().__init__(use_cookies=use_cookies)
        self._port = port
        self._ws_endpoint = f"ws://127.0.0.1:{port}"
        self._process: subprocess.Popen | None = None
        self._owns_server = False
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

    @staticmethod
    def _resolve_exe() -> str:
        if OBSCURA_EXE and Path(OBSCURA_EXE).exists():
            return OBSCURA_EXE
        found = shutil.which("obscura")
        if found:
            return found
        raise SystemExit(f"未找到 obscura.exe，请设置环境变量 OBSCURA_EXE（当前: {OBSCURA_EXE}）")

    def _is_server_alive(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self._port), timeout=0.5):
                return True
        except OSError:
            return False

    def _start_server(self) -> None:
        exe = self._resolve_exe()
        cmd = [exe, "serve", "--port", str(self._port), "--storage-dir", str(STORAGE_DIR)]
        if os.environ.get("OBSCURA_USER_AGENT"):
            cmd += ["--user-agent", os.environ["OBSCURA_USER_AGENT"]]
        else:
            cmd += ["--user-agent", USER_AGENT]
        if os.environ.get("OBSCURA_PROXY"):
            cmd += ["--proxy", os.environ["OBSCURA_PROXY"]]
        if os.environ.get("OBSCURA_ALLOW_PRIVATE_NETWORK") == "1":
            cmd += ["--allow-private-network"]
        # 仅当使用 stealth 构建且显式开启时传递 --stealth
        if os.environ.get("OBSCURA_STEALTH") == "1":
            cmd += ["--stealth"]

        log(f"  启动 Obscura CDP 服务: {exe} serve --port {self._port}")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        self._owns_server = True

        deadline = time.time() + 30
        while time.time() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(f"Obscura 服务启动失败（退出码 {self._process.returncode}）")
            if self._is_server_alive():
                return
            time.sleep(0.2)
        raise TimeoutError(f"等待 Obscura CDP 端口 {self._port} 就绪超时")

    async def __aenter__(self) -> "ObscuraBrowserManager":
        log("\n[1/6] 启动 Obscura 浏览器...")
        if self._is_server_alive():
            log(f"  复用已在运行的 CDP 服务: {self._ws_endpoint}")
        else:
            self._start_server()

        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.connect_over_cdp(self._ws_endpoint)
        except Exception:
            await self._playwright.stop()
            self._playwright = None
            raise

        self._context = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
        if self._use_cookies:
            await self._inject_saved_cookies()
        raw_page = await self._context.new_page()

        # 注入与原版一致的反检测脚本（若 Obscura 不支持该 CDP 方法则忽略）
        try:
            await raw_page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => false });
                Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
                Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
            """)
        except Exception as e:
            log(f"  注入反检测脚本失败（忽略）: {e}", "debug")

        # 注册与原版完全一致的网络请求收集器
        raw_page.on("response", create_detail_response_collector(self.detail_responses))
        raw_page.on("response", lambda response: self.collected_requests.append({
            "url": response.url,
            "contentType": response.headers.get("content-type", ""),
            "contentLength": response.headers.get("content-length"),
        }))

        self._page = _ObscuraPage(raw_page)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        log("\n关闭 Obscura 浏览器连接...")
        if self._browser:
            try:
                await self._browser.close()
            except Exception as e:
                log(f"  CDP 连接关闭失败（忽略）: {e}")
        if self._playwright:
            try:
                await self._playwright.stop()
            except Exception as e:
                log(f"  Playwright 停止失败（忽略）: {e}")
        if self._owns_server and self._process:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                try:
                    self._process.kill()
                except Exception:
                    pass
            log("  Obscura 服务已停止")
        log("完成!")
        return False


# ============================================================
# 主入口（流程与原版 scraper.py 保持一致）
# ============================================================

async def main():
    """主函数：复用原版调度流程，仅将浏览器后端替换为 Obscura。"""
    log("=" * 60)
    log("  抖音网页内容抓取工具 (Obscura)")
    log("=" * 60)

    from config import DB_FILE
    _original_db = DB_FILE
    _data_dir = Path(__file__).parent.parent / "data"

    # 与原版共用进程锁，避免两个版本同时运行造成重复下载
    _process_lock = FileLock(str(_data_dir / "scraper.process"), timeout=0.5)
    if not _process_lock.acquire():
        log("  检测到另一个爬虫正在运行，退出（避免重复下载）")
        return
    _sync_mgr = SyncManager(_original_db, _data_dir)

    # 1. 恢复上次可能未完成的合并
    _sync_mgr.recover_pending()

    # 2. 直接用全局源库判断是否有待抓取的 URL
    url_list, skipped_count, url_source = _fetch_urls()

    if not url_list:
        log("\n  共 0 个 URL 待处理，全部已处理过")
        _process_lock.release()
        return

    # 3. 拷贝源库到本地临时库
    _temp_db = _sync_mgr.copy_to_local()
    import config
    config.DB_FILE = _temp_db

    try:
        log(f"\n共 {len(url_list)} 个 URL 待处理\n")

        # ── 步骤3：准备目录和去重注册表 ──
        storage = FileStorageManager()
        storage.setup()
        md5_registry, video_hash_registry, image_hash_registry = _scan_dedup_registry(storage)

        # ── 步骤4-7：Obscura CDP + 原版 UrlProcessor 管线 ──
        stats = ScrapeStats(url_total=len(url_list))
        processor = UrlProcessor(
            db=DBUtils(),
            md5_registry=md5_registry,
            video_hash_registry=video_hash_registry,
            image_hash_registry=image_hash_registry,
            temp_video_dir=storage.temp_video_dir,
            temp_image_dir=storage.temp_image_dir,
        )

        async with ObscuraBrowserManager() as bm:
            last_final_url = None
            for url_idx, target_url in enumerate(url_list, 1):
                try:
                    ctx, last_final_url = await processor.process(
                        page=bm.page,
                        target_url=target_url,
                        url_idx=url_idx,
                        url_total=len(url_list),
                        collected_requests=bm.collected_requests,
                        detail_responses=bm.detail_responses,
                        stats=stats,
                        last_final_url=last_final_url,
                    )
                except ConnectionError:
                    log(f"\n  ⚠️ 浏览器连接断开，停止处理剩余 {len(url_list) - url_idx} 个 URL")
                    break
                except TargetClosedError:
                    log(f"\n  ⚠️ 浏览器页面被关闭或崩溃，停止处理剩余 {len(url_list) - url_idx} 个 URL")
                    break
                except PlaywrightError as e:
                    err_msg = str(e)
                    if "Connection closed" in err_msg:
                        log(f"\n  ⚠️ 浏览器连接断开，停止处理剩余 {len(url_list) - url_idx} 个 URL")
                        break
                    log(f"\n  ⚠️ 处理 URL 出错，跳过当前 URL: {err_msg[:150]}")
                    continue
                if ctx is None:
                    continue

        # ── 收尾 ──
        _finalize(stats, storage, url_source, skipped_count)

    finally:
        # ── 4. 将本地库新增数据合并回源库 ──
        log(f"\n  正在将新增数据合并回百度网盘...")
        try:
            _sync_mgr.merge_to_original(_temp_db)
            log(f"  新增数据已合并至: {_original_db}")
        except Exception as e:
            log(f"  ⚠️ 数据合并失败: {e}", "error")
            log(f"  本地库完整保留在 {_temp_db}，下次启动自动恢复")

        _process_lock.release()


if __name__ == "__main__":
    asyncio.run(main())

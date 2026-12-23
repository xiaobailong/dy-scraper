# -*- coding: utf-8 -*-
"""
单 URL 处理管线

将 goto → 验证 → 提取 → 合并 → 下载 → 保存 封装为一个原子处理单元。
"""

import asyncio
from pathlib import Path

from common.logger import log
import core.metadata as metadata
from core.downloader import (
    deduplicate_videos,
    download_files,
    extract_urls_from_network,
    is_audio_stream_url,
    sort_images_by_quality,
)
from common.utils import is_ui_asset, normalize_url
from common.image_dedup import ImageDedupChecker
from entity.page_context import PageContext
from entity.scrape_stats import ScrapeStats

try:
    from playwright.async_api import Page
    from playwright._impl._errors import Error as PlaywrightError
except ImportError:
    Page = None
    PlaywrightError = Exception


class UrlProcessor:
    """单 URL 处理管线。

    封装了从页面导航到结果保存的完整流程，包括：
    - 页面加载与异常校验
    - 元数据提取（SSR/API/DOM）
    - 媒体 URL 合并去重
    - 并发下载与去重
    - 结果持久化（JSON + 数据库）
    """

    def __init__(
        self,
        db,
        md5_registry: set[str],
        video_hash_registry: dict[str, list[str]],
        image_hash_registry: dict[str, str],
        temp_video_dir: Path,
        temp_image_dir: Path,
    ):
        self._db = db
        self._md5_registry = md5_registry
        self._video_hash_registry = video_hash_registry
        self._image_hash_registry = image_hash_registry
        self._temp_video_dir = temp_video_dir
        self._temp_image_dir = temp_image_dir

    async def process(
        self,
        page: Page,
        target_url: str,
        url_idx: int,
        url_total: int,
        collected_requests: list[dict],
        detail_responses: list[dict],
        stats: ScrapeStats,
        last_final_url: str | None,
    ) -> tuple["PageContext | None", str]:
        """处理单个 URL，返回 (PageContext, new_last_final_url)。

        如果处理失败（页面不可用/重复等），返回 (None, last_final_url)。
        """
        log(f"\n{'=' * 60}")
        log(f"  [{url_idx}/{url_total}] {target_url}")
        log(f"{'=' * 60}")

        # ── 1. goto ──
        log("[2/6] 访问目标页面...")
        goto_ok = True
        connection_lost = False
        # 【关键】detail API 响应可能在下跳到详情页至 domcontentloaded 之间就已返回，
        # 所以切片起点必须在 goto 之前取；上一页面延迟到达的响应由
        # metadata 里的 aweme_id 归属校验（_detail_belongs_to_current_page）过滤。
        _detail_start = len(detail_responses)
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            err_msg = str(e)
            log(f"  页面加载超时或出错: {err_msg}")
            goto_ok = False
            connection_lost = "Connection closed" in err_msg

        try:
            final_url = page.url
        except Exception:
            final_url = "(无法获取)"
        log(f"  最终跳转地址: {final_url}")

        if not goto_ok:
            skip_reason = "浏览器连接断开" if connection_lost else "页面加载失败"
            log(f"  ⚠️ {skip_reason}，跳过当前 URL（不写入跳过表，下次运行会重试）")
            if connection_lost:
                raise ConnectionError("浏览器连接已断开，无法继续处理后续 URL")
            return None, last_final_url or ""

        # ── 2. 校验 ──
        valid, skip_reason = self._validate_url(final_url, last_final_url)
        if not valid:
            self._db.insert_skipped(
                normalize_url(target_url),
                skip_reason=skip_reason,
            )
            return None, last_final_url or ""

        # 【关键修复】goto() 完成后才设置网络请求切片起点，防止跨页面请求污染
        _req_start = len(collected_requests)

        # ── 3~6. 等待渲染 + 提取 + 合并（空壳页自动重试）──
        MAX_EMPTY_RETRY = 3
        ctx = None
        for attempt in range(1, MAX_EMPTY_RETRY + 1):
            if attempt > 1:
                log(f"  [重试 {attempt}/{MAX_EMPTY_RETRY}] 页面未渲染出内容（空壳页）或提取时发生跳转，重新加载...")
                _req_start = len(collected_requests)
                _detail_start = len(detail_responses)
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    log(f"  页面重新加载失败: {str(e)[:150]}")
                    break
                try:
                    final_url = page.url
                except Exception:
                    pass

            log("[3/6] 等待页面内容渲染...")
            try:
                await page.wait_for_selector("video", timeout=15000)
                log("  视频元素已加载")
            except Exception:
                log("  未检测到视频元素，继续尝试...")
            await asyncio.sleep(5)

            # ── 创建上下文 ──
            ctx = PageContext(short_url=target_url, final_url=final_url)
            ctx.push_stage("ctx_create")

            # ── 提取元数据 ──
            log("[4/6] 提取页面数据...")
            try:
                ctx = await metadata.extract_metadata(page, detail_responses[_detail_start:], ctx)
            except PlaywrightError as e:
                if not self._is_navigation_error(e):
                    raise
                log(f"  ⚠️ 提取时页面发生跳转/导航，执行上下文被销毁: {str(e)[:150]}")
                if attempt >= MAX_EMPTY_RETRY:
                    log(f"  ⚠️ 连续 {MAX_EMPTY_RETRY} 次提取时页面跳转，跳过当前 URL 且不写入跳过表，下次运行会重试")
                    return None, final_url or last_final_url or ""
                continue
            ctx.push_stage("extract_meta")

            _new_requests = collected_requests[_req_start:]
            ctx.network_video_urls, ctx.network_image_urls = extract_urls_from_network(_new_requests)
            ctx.push_stage("extract_network")

            # ── 合并 URL ──
            self._merge_urls(ctx)
            ctx.push_stage("merge_urls")

            if not self._is_empty_shell(ctx):
                break
            log(f"  ⚠️ 页面为空壳（标题/作者/媒体均为空），第 {attempt}/{MAX_EMPTY_RETRY} 次提取失败")

        if ctx is not None and self._is_empty_shell(ctx):
            log(f"  ⚠️ 页面连续 {MAX_EMPTY_RETRY} 次均为空壳（疑似风控/加载失败），"
                f"跳过当前 URL 且不写入跳过表，下次运行会重试")
            return None, final_url

        # 输出摘要
        author_info = ctx.author or "(未获取到)"
        if ctx.author_code:
            author_info += f"  (@{ctx.author_code})"
        log(f"\n【页面标题】{ctx.title or '(未获取到)'}")
        log(f"【作者】{author_info}")
        log(f"【视频】{len(ctx.video_urls)} 个  【图片】{len(ctx.image_urls)} 个")

        # ── 7. 下载 ──
        log(f"\n[5/6] 下载文件...")
        log(f"  视频临时目录: {self._temp_video_dir}")
        ctx.video_results = await download_files(
            ctx, self._temp_video_dir, "video",
            md5_registry=self._md5_registry,
            video_hash_registry=self._video_hash_registry,
        )
        ctx.push_stage("download_video")

        log(f"  图片临时目录: {self._temp_image_dir}")
        ctx.image_results = await download_files(
            ctx, self._temp_image_dir, "image", max_workers=8,
            md5_registry=self._md5_registry,
            video_hash_registry=self._video_hash_registry,
            image_hash_registry=self._image_hash_registry,
        )
        ctx.push_stage("download_image")

        # ── 8. 保存结果 ──
        log(f"\n[6/6] 保存结果...")
        stats.accumulate_page(ctx)
        stats.print_page_result(ctx)

        self._record_to_db(ctx, target_url, final_url)
        ctx.push_stage("db_record")

        ctx.print_stages()
        return ctx, final_url

    # ──────────────────────────────────────────────
    # 内部方法
    # ──────────────────────────────────────────────

    @staticmethod
    def _is_navigation_error(exc: Exception) -> bool:
        """判断异常是否由页面跳转/导航导致（JS 执行上下文被销毁）。"""
        msg = str(exc)
        markers = (
            "Execution context was destroyed",
            "most likely because of a navigation",
            "Cannot find context with specified id",
            "Frame was detached",
            "Navigating frame was detached",
        )
        return any(m in msg for m in markers)

    @staticmethod
    def _is_empty_shell(ctx: PageContext) -> bool:
        """判断页面是否为空壳（未成功渲染）：
        标题、作者、所有来源的媒体链接均为空，且没有拿到 detail API 响应。"""
        if ctx.title or ctx.author:
            return False
        if ctx.api_response_count:
            return False
        for urls in (
            ctx.api_video_urls, ctx.api_image_urls,
            ctx.dom_video_urls, ctx.dom_image_urls,
            ctx.network_video_urls, ctx.network_image_urls,
            ctx.video_urls, ctx.image_urls,
        ):
            if urls:
                return False
        return True

    def _validate_url(self, final_url: str, last_final_url: str | None) -> tuple[bool, str]:
        """校验 final_url 是否可用，返回 (是否有效, 跳过原因)"""
        final_info = self._db.get_by_final_url(final_url)
        if final_info:
            log(f"  ⚠️ 长链接重复（最终地址已被处理过），跳过")
            log(f"     首次处理短链接: {final_info['short_url']}")
            log(f"     首次处理时间: {final_info['create_time']}")
            return False, "长链接重复（最终地址已被处理过）"

        if last_final_url and final_url == last_final_url:
            log(f"  ⚠️ 跳转前后地址相同，可能未成功进入新页面，跳过")
            return False, "跳转地址相同（未成功进入新页面）"

        if any(s in final_url for s in ("/notfound", "/404", "/about:blank", "/error")):
            log(f"  ⚠️ 目标页面不存在（{final_url}），跳过")
            return False, "目标页面不存在"

        return True, ""

    @staticmethod
    def _is_video_page(ctx: PageContext) -> bool:
        """判断当前页面是否为视频详情页（/video/）。

        视频详情页的媒体内容只有视频，DOM/网络请求里采集到的图片均为视频封面、
        相关推荐缩略图或页面 UI 素材，不应下载。图文页（/note/、/slides/）仍保留
        DOM+网络图片兜底。
        """
        url = (ctx.final_url or "").lower()
        if "/video/" in url:
            return True
        if "/note/" in url or "/slides/" in url:
            return False
        # 无明确路径特征时：有视频且无 API 图片，按视频页处理
        return bool(ctx.api_video_urls) and not ctx.api_image_urls

    def _merge_urls(self, ctx: PageContext) -> None:
        """合并视频/图片 URL（优先级：API > SSR > DOM > 网络请求）"""
        if ctx.api_video_urls:
            log(f"  API获取到 {len(ctx.api_video_urls)} 个视频链接（高清），优先使用")
            all_video_urls = deduplicate_videos(list(dict.fromkeys(ctx.api_video_urls)))
        else:
            log(f"  API未获取到视频链接，退到DOM+网络请求")
            all_video_urls = list(dict.fromkeys(ctx.dom_video_urls + ctx.network_video_urls))
            all_video_urls = deduplicate_videos(all_video_urls)

        _audio_exts = {".mp3", ".wav", ".aac", ".ogg", ".m4a", ".flac", ".wma", ".opus"}
        all_video_urls = [u for u in all_video_urls
                          if not u.startswith("blob:")
                          and not is_ui_asset(u)
                          and not is_audio_stream_url(u)
                          and not any(u.lower().endswith(ext) or f"{ext}?" in u.lower() for ext in _audio_exts)]

        if ctx.api_image_urls:
            log(f"  API/SSR获取到 {len(ctx.api_image_urls)} 个图片链接，优先使用")
            all_image_urls = list(dict.fromkeys(ctx.api_image_urls))
            all_image_urls = sort_images_by_quality(all_image_urls)
        elif self._is_video_page(ctx):
            # 视频详情页只有视频是内容，页面上的图片全是封面/相关推荐缩略图/UI 素材
            log("  视频详情页不采集图片（DOM/网络图片均为封面/推荐/UI素材），跳过图片兜底")
            all_image_urls = []
        else:
            log(f"  API/SSR均未获取到图片链接，退到DOM+网络请求")
            all_image_urls = list(dict.fromkeys(ctx.dom_image_urls + ctx.network_image_urls))
            all_image_urls = sort_images_by_quality(all_image_urls)

        all_image_urls = [u for u in all_image_urls
                          if not u.startswith("blob:") and not is_ui_asset(u)
                          and not ImageDedupChecker.is_cover_url(u)
                          and not ImageDedupChecker.is_emoji_sticker_url(u)]

        ctx.video_urls = all_video_urls
        ctx.image_urls = all_image_urls

    def _record_to_db(self, ctx: PageContext, target_url: str, final_url: str) -> None:
        """记录处理结果到数据库"""
        if ctx.has_downloads:
            self._db.insert(
                normalize_url(target_url),
                album_name=ctx.author or "",
                album_code=ctx.author_code or "",
                remark=ctx.title or "",
            )
            self._db.insert_final_url(final_url, target_url)
            log(f"  URL已记录到数据库")
        elif ctx.video_size_skipped_count > 0 or ctx.image_size_skipped_count > 0:
            self._db.insert_skipped(
                normalize_url(target_url),
                album_name=ctx.author or "",
                album_code=ctx.author_code or "",
                remark=ctx.title or "",
                skip_reason="文件过大（所有媒体文件均超过大小限制）",
            )
            log(f"  URL记录到跳过表（有{ctx.total_url_count}个媒体URL但均因大小被跳过）")
        elif ctx.has_media_urls:
            self._db.insert_skipped(
                normalize_url(target_url),
                album_name=ctx.author or "",
                album_code=ctx.author_code or "",
                remark=ctx.title or "",
                skip_reason="文件重复（所有媒体文件MD5/pHash重复或下载失败）",
            )
            log(f"  URL记录到跳过表（有{ctx.total_url_count}个媒体URL但均因重复/失败被跳过）")
        else:
            self._db.insert_skipped(
                normalize_url(target_url),
                album_name=ctx.author or "",
                album_code=ctx.author_code or "",
                remark=ctx.title or "",
                skip_reason="无媒体URL",
            )
            log(f"  URL记录到跳过表（无媒体URL）")
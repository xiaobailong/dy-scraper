# -*- coding: utf-8 -*-
"""文件下载与网络请求提取"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from config import MAX_FILE_SIZE, MIN_FILE_SIZE
from common.logger import log
from common.utils import clean_title, format_bytes, get_file_size, is_ui_asset, safe_unlink
from common.image_dedup import ImageDedupChecker
from common.video_dedup import VideoDedupChecker

if TYPE_CHECKING:
    from entity.page_context import PageContext


# urllib 的 OpenSSL TLS 指纹会被 www.douyin.com / douyinvod.com 直接重置连接
# （WinError 10054），Windows 自带 curl.exe 走 Schannel 指纹可正常下载，故用 curl 实现。
_CURL_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 抖音音视频分离流标记：音频流的 URL 路径含 media-audio-und-mp4a，不是视频内容
_AUDIO_STREAM_HINTS = (
    "/media-audio",
    "media-audio-und-",
    "mime_type=audio",
    "audio-und-mp4a",
)


def is_audio_stream_url(url: str) -> bool:
    """判断 URL 是否为纯音频流（非视频画面），避免把音频 mp4 当视频下载保存。"""
    url_lower = (url or "").lower()
    return any(hint in url_lower for hint in _AUDIO_STREAM_HINTS)

# 以 pythonw.exe 无控制台方式运行时，子进程（curl）不创建控制台窗口，
# 否则每次下载都会弹出黑框闪烁
_NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _curl_bin() -> str:
    return shutil.which("curl.exe") or shutil.which("curl") or "curl.exe"


def _md5_of_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# curl 常见失败码的中文说明（stderr 为空时用于诊断）
_CURL_RC_HINTS = {
    5: "代理解析失败",
    6: "域名解析失败",
    7: "连接失败",
    28: "下载超时",
    35: "TLS握手失败",
    56: "接收数据失败",
}


def _is_proxy_error(returncode: int, stderr: str) -> bool:
    """判断 curl 失败是否由代理配置/代理不可用引起（可改用 --noproxy 直连重试）。"""
    if returncode == 5:
        return True
    if returncode == 7 and "proxy" in (stderr or "").lower():
        return True
    return False


def download_file_sync(url: str, save_path: Path, referer: str = "",
                       max_size: int | None = MAX_FILE_SIZE) -> tuple[bool, str, str]:
    """同步下载文件（curl.exe 实现），返回 (成功, 大小描述, md5, 实际下载地址, 页面来源)

    max_size 为 None 时不限制大小；超过限制时终止并删除临时文件。
    """
    tmp_path = save_path.with_name(save_path.name + ".part")
    try:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        base_cmd = [
            _curl_bin(), "-sS", "-L", "--fail",
            "--connect-timeout", "15", "--max-time", "300",
            "--retry", "2", "--retry-delay", "2",
            "-A", _CURL_UA,
            "-o", str(tmp_path),
            "-w", "%{http_code}\t%{size_download}\t%{url_effective}",
        ]
        if max_size is not None:
            # 超过大小限制时让 curl 尽早中止，避免先完整下载大文件再删除
            base_cmd += ["--max-filesize", str(max_size)]
        if referer:
            base_cmd += ["-e", referer]

        proc = subprocess.run(base_cmd + [url], capture_output=True, text=True, timeout=360,
                              creationflags=_NO_WINDOW_FLAGS)
        if proc.returncode != 0 and _is_proxy_error(proc.returncode, proc.stderr or ""):
            # 启动进程的环境里可能带有失效的 HTTP_PROXY/HTTPS_PROXY（被外部工具注入），
            # 导致所有下载固定报 curl rc=5（Could not resolve proxy），此时绕过代理直连重试一次。
            log(f"  [下载] 代理不可用（curl rc={proc.returncode}），改用直连重试")
            if tmp_path.exists():
                safe_unlink(tmp_path)
            proc = subprocess.run(base_cmd + ["--noproxy", "*", url], capture_output=True,
                                  text=True, timeout=360, creationflags=_NO_WINDOW_FLAGS)
        if proc.returncode != 0 or not tmp_path.exists():
            if tmp_path.exists():
                safe_unlink(tmp_path)
            err = (proc.stderr or "").strip()
            if max_size is not None and (proc.returncode == 63 or "maximum file size" in err.lower()):
                return False, f"超过{format_bytes(max_size)}限制", "", "", ""
            if not err:
                hint = _CURL_RC_HINTS.get(proc.returncode)
                err = f"{hint} (curl rc={proc.returncode})" if hint else f"curl rc={proc.returncode}"
            return False, err[:200], "", "", ""

        total = tmp_path.stat().st_size
        if max_size is not None and total > max_size:
            safe_unlink(tmp_path)
            return False, f"超过{format_bytes(max_size)}限制({format_bytes(total)})", "", "", ""

        actual_url = url
        parts = (proc.stdout or "").strip().split("\t")
        if len(parts) == 3:
            if not parts[0].startswith("2"):
                safe_unlink(tmp_path)
                return False, f"HTTP {parts[0]}", "", "", ""
            actual_url = parts[2]

        md5 = _md5_of_file(tmp_path)
        os.replace(tmp_path, save_path)
        return True, format_bytes(total), md5, actual_url, referer
    except Exception as e:
        if tmp_path.exists():
            safe_unlink(tmp_path)
        return False, str(e), "", "", ""


async def download_files(
    ctx: "PageContext",
    save_dir: Path,
    file_type: str,
    max_workers: int = 5,
    md5_registry: set[str] | None = None,
    video_hash_registry: dict[str, list[str]] | None = None,
    image_hash_registry: dict[str, str] | None = None,
) -> list[dict]:
    """异步下载文件，通过 MD5 和 pHash 去重。

    Args:
        ctx: 页面上下文，读取 urls/final_url/title/author，写入 results
        save_dir: 保存目录
        file_type: "video" 或 "image"
        max_workers: 并发下载线程数
        md5_registry: 全局 MD5 去重注册表
        video_hash_registry: 全局视频 pHash 去重注册表
        image_hash_registry: 全局图片 pHash 去重注册表

    Returns:
        下载结果列表（同时写入 ctx.video_results 或 ctx.image_results）
    """
    urls = ctx.video_urls if file_type == "video" else ctx.image_urls
    if not urls:
        return []

    if md5_registry is None:
        md5_registry = set()
    if video_hash_registry is None:
        video_hash_registry = {}
    if image_hash_registry is None:
        image_hash_registry = {}

    save_dir.mkdir(parents=True, exist_ok=True)
    results = []
    loop = asyncio.get_running_loop()
    safe_title = clean_title(ctx.title)
    safe_author = clean_title(ctx.author) if ctx.author else ""
    download_time = datetime.now().strftime("%Y%m%d_%H%M%S")
    referer = ctx.final_url

    image_dedup = ImageDedupChecker()
    video_dedup = VideoDedupChecker()

    # 去重统计（仅用于日志汇总）
    _label = "视频" if file_type == "video" else "图片"
    stat = {"downloaded": 0, "md5_dup": 0, "phash_dup": 0, "small": 0, "failed": 0}
    log(f"  [{_label}去重] pHash 可用={image_dedup.available if file_type == 'image' else video_dedup.available}, "
        f"比对基准: 注册表 {len(image_hash_registry if file_type == 'image' else video_hash_registry)} 条 + 目录 {save_dir}")

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        tasks = []
        for i, url in enumerate(urls):
            ext = Path(urlparse(url).path).suffix
            if not ext or len(ext) > 10:
                ext = ".mp4" if file_type == "video" else ".jpg"

            file_size = get_file_size(url)
            if file_size is not None:
                if file_size < MIN_FILE_SIZE:
                    stat["small"] += 1
                    log(f"  [{i + 1}/{len(urls)}] 跳过 (小于{format_bytes(MIN_FILE_SIZE)}): {url[:80]}...")
                    results.append({
                        "name": "", "url": url, "path": "", "size": format_bytes(file_size),
                        "md5": "", "status": "skipped_small"
                    })
                    continue
                if file_size > MAX_FILE_SIZE:
                    log(f"  [{i + 1}/{len(urls)}] 跳过 (超过{format_bytes(MAX_FILE_SIZE)}): {url[:80]}...")
                    results.append({
                        "name": "", "url": url, "path": "", "size": format_bytes(file_size),
                        "md5": "", "status": "skipped_large"
                    })
                    continue

            prefix = f"{safe_author}_" if safe_author else ""
            final_name = f"{prefix}{safe_title}_{download_time}_{i}{ext}"
            final_path = save_dir / final_name

            log(f"  [{i + 1}/{len(urls)}] 下载中: {url[:80]}...")
            task = loop.run_in_executor(pool, download_file_sync, url, final_path, referer)
            tasks.append((i, url, final_name, final_path, task))

        dedup_deleted: set[str] = set()

        for i, url, final_name, final_path, task in tasks:
            success, info, md5, actual_url, page_url = await task
            if success:
                try:
                    actual_size = final_path.stat().st_size
                except FileNotFoundError:
                    if final_name in dedup_deleted:
                        log(f"  [{i + 1}/{len(urls)}] 删除 (图片pHash重复-较小): {final_name} ({info})")
                        results.append({
                            "name": final_name, "url": url, "path": "", "size": info,
                            "md5": md5, "status": "skipped_image_phash_dup"
                        })
                    else:
                        log(f"  [{i + 1}/{len(urls)}] 失败 (文件丢失): {final_name}")
                        results.append({
                            "name": final_name, "url": url, "path": "", "size": info,
                            "md5": md5, "status": "failed", "error": "文件写入后消失"
                        })
                    continue
                if actual_size < MIN_FILE_SIZE:
                    safe_unlink(final_path)
                    stat["small"] += 1
                    log(f"  [{i + 1}/{len(urls)}] 删除 (实际小于{format_bytes(MIN_FILE_SIZE)}): {final_name} ({format_bytes(actual_size)})")
                    results.append({
                        "name": final_name, "url": url, "path": "", "size": format_bytes(actual_size),
                        "md5": md5, "status": "skipped_small"
                    })
                    continue

                if md5 in md5_registry:
                    safe_unlink(final_path)
                    stat["md5_dup"] += 1
                    log(f"  [{i + 1}/{len(urls)}] 跳过 (MD5重复): {final_name} ({info})")
                    results.append({
                        "name": final_name, "url": url, "path": "", "size": info,
                        "md5": md5, "status": "skipped_duplicate"
                    })
                    continue

                md5_registry.add(md5)

                # 视频下载后检查：pHash 相似度去重（不同码率/编码的同一视频）
                if file_type == "video":
                    if video_dedup.check_and_dedup(final_path, video_hash_registry):
                        # 当前文件被删除（是重复且较小）
                        if not final_path.exists():
                            stat["phash_dup"] += 1
                            log(f"  [{i + 1}/{len(urls)}] 删除 (视频pHash重复-较小): {final_name} ({info})")
                            results.append({
                                "name": final_name, "url": url, "path": "", "size": info,
                                "md5": md5, "status": "skipped_video_phash_dup"
                            })
                            continue
                        else:
                            # 已有文件被删除，当前文件保留
                            log(f"  [{i + 1}/{len(urls)}] 视频pHash重复，保留当前(较大): {final_name} ({info})")

                # 图片下载后检查：表情包尺寸过滤
                if file_type == "image" and image_dedup.is_emoji_by_dimensions(final_path):
                    safe_unlink(final_path)
                    log(f"  [{i + 1}/{len(urls)}] 删除 (表情包): {final_name} ({info})")
                    results.append({
                        "name": final_name, "url": url, "path": "", "size": info,
                        "md5": md5, "status": "skipped_emoji"
                    })
                    continue

                # 图片下载后检查：pHash 相似度去重（先查全局注册表，再查同目录已有文件）
                if file_type == "image":
                    is_dup = image_dedup.check_and_dedup_with_registry(final_path, image_hash_registry)
                    if not is_dup:
                        is_dup = image_dedup.check_and_dedup(final_path, save_dir, deleted_names=dedup_deleted)
                    if is_dup:
                        if not final_path.exists():
                            stat["phash_dup"] += 1
                            log(f"  [{i + 1}/{len(urls)}] 删除 (图片pHash重复-较小): {final_name} ({info})")
                            results.append({
                                "name": final_name, "url": url, "path": "", "size": info,
                                "md5": md5, "status": "skipped_image_phash_dup"
                            })
                            continue
                        else:
                            log(f"  [{i + 1}/{len(urls)}] 图片pHash重复，保留当前(较大): {final_name} ({info})")

                stat["downloaded"] += 1
                log(f"  [{i + 1}/{len(urls)}] 完成: {final_name} ({info})  [来源: {actual_url}]  [页面: {page_url}]")
                results.append({
                    "name": final_name, "url": url, "path": str(final_path),
                    "size": info, "md5": md5, "status": "downloaded"
                })

                # 将成功的图片/视频指纹加入全局注册表
                if file_type == "image" and final_path.exists():
                    ImageDedupChecker.add_to_registry(image_hash_registry, final_path)
                elif file_type == "video" and final_path.exists():
                    fingerprint = video_dedup.compute_fingerprint(final_path)
                    if fingerprint:
                        video_hash_registry[str(final_path)] = fingerprint
            else:
                if final_path.exists():
                    safe_unlink(final_path)
                log(f"  [{i + 1}/{len(urls)}] 失败: {info}")
                stat["failed"] += 1
                results.append({
                    "name": "", "url": url, "path": "", "size": None,
                    "md5": "", "status": "failed", "error": info
                })

    log(f"  [{_label}去重汇总] 保留 {stat['downloaded']} 个, "
        f"MD5重复 {stat['md5_dup']} 个, pHash相似删除 {stat['phash_dup']} 个, "
        f"过小 {stat['small']} 个, 失败 {stat['failed']} 个")

    return results


def extract_urls_from_network(requests: list) -> tuple[list[str], list[str]]:
    """从网络请求中提取视频和图片 URL"""
    video_exts = {".mp4", ".m3u8", ".ts", ".webm", ".mov", ".flv", ".avi", ".mkv"}
    image_exts = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico"}
    audio_exts = {".mp3", ".wav", ".aac", ".ogg", ".m4a", ".flac", ".wma", ".opus"}
    video_mimes = {"video/", "application/vnd.apple.mpegurl", "application/x-mpegURL"}
    image_mimes = {"image/"}

    video_urls = []
    image_urls = []

    for req in requests:
        url = req.get("url", "")
        content_type = req.get("contentType", "")
        url_lower = url.lower()

        if url.startswith("data:") or "1x1" in url:
            continue
        if is_ui_asset(url):
            continue

        is_audio = any(ext in url_lower for ext in audio_exts) or is_audio_stream_url(url)
        if is_audio:
            continue

        is_video = any(ext in url_lower for ext in video_exts)
        if not is_video:
            is_video = any(content_type.startswith(m) for m in video_mimes)
        if is_video and url not in video_urls:
            video_urls.append(url)
            continue

        is_image = any(ext in url_lower for ext in image_exts)
        if not is_image:
            is_image = any(content_type.startswith(m) for m in image_mimes)
        if is_image and url not in image_urls:
            image_urls.append(url)

    return video_urls, image_urls


def deduplicate_videos(urls: list[str]) -> list[str]:
    """对视频去重：同一 file_id 只保留最高码率，按质量降序排列

    通过提取 URL 路径中最后一个非空段作为 file_id 来分组。
    兼容两种格式：
      /path/to/video_id?param=value     （无末尾斜杠）
      /path/to/video_id/?param=value    （有末尾斜杠，抖音常用格式）
    """
    groups = {}
    for url in urls:
        br_match = re.search(r'[?&]br=(\d+)', url)
        file_match = re.search(r'/([^/?]+)(?:/)?\?', url)
        key = file_match.group(1) if file_match else url
        br = int(br_match.group(1)) if br_match else 0
        if key not in groups or br > groups[key][1]:
            groups[key] = (url, br)
    return sorted([v[0] for v in groups.values()], key=lambda u: _video_quality_score(u), reverse=True)


def _video_quality_score(url: str) -> int:
    """从视频 URL 提取质量分数"""
    br_match = re.search(r'[?&]br=(\d+)', url)
    if br_match:
        return int(br_match.group(1))
    return 0


def sort_images_by_quality(urls: list[str]) -> list[str]:
    """同一图片去重：按 URL 路径分组，每组只保留最高分辨率版本，过滤垃圾缩略图"""
    groups: dict[str, list[tuple[str, int]]] = {}
    for u in urls:
        key = _image_identity(u)
        score = _image_quality_score(u)
        groups.setdefault(key, []).append((u, score))

    _MIN_AREA = 200 * 200  # 图片面积低于此值视为垃圾缩略图
    result = []
    for key, candidates in groups.items():
        candidates.sort(key=lambda x: x[1], reverse=True)
        best_url, best_score = candidates[0]
        # 过滤垃圾缩略图：最高分辨率仍低于最小面积阈值
        if best_score > 0 and best_score < _MIN_AREA:
            continue
        result.append(best_url)
    return result


def _image_identity(url: str) -> str:
    """提取图片的身份标识，同一图片的不同分辨率版本和不同格式应有相同标识。
    去掉 URL 中的尺寸标记（如 _720x1280、~tplv-dy-xxx）、文件扩展名和查询参数。"""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    path = parsed.path
    # 去掉后缀中的尺寸标记
    path = re.sub(r'[~_](\d{2,4})x(\d{2,4})', '', path)
    # 去掉 ~tplv-dy-xxx 等模板标记
    path = re.sub(r'~tplv-[a-z0-9-]+', '', path)
    # 去掉文件扩展名，同一图片不同格式（webp/jpeg）应归为一组
    path = re.sub(r'\.[a-z0-9]+$', '', path, flags=re.IGNORECASE)
    return path


def _image_quality_score(url: str) -> int:
    """从 URL 估算图片质量分数（越高越好）。URL 中常含 '720x1280' 这样的尺寸。"""
    dim_match = re.search(r'[~_](\d{2,4})x(\d{2,4})', url)
    if dim_match:
        w, h = int(dim_match.group(1)), int(dim_match.group(2))
        return w * h
    return 0
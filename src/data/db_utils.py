# -*- coding: utf-8 -*-
"""SQLite 数据库工具，用于 URL 去重"""

import os
import sqlite3
import time
import random
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse


# 抖音作品 URL 中的作品 ID（兼容 /video/ /note/ /slides/ 以及 modal_id/aweme_id 参数）
_DOUYIN_WORK_PATH_RE = re.compile(r"/(video|note|slides)/(\d{15,22})")
_DOUYIN_WORK_QUERY_RE = re.compile(r"[?&](?:modal_id|aweme_id)=(\d{15,22})")


def extract_douyin_aweme_id(url: str) -> str:
    """从抖音作品链接中提取作品 aweme_id，取不到返回空字符串"""
    if not url:
        return ""
    m = _DOUYIN_WORK_PATH_RE.search(url)
    if m:
        return m.group(2)
    m = _DOUYIN_WORK_QUERY_RE.search(url)
    return m.group(1) if m else ""


def canonicalize_douyin_final_url(url: str) -> str:
    """规范化抖音作品最终地址，去掉 tracking query 等变体，统一用于去重比对。

    例：
      https://www.douyin.com/video/1234567890123456789?previous_page=app_code_link
      -> https://www.douyin.com/video/1234567890123456789
    非抖音作品 URL 原样返回。
    """
    raw = (url or "").strip()
    if not raw:
        return raw
    try:
        host = (urlparse(raw).netloc or "").lower()
    except Exception:
        host = ""
    if "douyin.com" not in host:
        return raw
    m = _DOUYIN_WORK_PATH_RE.search(raw)
    if m:
        kind = m.group(1)
        if kind == "slides":
            kind = "note"
        return f"https://www.douyin.com/{kind}/{m.group(2)}"
    m = _DOUYIN_WORK_QUERY_RE.search(raw)
    if m:
        return f"https://www.douyin.com/video/{m.group(1)}"
    return raw


def _find_final_url_row(cursor, final_url: str) -> dict | None:
    """在 details_page_final_url 中查找最终地址记录。

    优先精确匹配；再按规范化地址匹配；最后按作品 aweme_id 匹配，
    以兼容历史记录中带 query 参数的最终地址与 /video/ /note/ 等价地址。
    """
    raw = (final_url or "").strip()
    if not raw:
        return None
    cursor.execute(
        "SELECT final_url, short_url, create_time FROM details_page_final_url WHERE final_url=?",
        (raw,),
    )
    row = cursor.fetchone()
    if row:
        return {"short_url": row[1], "create_time": row[2]}

    canonical = canonicalize_douyin_final_url(raw)
    if canonical and canonical != raw:
        cursor.execute(
            "SELECT final_url, short_url, create_time FROM details_page_final_url WHERE final_url=?",
            (canonical,),
        )
        row = cursor.fetchone()
        if row:
            return {"short_url": row[1], "create_time": row[2]}

    aweme_id = extract_douyin_aweme_id(raw)
    if aweme_id:
        like = f"%{aweme_id}%"
        cursor.execute(
            "SELECT final_url, short_url, create_time FROM details_page_final_url "
            "WHERE final_url LIKE ? OR short_url LIKE ?",
            (like, like),
        )
        for existing_final, short_url, create_time in cursor.fetchall():
            if (extract_douyin_aweme_id(existing_final) == aweme_id
                    or extract_douyin_aweme_id(short_url) == aweme_id):
                return {"short_url": short_url, "create_time": create_time}
    return None


class FileLock:
    """跨进程文件锁，用于协调多个进程对同一 SQLite 数据库的写入操作"""

    def __init__(self, db_file: str, timeout: float = 60):
        self.lock_file = db_file + ".lock"
        self.timeout = timeout
        self._acquired = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """判断指定 PID 的进程是否仍在运行（跨平台，无需额外依赖）。

        Windows 上 os.kill(pid, 0) 的行为：
          - 进程存在且有权限 → 正常返回
          - 进程存在但无权限访问（如 System 进程）→ PermissionError → 视为存活
          - 进程不存在 → OSError(winerror=11) → 视为已退出
        """
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError as e:
            winerr = getattr(e, "winerror", None)
            if winerr is not None:
                return winerr != 11
            errno = getattr(e, "errno", None)
            if errno is not None and errno in (3, 8):
                return False
            return True
        return True

    def _read_lock_info(self) -> tuple[int | None, float | None]:
        """读取锁文件内容，返回 (pid, timestamp)；读不到返回 (None, None)"""
        try:
            with open(self.lock_file, "rb") as f:
                raw = f.read().decode(errors="ignore").strip()
            if not raw:
                return None, None
            lines = raw.splitlines()
            pid = int(lines[0]) if lines and lines[0].isdigit() else None
            ts = float(lines[1]) if len(lines) > 1 and lines[1] else None
            return pid, ts
        except (FileNotFoundError, PermissionError, ValueError, OSError):
            return None, None

    def _try_unlink_with_retry(self, max_wait: float = 5.0) -> bool:
        """尝试删除锁文件，带重试（应对网盘同步进程短暂占用句柄的情况）。返回是否成功删除。"""
        deadline = time.time() + max_wait
        attempt = 0
        while True:
            try:
                os.unlink(self.lock_file)
                return True
            except FileNotFoundError:
                return True
            except PermissionError:
                if time.time() >= deadline:
                    return False
                time.sleep(0.2 + min(attempt * 0.1, 0.5))
                attempt += 1
            except OSError:
                return False

    def acquire(self) -> bool:
        """尝试获取锁，支持超时"""
        start = time.time()
        while True:
            try:
                fd = os.open(self.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()}\n{time.time()}".encode())
                os.close(fd)
                self._acquired = True
                return True
            except FileExistsError:
                self._cleanup_stale()
                if time.time() - start > self.timeout:
                    return False
                time.sleep(0.5 + random.random() * 0.5)

    def release(self):
        if self._acquired:
            self._try_unlink_with_retry(max_wait=8.0)
            self._acquired = False

    def _cleanup_stale(self):
        """清理僵死锁文件：
        1. 锁中记录的 PID 已不存在 → 立即清理
        2. 锁文件修改时间超过 120 秒 → 视为僵死清理
        """
        try:
            mtime = os.path.getmtime(self.lock_file)
        except FileNotFoundError:
            return
        except OSError:
            return

        pid, _ = self._read_lock_info()
        stale_by_pid = pid is not None and not self._pid_alive(pid)
        stale_by_time = time.time() - mtime > 120

        if stale_by_pid or stale_by_time:
            self._try_unlink_with_retry(max_wait=3.0)

    def __enter__(self):
        if not self.acquire():
            raise TimeoutError(f"无法获取数据库锁 {self.lock_file}，可能有其他进程正在写入")
        return self

    def __exit__(self, *args):
        self.release()
        return False


class DBUtils:
    """SQLite 数据库工具，与 dy_detail_python 共享 details_page 表"""

    def __init__(self, db_file: str = None):
        if db_file is None:
            import config
            db_file = config.DB_FILE
        self.db_file = db_file
        self._init_table()
        self._init_skipped_table()
        self._init_config_table()
        self._init_cookies_table()
        self._init_final_url_table()
        self._init_album_table()

    def lock_db(self, timeout: float = 60) -> FileLock:
        """获取数据库写锁，用于阻止其他进程同时写入。返回上下文管理器。"""
        return FileLock(self.db_file, timeout=timeout)

    def _init_table(self) -> None:
        conn, cursor = self._connect()
        try:
            cursor.execute("PRAGMA table_info(details_page)")
            columns = [col[1] for col in cursor.fetchall()]
            if not columns:
                cursor.execute("""
                    CREATE TABLE details_page (
                        url TEXT PRIMARY KEY NOT NULL,
                        album_name TEXT DEFAULT "",
                        album_code TEXT DEFAULT "",
                        remark TEXT DEFAULT "",
                        create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
            else:
                for col, col_type in [
                    ("create_time", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                    ("update_time", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                    ("album_code", "TEXT DEFAULT ''"),
                    ("sync_status", "TEXT DEFAULT ''"),
                    ("sync_time", "TEXT DEFAULT ''"),
                ]:
                    if col not in columns:
                        cursor.execute(
                            f"ALTER TABLE details_page ADD COLUMN {col} {col_type}"
                        )
            conn.commit()
        finally:
            cursor.close()
            conn.close()

    def _init_config_table(self) -> None:
        conn, cursor = self._connect()
        try:
            cursor.execute("PRAGMA table_info(config)")
            columns = [col[1] for col in cursor.fetchall()]
            if not columns:
                cursor.execute("""
                    CREATE TABLE config (
                        key TEXT PRIMARY KEY NOT NULL,
                        value TEXT DEFAULT ""
                    )
                """)
                conn.commit()
        finally:
            cursor.close()
            conn.close()

    def _init_cookies_table(self) -> None:
        conn, cursor = self._connect()
        try:
            cursor.execute("PRAGMA table_info(cookies)")
            columns = [col[1] for col in cursor.fetchall()]
            if not columns:
                cursor.execute("""
                    CREATE TABLE cookies (
                        domain TEXT NOT NULL,
                        name TEXT NOT NULL,
                        path TEXT NOT NULL,
                        value TEXT DEFAULT "",
                        secure INTEGER DEFAULT 0,
                        http_only INTEGER DEFAULT 0,
                        same_site TEXT DEFAULT "Lax",
                        expires REAL DEFAULT -1,
                        update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (domain, name, path)
                    )
                """)
            else:
                for col, col_type in [
                    ("path", "TEXT NOT NULL DEFAULT '/'"),
                    ("secure", "INTEGER DEFAULT 0"),
                    ("http_only", "INTEGER DEFAULT 0"),
                    ("same_site", "TEXT DEFAULT 'Lax'"),
                    ("expires", "REAL DEFAULT -1"),
                    ("update_time", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                    ("sync_status", "TEXT DEFAULT ''"),
                    ("sync_time", "TEXT DEFAULT ''"),
                ]:
                    if col not in columns:
                        try:
                            cursor.execute(
                                f"ALTER TABLE cookies ADD COLUMN {col} {col_type}"
                            )
                        except sqlite3.OperationalError:
                            pass
            conn.commit()
        finally:
            cursor.close()
            conn.close()

    def _init_final_url_table(self) -> None:
        """创建长链接映射表，用于记录短链接→最终跳转地址的映射，防止同一作品被不同短链接重复处理"""
        conn, cursor = self._connect()
        try:
            cursor.execute("PRAGMA table_info(details_page_final_url)")
            columns = [col[1] for col in cursor.fetchall()]
            if not columns:
                cursor.execute("""
                    CREATE TABLE details_page_final_url (
                        final_url TEXT PRIMARY KEY NOT NULL,
                        short_url TEXT DEFAULT "",
                        create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
            else:
                for col, col_type in [
                    ("create_time", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                    ("sync_status", "TEXT DEFAULT ''"),
                    ("sync_time", "TEXT DEFAULT ''"),
                ]:
                    if col not in columns:
                        cursor.execute(
                            f"ALTER TABLE details_page_final_url ADD COLUMN {col} {col_type}"
                        )
            conn.commit()
        finally:
            cursor.close()
            conn.close()

    def _init_album_table(self) -> None:
        """确保 album 表存在（唯一的博主主页维护表，合并了 album_info / album_refresh_history）"""
        conn, cursor = self._connect()
        try:
            cursor.execute("PRAGMA table_info(album)")
            columns = [col[1] for col in cursor.fetchall()]
            if not columns:
                cursor.execute("""
                    CREATE TABLE album (
                        name TEXT,
                        path_name TEXT,
                        album_url TEXT,
                        album_collection_url TEXT,
                        remark TEXT,
                        create_time TEXT,
                        update_time TEXT,
                        album_code TEXT,
                        is_refresh INTEGER DEFAULT 0,
                        date_id TEXT DEFAULT ''
                    )
                """)
                conn.commit()
            elif "date_id" not in columns:
                cursor.execute("ALTER TABLE album ADD COLUMN date_id TEXT DEFAULT ''")
                conn.commit()
        finally:
            cursor.close()
            conn.close()

    def upsert_album(
        self,
        name: str = "",
        path_name: str = "",
        album_url: str = "",
        album_collection_url: str = "",
        album_code: str = "",
        remark: str | None = None,
        date_id: str = "",
    ) -> str:
        """维护 album 表（采集/刷新过的博主主页，单表统一维护）：按 album_url 去重。

        字段口径：
          name/path_name    博主昵称 / 保存文件夹名
          album_url         抖音主页地址
          album_collection_url  主页分享短链
          album_code        主播编码（抖音号 unique_id 优先，空则 short_id）
          date_id           刷新日期（YYYY-MM-DD，默认取当天北京时间）
          update_time       最近维护时间；create_time/remark/is_refresh 保持原值

        已存在：非空字段才覆盖，date_id/update_time 总是刷新为本次值；
        不存在：插入新记录，is_refresh 默认 0。
        返回 'inserted' 或 'updated'。
        """
        album_url = (album_url or "").strip()
        if not album_url:
            raise ValueError("album_url 不能为空")
        name = (name or "").strip()
        path_name = (path_name or "").strip()
        album_collection_url = (album_collection_url or "").strip()
        album_code = (album_code or "").strip()
        beijing_now = datetime.utcnow() + timedelta(hours=8)
        beijing_time = beijing_now.strftime("%Y-%m-%d %H:%M:%S")
        date_id = (date_id or "").strip() or beijing_now.strftime("%Y-%m-%d")

        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute(
                        "SELECT rowid, name, path_name, album_code, album_collection_url "
                        "FROM album WHERE album_url=?",
                        (album_url,),
                    )
                    row = cursor.fetchone()
                    if row:
                        rowid, old_name, old_path, old_code, old_collection = row
                        new_name = name or (old_name or "")
                        new_path = path_name or (old_path or "") or new_name
                        new_code = album_code or (old_code or "")
                        new_collection = album_collection_url or old_collection
                        cursor.execute(
                            "UPDATE album SET name=?, path_name=?, album_code=?, "
                            "album_collection_url=?, date_id=?, update_time=? WHERE rowid=?",
                            (
                                new_name,
                                new_path,
                                new_code,
                                new_collection,
                                date_id,
                                beijing_time,
                                rowid,
                            ),
                        )
                        conn.commit()
                        return "updated"
                    cursor.execute(
                        "INSERT INTO album (name, path_name, album_url, album_collection_url, "
                        "remark, create_time, update_time, album_code, is_refresh, date_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                        (
                            name,
                            path_name or name,
                            album_url,
                            album_collection_url or None,
                            "" if remark is None else remark,
                            beijing_time,
                            beijing_time,
                            album_code,
                            date_id,
                        ),
                    )
                    conn.commit()
                    return "inserted"
                finally:
                    cursor.close()
                    conn.close()
        return self._retry_write(_do_write)

    def is_final_url_exist(self, final_url: str) -> bool:
        """检查最终跳转地址是否已被处理过（兼容 query 参数与作品 ID 等价地址）"""
        return self.get_by_final_url(final_url) is not None

    def get_by_final_url(self, final_url: str) -> dict | None:
        """查询长链接的处理记录，返回 {short_url, create_time} 或 None。

        兼容：
          - 历史记录中带 query 参数的 final_url（如 ?previous_page=...）
          - 无 query 的标准作品地址
          - 同一作品 ID 的 /video/、/note/、/slides/ 地址
        """
        conn, cursor = self._connect()
        try:
            return _find_final_url_row(cursor, final_url)
        finally:
            cursor.close()
            conn.close()

    def insert_final_url(self, final_url: str, short_url: str = "") -> None:
        """记录最终跳转地址与短链接的映射关系"""
        beijing_time = (datetime.utcnow() + timedelta(hours=8)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        stored_final = canonicalize_douyin_final_url(final_url)
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    # 精确匹配与作品 ID 等价去重，避免同一作品因 query 差异重复写入
                    if _find_final_url_row(cursor, stored_final):
                        return
                    cursor.execute(
                        "INSERT INTO details_page_final_url (final_url, short_url, create_time) "
                        "VALUES (?, ?, ?)",
                        (stored_final, short_url.strip(), beijing_time),
                    )
                    conn.commit()
                finally:
                    cursor.close()
                    conn.close()
        self._retry_write(_do_write)

    def _init_skipped_table(self) -> None:
        """创建跳过记录表，与 details_page 结构一致，用于记录无成功下载的 URL"""
        conn, cursor = self._connect()
        try:
            cursor.execute("PRAGMA table_info(details_page_skipped)")
            columns = [col[1] for col in cursor.fetchall()]
            if not columns:
                cursor.execute("""
                    CREATE TABLE details_page_skipped (
                        url TEXT PRIMARY KEY NOT NULL,
                        album_name TEXT DEFAULT "",
                        album_code TEXT DEFAULT "",
                        remark TEXT DEFAULT "",
                        skip_reason TEXT DEFAULT "",
                        create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
            else:
                for col, col_type in [
                    ("create_time", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                    ("update_time", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                    ("album_code", "TEXT DEFAULT ''"),
                    ("skip_reason", "TEXT DEFAULT ''"),
                    ("sync_status", "TEXT DEFAULT ''"),
                    ("sync_time", "TEXT DEFAULT ''"),
                ]:
                    if col not in columns:
                        cursor.execute(
                            f"ALTER TABLE details_page_skipped ADD COLUMN {col} {col_type}"
                        )
            conn.commit()
        finally:
            cursor.close()
            conn.close()

    def get_all_config(self) -> dict[str, str]:
        conn, cursor = self._connect()
        try:
            cursor.execute("SELECT key, value FROM config")
            rows = cursor.fetchall()
            return {row[0]: row[1] for row in rows}
        finally:
            cursor.close()
            conn.close()

    def get_config(self, key: str) -> str | None:
        conn, cursor = self._connect()
        try:
            cursor.execute("SELECT value FROM config WHERE key=?", (key,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            cursor.close()
            conn.close()

    def set_config(self, key: str, value: str) -> None:
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute(
                        "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
                        (key, value),
                    )
                    conn.commit()
                finally:
                    cursor.close()
                    conn.close()
        self._retry_write(_do_write)

    def init_config(self, defaults: dict[str, str]) -> None:
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute("SELECT COUNT(*) FROM config")
                    if cursor.fetchone()[0] == 0:
                        cursor.executemany(
                            "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
                            defaults.items(),
                        )
                        conn.commit()
                finally:
                    cursor.close()
                    conn.close()
        self._retry_write(_do_write)

    def _connect(self):
        conn = sqlite3.connect(self.db_file, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        cursor = conn.cursor()
        return conn, cursor

    def _retry_write(self, operation, max_retries=8, base_delay=0.5):
        """带指数退避的写操作重试，应对数据库被其他进程锁定的情况"""
        last_error = None
        for attempt in range(max_retries):
            try:
                return operation()
            except sqlite3.OperationalError as e:
                last_error = e
                if "readonly" in str(e).lower():
                    delay = base_delay * (2 ** attempt)
                    time.sleep(delay)
                    continue
                raise
        raise last_error # type: ignore

    def is_exist(self, url: str) -> bool:
        conn, cursor = self._connect()
        try:
            cursor.execute("SELECT 1 FROM details_page WHERE url=?", (url.strip(),))
            return cursor.fetchone() is not None
        finally:
            cursor.close()
            conn.close()

    def get_info(self, url: str) -> dict | None:
        """查询 URL 的处理记录，返回 {album_name, album_code, create_time} 或 None"""
        conn, cursor = self._connect()
        try:
            cursor.execute(
                "SELECT album_name, album_code, create_time FROM details_page WHERE url=?",
                (url.strip(),)
            )
            row = cursor.fetchone()
            if row:
                return {"album_name": row[0], "album_code": row[1], "create_time": row[2]}
            return None
        finally:
            cursor.close()
            conn.close()

    def insert(self, url: str, album_name: str = "", album_code: str = "", remark: str = "") -> None:
        beijing_time = (datetime.utcnow() + timedelta(hours=8)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute(
                        "SELECT 1 FROM details_page WHERE url=?", (url.strip(),)
                    )
                    if cursor.fetchone():
                        return
                    cursor.execute(
                        "INSERT INTO details_page (url, album_name, album_code, remark, create_time, update_time) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (url.strip(), album_name.strip(), album_code.strip(), remark.strip(), beijing_time, beijing_time),
                    )
                    conn.commit()
                finally:
                    cursor.close()
                    conn.close()
        self._retry_write(_do_write)

    def is_skipped_exist(self, url: str) -> bool:
        conn, cursor = self._connect()
        try:
            cursor.execute("SELECT 1 FROM details_page_skipped WHERE url=?", (url.strip(),))
            return cursor.fetchone() is not None
        finally:
            cursor.close()
            conn.close()

    def get_skipped_info(self, url: str) -> dict | None:
        conn, cursor = self._connect()
        try:
            cursor.execute(
                "SELECT album_name, album_code, create_time, skip_reason FROM details_page_skipped WHERE url=?",
                (url.strip(),)
            )
            row = cursor.fetchone()
            if row:
                return {"album_name": row[0], "album_code": row[1], "create_time": row[2], "skip_reason": row[3]}
            return None
        finally:
            cursor.close()
            conn.close()

    def insert_skipped(self, url: str, album_name: str = "", album_code: str = "", remark: str = "", skip_reason: str = "") -> None:
        beijing_time = (datetime.utcnow() + timedelta(hours=8)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute(
                        "SELECT 1 FROM details_page_skipped WHERE url=?", (url.strip(),)
                    )
                    if cursor.fetchone():
                        return
                    cursor.execute(
                        "SELECT 1 FROM details_page WHERE url=?", (url.strip(),)
                    )
                    if cursor.fetchone():
                        return
                    cursor.execute(
                        "INSERT INTO details_page_skipped (url, album_name, album_code, remark, skip_reason, create_time, update_time) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (url.strip(), album_name.strip(), album_code.strip(), remark.strip(), skip_reason.strip(), beijing_time, beijing_time),
                    )
                    conn.commit()
                finally:
                    cursor.close()
                    conn.close()
        self._retry_write(_do_write)

    def get_empty_album_code_urls(self, days: int = 3) -> list[dict]:
        """查询最近 N 天内 album_code 为空的记录，返回 [{url, album_name, create_time}]"""
        conn, cursor = self._connect()
        try:
            cursor.execute(
                "SELECT url, album_name, remark, create_time FROM details_page "
                "WHERE (album_code IS NULL OR album_code = '') "
                "AND create_time >= datetime('now', 'localtime', ?) "
                "ORDER BY create_time DESC",
                (f"-{days} days",)
            )
            rows = cursor.fetchall()
            return [
                {"url": r[0], "album_name": r[1], "remark": r[2], "create_time": r[3]}
                for r in rows
            ]
        finally:
            cursor.close()
            conn.close()

    def get_by_album_code(self, album_code: str) -> list[dict]:
        """查询指定 album_code 的记录，返回 [{url, album_name, create_time}]"""
        conn, cursor = self._connect()
        try:
            cursor.execute(
                "SELECT url, album_name, remark, create_time FROM details_page "
                "WHERE album_code = ? "
                "ORDER BY create_time DESC",
                (album_code,)
            )
            rows = cursor.fetchall()
            return [
                {"url": r[0], "album_name": r[1], "remark": r[2], "create_time": r[3]}
                for r in rows
            ]
        finally:
            cursor.close()
            conn.close()

    def get_all_recent_urls(self, days: int = 3) -> list[dict]:
        """查询最近 N 天内所有记录（用于调试补刷），返回 [{url, album_name, create_time}]"""
        conn, cursor = self._connect()
        try:
            cursor.execute(
                "SELECT url, album_name, remark, album_code, create_time FROM details_page "
                "WHERE create_time >= datetime('now', 'localtime', ?) "
                "ORDER BY create_time DESC",
                (f"-{days} days",)
            )
            rows = cursor.fetchall()
            return [
                {"url": r[0], "album_name": r[1], "remark": r[2], "album_code": r[3], "create_time": r[4]}
                for r in rows
            ]
        finally:
            cursor.close()
            conn.close()

    def update_album_code(self, url: str, album_code: str) -> bool:
        """更新指定 URL 的 album_code 和 update_time，返回是否成功"""
        beijing_time = (datetime.utcnow() + timedelta(hours=8)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute(
                        "UPDATE details_page SET album_code=?, update_time=? WHERE url=?",
                        (album_code.strip(), beijing_time, url.strip()),
                    )
                    conn.commit()
                    return cursor.rowcount > 0
                finally:
                    cursor.close()
                    conn.close()
        return self._retry_write(_do_write)

    def get_cookies(self, domain: str = ".douyin.com") -> list[dict]:
        conn, cursor = self._connect()
        try:
            cursor.execute(
                "SELECT name, value, domain, path, secure, http_only, same_site, expires "
                "FROM cookies WHERE domain LIKE ?",
                (f"%{domain}%",),
            )
            rows = cursor.fetchall()
            result = []
            for row in rows:
                cookie = {
                    "name": row[0],
                    "value": row[1],
                    "domain": row[2],
                    "path": row[3],
                    "secure": bool(row[4]),
                    "httpOnly": bool(row[5]),
                    "sameSite": row[6],
                }
                if row[7] and row[7] > 0:
                    cookie["expires"] = row[7]
                result.append(cookie)
            return result
        finally:
            cursor.close()
            conn.close()

    def save_cookies(self, cookies: list[dict]) -> None:
        beijing_time = (datetime.utcnow() + timedelta(hours=8)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        def _do_write():
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    rows = []
                    for c in cookies:
                        rows.append((
                            c.get("domain", ""),
                            c.get("name", ""),
                            c.get("path", "/"),
                            c.get("value", ""),
                            1 if c.get("secure") or c.get("Secure") else 0,
                            1 if c.get("httpOnly") or c.get("http_only") else 0,
                            c.get("sameSite") or c.get("same_site") or "Lax",
                            c.get("expires") or c.get("Expires") or -1,
                            beijing_time,
                        ))
                    cursor.executemany(
                        "INSERT OR REPLACE INTO cookies "
                        "(domain, name, path, value, secure, http_only, same_site, expires, update_time) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                    conn.commit()
                finally:
                    cursor.close()
                    conn.close()
        self._retry_write(_do_write)

    def clear_cookies(self, domain: str = ".douyin.com") -> int:
        def _do_write() -> int:
            with self.lock_db():
                conn, cursor = self._connect()
                try:
                    cursor.execute("DELETE FROM cookies WHERE domain LIKE ?", (f"%{domain}%",))
                    count = cursor.rowcount
                    conn.commit()
                    return count
                finally:
                    cursor.close()
                    conn.close()
        return self._retry_write(_do_write)
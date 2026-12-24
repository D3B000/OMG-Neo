"""omg.core.submodule_pins — 下载阶段解析官方 tag 的 submodule gitlink 并缓存。

背景
----
官方源码以 tag ZIP 分发：没有 ``.git``，submodule 目录为空且**丢失 gitlink
提交号**（``.gitmodules`` 只保留 path/url）。仅靠静态公共池时，新版本若升级
submodule 提交就可能用到过期头文件。本模块在源码下载落位后 best-effort：

1. 读源码根 ``.gitmodules`` 取得 submodule 的 path/url；
2. 用 GitHub contents API（``?ref=<tag>``）取每个 submodule 的 commit SHA；
3. 缺失的精确缓存经 ``archive/<sha>.zip`` 下载并解压到
   ``<pool>/_pinned/<owner>__<repo>/<sha>/``，写 ``.omg-pinned.json`` 标记；
4. 写源码根 ``.omg-submodule-pins.json``，供 :mod:`source_prep` 只读布置。

任何网络/IO 失败都只记录失败状态、不抛异常：由 source_prep 回退旧公共池
（H4 兼容路径）并提示“未校验提交”。

网络请求统一复用 :mod:`omg.core.download` 的代理 failover 与取消支持。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import zipfile
from typing import Callable, Optional
from urllib.parse import quote

from omg.core import download, source_prep, updates
from omg.core.logging_setup import logger

DEFAULT_SUPER_REPO = "SpectrumQT/XXMI-Libs-Package"
_API_TIMEOUT = 15


def _emit(status_cb: Optional[Callable[[str], None]], text: str) -> None:
    if not status_cb:
        return
    try:
        status_cb(text)
    except Exception:
        pass


def _api_gitlink_url(super_repo: str, rel_path: str, tag: str) -> str:
    repo = (super_repo or "").strip().strip("/")
    path = quote(rel_path.replace(os.sep, "/"), safe="/")
    return (f"https://api.github.com/repos/{repo}/contents/"
            f"{path}?ref={quote(str(tag), safe='')}")


def _resolve_one(sub: dict, *, super_repo: str, tag: str,
                 should_cancel=None) -> dict:
    """查询单个 submodule 的 gitlink；失败返回 sha 为空的条目。"""
    rel = sub["path"]
    url = sub.get("url", "")
    api_url = _api_gitlink_url(super_repo, rel, tag)
    try:
        data = download.fetch_json_api_smart(
            api_url, timeout=_API_TIMEOUT, should_cancel=should_cancel)
    except Exception as e:
        logger.warning("读取 submodule gitlink 失败 %s: %s", rel, e)
        data = None
    sha = ""
    resolved_url = url
    if isinstance(data, dict) and data.get("type") == "submodule":
        raw = str(data.get("sha") or "").strip().lower()
        if source_prep._SHA40_RE.match(raw):
            sha = raw
            api_sub_url = str(data.get("submodule_git_url") or "")
            if source_prep.pinned_repo_slug(url):
                resolved_url = url
            elif source_prep.pinned_repo_slug(api_sub_url):
                resolved_url = api_sub_url
    return {"path": rel, "url": resolved_url, "sha": sha,
            "cacheState": "api-failed" if not sha else "pending"}


def ensure_pinned_cache(pool_root: str, url: str, sha: str,
                        status_cb: Optional[Callable[[str], None]] = None,
                        should_cancel=None) -> bool:
    """确保 ``_pinned/<owner>__<repo>/<sha>/`` 缓存可用；必要时下载解压。

    先写临时目录并校验 marker 再原子改名为正式缓存；已存在且校验通过时跳过。
    任何失败返回 False（不抛），调用方据此回退旧池。
    """
    cache = source_prep.pinned_cache_dir(pool_root, url, sha)
    if not cache:
        return False
    if source_prep.pinned_cache_ready(cache, url, sha):
        return True
    parts = source_prep.github_repo_parts(url)
    if not parts:
        return False
    owner, repo = parts
    archive_url = f"https://github.com/{owner}/{repo}/archive/{sha}.zip"
    parent = os.path.dirname(cache)
    tmp_root: Optional[str] = None
    stage: Optional[str] = None
    try:
        os.makedirs(parent, exist_ok=True)
        tmp_root = tempfile.mkdtemp(prefix=f".{sha[:8]}-", dir=parent)
        zip_path = os.path.join(tmp_root, "sub.zip")
        _emit(status_cb, f"正在下载子模块 {repo}（{sha[:7]}）…")
        ok, err = download.download_file_smart(
            archive_url, zip_path, should_cancel=should_cancel)
        if not ok:
            logger.warning("子模块下载失败 %s@%s: %s", repo, sha[:7], err)
            return False
        extract_dir = os.path.join(tmp_root, "x")
        os.makedirs(extract_dir, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            updates.safe_extract_zip(zf, extract_dir, should_cancel=should_cancel)
        top = extract_dir
        entries = os.listdir(extract_dir)
        if len(entries) == 1 and os.path.isdir(os.path.join(extract_dir, entries[0])):
            top = os.path.join(extract_dir, entries[0])
        stage = os.path.join(
            parent, f".stage-{sha[:12]}-{os.getpid()}-{int(time.time() * 1000)}")
        if os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)
        shutil.move(top, stage)
        marker_data = {"url": url, "sha": sha, "fetchedAt": int(time.time()),
                       "source": archive_url}
        source_prep._atomic_write_text(
            os.path.join(stage, source_prep.PIN_MARKER),
            json.dumps(marker_data, ensure_ascii=False, indent=2))
        # 并发场景：其余进程可能已写好同一 SHA 缓存
        if os.path.isdir(cache) and source_prep.pinned_cache_ready(cache, url, sha):
            shutil.rmtree(stage, ignore_errors=True)
            stage = None
            return True
        os.replace(stage, cache)
        stage = None
        return source_prep.pinned_cache_ready(cache, url, sha)
    except updates.ExtractCancelled:
        logger.info("子模块缓存下载已取消: %s@%s", repo, sha[:7])
        return False
    except Exception as e:
        logger.warning("子模块缓存写入失败 %s@%s: %s", repo, sha[:7], e)
        return False
    finally:
        if tmp_root:
            shutil.rmtree(tmp_root, ignore_errors=True)
        if stage and os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)


def sync_submodule_pins(root: str, *, tag: str, version: str = "",
                        super_repo: str = DEFAULT_SUPER_REPO,
                        pool_root: Optional[str] = None,
                        status_cb: Optional[Callable[[str], None]] = None,
                        should_cancel=None) -> Optional[dict]:
    """解析 tag 的 submodule gitlink 并确保缓存，写入源码根 pins 清单。

    Returns:
        dict: 写入的清单；源码无 ``.gitmodules`` 或无可用条目时返回 None。
    """
    if not root or not os.path.isdir(root) or not tag:
        return None
    if not source_prep.is_official(root):
        return None
    subs = source_prep.parse_gitmodules(root)
    if not subs:
        return None
    pool = pool_root or source_prep._pool_root_for(root)
    _emit(status_cb, "正在读取子模块版本…")
    items = []
    api_ok = True
    for sub in subs:
        if should_cancel and should_cancel():
            api_ok = False
            items.append({"path": sub["path"], "url": sub.get("url", ""),
                          "sha": "", "cacheState": "api-failed"})
            continue
        entry = _resolve_one(sub, super_repo=super_repo, tag=tag,
                             should_cancel=should_cancel)
        if not entry.get("sha"):
            api_ok = False
            items.append(entry)
            continue
        cache_ok = ensure_pinned_cache(
            pool, entry["url"], entry["sha"],
            status_cb=status_cb, should_cancel=should_cancel)
        entry["cacheState"] = "ready" if cache_ok else "download-failed"
        items.append(entry)
    manifest = {
        "version": version,
        "tag": tag,
        "resolvedAt": int(time.time()),
        "apiOk": api_ok,
        "submodules": items,
    }
    try:
        source_prep._atomic_write_text(
            os.path.join(root, source_prep.PINS_MANIFEST),
            json.dumps(manifest, ensure_ascii=False, indent=2))
    except OSError as e:
        logger.warning("写入 submodule 清单失败: %s", e)
        return None
    return manifest

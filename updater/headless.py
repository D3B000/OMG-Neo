"""Unattended check/download/apply commands for the bundled updater.

The interactive TUI stays the default. These commands are used by the legacy
backend for silent pre-download and by automation that must run without a key.
Every command prints exactly one JSON object on stdout; progress goes to stderr
unless --silent is set, and always goes to the transaction workspace log.
"""
from __future__ import annotations

from pathlib import Path
import json
import sys
import time

from engine import (UpdateError, Updater, atomic_json, inspect_package,
                    installed_version, resolve_sha256, safe_path)
from sources import (GitHubSource, Release, cached_release, local_package,
                     same_version)

CHECK_CACHE = 'self-update.json'
CHECK_TTL = 6 * 60 * 60
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_UPDATE = 10
EXIT_TIMEOUT = 3


class HeadlessError(UpdateError):
    pass


def resolve_target(explicit: str = '') -> Path:
    """Prefer the explicit path, then the updater's own install directory."""
    if explicit:
        target = local_package(explicit).absolute()
    elif getattr(sys, 'frozen', False):
        target = Path(sys.executable).resolve().parent
    else:
        target = Path.cwd()
    Updater(target).current()
    return target


class Runner:
    def __init__(self, args, source_factory=GitHubSource, updater_factory=Updater,
                 sleep=time.sleep, now=time.time):
        self.args = args
        self.now = now
        self.sleep = sleep
        self.target = resolve_target(args.install_dir)
        self.updater = updater_factory(
            self.target, progress=lambda stage, detail, done=0, total=0:
            self.progress(stage, detail, done, total))
        self.workspace = safe_path(self.updater.workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.cache_path = safe_path(self.workspace / CHECK_CACHE)
        self.log_path = safe_path(self.workspace / 'updater.log')
        self.source = source_factory(
            status=lambda message: self.progress('连接', message),
            progress=lambda stage, detail, done=0, total=0:
            self.progress(stage, detail, done, total))

    def progress(self, stage, detail, done=0, total=0):
        detail = str(detail).replace('\r', ' ').replace('\n', ' ')
        fraction = f' {done}/{total}' if total else ''
        line = f'{stage}{fraction}  {detail}'
        try:
            with self.log_path.open('a', encoding='utf-8') as stream:
                stream.write(f'{time.strftime("%Y-%m-%dT%H:%M:%S")}  {line}\n')
        except OSError:
            pass
        if not getattr(self.args, 'silent', False):
            print('  ' + line[:160], file=sys.stderr, flush=True)

    def cache(self) -> dict:
        if not self.cache_path.is_file():
            return {}
        if self.cache_path.stat().st_size > 65536:
            raise HeadlessError('自更新缓存过大。')
        try:
            data = json.loads(self.cache_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise HeadlessError('自更新缓存无法读取。') from exc
        return data if data.get('schema') == 1 else {}

    def save(self, record: dict):
        atomic_json(self.cache_path, record)

    def check(self, force: bool = False) -> dict:
        record = self.cache()
        if (not force and record.get('status') == 'ok'
                and self.now() - float(record.get('checkedAt', 0)) < CHECK_TTL
                and record.get('current') == installed_version(self.target)):
            return record
        release = self.source.check_latest('Release')
        current = installed_version(self.target)
        record = {
            'schema': 1,
            'status': 'ok',
            'checkedAt': self.now(),
            'current': current,
            'version': release.version,
            'available': not same_version(current, release.version),
            'asset': release.asset_name,
            'sha256': release.sha256,
            'size': release.size,
            'url': release.url,
            'source': release.source,
            'configuration': release.configuration,
            'verified': bool(release.sha256 and release.size),
            'package': '',
        }
        self.save(record)
        return record

    def download(self) -> dict:
        record = self.check(force=getattr(self.args, 'force_check', False))
        if not record['available']:
            return {**record, 'status': 'current'}
        release = Release(record['version'], record['configuration'], record['asset'],
                          record['sha256'], record['url'], record['size'], record['source'])
        downloads = safe_path(self.workspace / 'downloads')
        downloads.mkdir(parents=True, exist_ok=True)
        progress = lambda done, total: self.progress('校验缓存包', record['asset'], done, total)
        cached = cached_release(release, downloads, progress)
        if cached is not None:
            path, package = cached
            self.progress('复用已校验包', path.name)
        else:
            path = self.source.fetch_release(release, downloads)
            package = self.source.package or inspect_package(path, record['sha256'], progress)
        record = {**record, 'package': str(path),
                  'verified': bool(record['verified'] and package.hash_verified)}
        self.save(record)
        return {**record, 'status': 'ready'}

    def apply(self) -> dict:
        if not getattr(self.args, 'yes', False):
            raise HeadlessError('无头安装必须显式传入 --yes。')
        record = self.cache()
        explicit = bool(getattr(self.args, 'package', ''))
        path = local_package(self.args.package or record.get('package', ''))
        if not path or not path.is_absolute():
            raise HeadlessError('没有可安装的预下载包；请先执行 --download。')
        safe_path(path)
        if explicit:
            expected = resolve_sha256(getattr(self.args, 'sha256', ''), path)
        else:
            expected = record.get('sha256', '') if record.get('verified') else ''
        if not expected:
            raise HeadlessError('无人值守安装必须提供外部 SHA-256。')
        package = inspect_package(path, expected, lambda done, total:
                                  self.progress('复核更新包', path.name, done, total))
        if not package.hash_verified:
            raise HeadlessError('无人值守安装需要已校验的更新包。')
        wait = float(getattr(self.args, 'wait_for_exit', 0) or 0)
        if wait < 0:
            raise HeadlessError('--wait-for-exit 不能为负数。')
        if wait:
            deadline = time.monotonic() + wait
            while True:
                running = self.updater.process_check(self.target)
                if not running:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError('等待程序退出超时：' + '；'.join(running))
                self.progress('等待程序退出', '；'.join(running))
                self.sleep(min(0.5, max(0, deadline - time.monotonic())))
        work = self.updater.apply(path, expected, reviewed_sha256=package.sha256)
        self.save({**record, 'status': 'installed', 'checkedAt': self.now(),
                   'package': str(path), 'transaction': work.name})
        metadata = installed_version(self.target)
        return {'status': 'installed', 'version': metadata or record.get('version', ''),
                'sha256': package.sha256, 'transaction': work.name,
                'backup': str(work / 'backup')}


def run(args, **deps) -> int:
    """Execute the requested headless stage; returns a process exit code."""
    try:
        runner = Runner(args, **deps)
        if getattr(args, 'apply', False):
            payload = runner.apply()
            code = EXIT_OK
        elif getattr(args, 'download', False):
            payload = runner.download()
            code = EXIT_OK
        else:
            record = runner.check(force=getattr(args, 'force_check', False))
            payload = {**record, 'status': 'available' if record['available'] else 'current'}
            code = EXIT_UPDATE if record['available'] else EXIT_OK
    except TimeoutError as exc:
        payload, code = {'status': 'timeout', 'error': str(exc)}, EXIT_TIMEOUT
    except Exception as exc:
        payload, code = {'status': 'error', 'error': str(exc)}, EXIT_ERROR
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return code

"""Silent self-update preparation for the Flutter/Python build.

The backend never applies an update. It only asks the bundled updater to check
and pre-download a verified package, then exposes a small status snapshot to the
UI. All file changes happen in the sibling transaction workspace, not in the
installation directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

UPDATER = 'OMG-Neo-Updater.exe'
LEGACY_UPDATER = 'Animibox-Updater.exe'
NAMES = (UPDATER, LEGACY_UPDATER)
CHECK_INTERVAL = 24 * 60 * 60
TIMEOUT = 45


def install_root() -> Path | None:
    """Frozen backend lives in <install>/backend; dev runs have no install root."""
    if not getattr(sys, 'frozen', False):
        return None
    return Path(sys.executable).resolve().parent.parent


def _plain(path: Path):
    for entry in (path, *path.parents):
        if entry.exists() or entry.is_symlink():
            mode = entry.lstat()
            if stat.S_ISLNK(mode.st_mode) or getattr(mode, 'st_file_attributes', 0) & 0x400:
                raise ValueError(f'Self-update path contains a link: {entry}')


def updater_path(install: Path) -> Path | None:
    _plain(install)
    for name in NAMES:
        candidate = install / name
        if candidate.is_file():
            _plain(candidate)
            return candidate
    return None


def record_path(install: Path) -> Path:
    root = Path(install).absolute()
    _plain(root)
    return root.parent / f'.{root.name}.updates' / 'self-update.json'


def summary(install: Path | None) -> dict:
    if not install:
        return {'status': 'unavailable'}
    try:
        path = record_path(install)
        if not path.is_file():
            return {'status': 'idle'}
        if path.stat().st_size > 65536:
            return {'status': 'error', 'error': 'Self-update cache is too large'}
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('schema') != 1 or data.get('status') != 'ok':
            return {'status': 'error', 'error': 'Invalid self-update cache'}
        if data.get('available'):
            state = 'ready' if data.get('verified') and data.get('package') else 'pending'
        else:
            state = 'current'
        return {'status': state, 'version': data.get('version', ''),
                'current': data.get('current', ''), 'checkedAt': data.get('checkedAt', 0),
                'verified': bool(data.get('verified')), 'source': data.get('source', ''),
                'package': data.get('package', '')}
    except (OSError, ValueError) as error:
        return {'status': 'error', 'error': str(error)}


def prepare(install: Path | None, *, enabled=False, timeout=TIMEOUT,
            runner=subprocess.run, now=time.time) -> dict:
    """Run the updater's headless check/download; never touches program files."""
    if not install:
        return {'status': 'unavailable'}
    if not enabled:
        return {'status': 'disabled'}
    previous = summary(install)
    if previous['status'] in ('current', 'ready', 'pending'):
        checked = float(previous.get('checkedAt') or 0)
        package = previous.get('package', '')
        package_ok = previous['status'] != 'ready' or bool(package and Path(package).is_file())
        if package_ok and now() - checked < CHECK_INTERVAL:
            return {**previous, 'status': 'cached'}
    executable = updater_path(install)
    if executable is None:
        return {'status': 'unavailable'}
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    command = [str(executable), '--check', '--download', '--silent',
               '--install-dir', str(install)]
    try:
        completed = runner(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, encoding='utf-8', errors='replace',
                           timeout=timeout, creationflags=flags)
    except Exception as error:
        return {'status': 'error', 'error': str(error)}
    payload = {}
    for line in reversed((completed.stdout or '').splitlines()):
        if line.strip().startswith('{'):
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                payload = candidate
                break
    if completed.returncode not in (0, 10) or payload.get('status') == 'error':
        return {'status': 'error', 'error': payload.get('error') or
                (completed.stderr or '').strip() or f'updater exit {completed.returncode}'}
    current = summary(install)
    if current['status'] in ('current', 'ready', 'pending'):
        return current
    return {'status': 'error', 'error': 'updater finished without a usable cache'}

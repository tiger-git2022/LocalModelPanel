"""检查 GitHub Releases 上的新版本，下载、校验 SHA-256 并替换程序文件。

打包版：把新文件解压到临时文件夹，启动一个隐藏的 PowerShell 脚本后面板退出；
脚本等进程结束，换掉 LocalModelPanel.exe 和 _internal 文件夹，再重新打开面板。
只换这两样：面板可能和 llama-swap 放在同一个文件夹，别的文件（README、LICENSE 等）不碰。
源码运行不自动替换，只打开下载页面。llama-swap 服务是单独的进程，更新面板不影响它。
"""
from collections import deque
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

REPO = "tiger-git2022/LocalModelPanel"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"
TIMEOUT = 30
DIRECT_TIMEOUT = 10
PROXY_MONITOR_READ_TIMEOUT = 8
SLOW_PROXY_WARMUP_SECONDS = 8.0
SLOW_PROXY_WINDOW_SECONDS = 5.0
SLOW_PROXY_MIN_BYTES_PER_SEC = 200 * 1024

FROZEN = getattr(sys, "frozen", False)
EXE = Path(sys.executable).resolve()
APP_DIR = EXE.parent
ONEDIR = FROZEN and (APP_DIR / "_internal").is_dir()   # PyInstaller 文件夹版；单文件版没有 _internal


def mode():
    """'zip'：打包版；None：不能自动替换（源码运行）。"""
    return "zip" if ONEDIR and sys.platform == "win32" else None


def asset_name(version):
    return f"LocalModelPanel-{version}.zip"


def parse(v):
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", (v or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _get(url, headers=None, timeout=TIMEOUT):
    req_headers = {"User-Agent": "LocalModelPanel-updater", "Accept": "application/vnd.github+json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    return urllib.request.urlopen(req, timeout=timeout)


# 发版时附带的 update.json，格式和 GitHub 接口返回的发布信息一样。走的是普通下载地址，
# 不占接口每个 IP 每小时 60 次的额度（同一网络、同一代理出口的设备共用，容易用完，报 403 rate limit exceeded）。
PROXY_ORIGIN = "https://gh.19890704.xyz"
PROXY_GITHUB_PREFIX = f"{PROXY_ORIGIN}/github/"
MANIFEST_URL = f"{RELEASES_URL}/download/update.json"
PROXY_MANIFEST_URL = f"{PROXY_GITHUB_PREFIX}{REPO}/releases/latest/download/update.json"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
PROXY_API_URL = f"{PROXY_ORIGIN}/api/repos/{REPO}/releases/latest"


def _fetch_host(manifest_url, api_url):
    """先读 update.json；读不到（比如旧版本发布时还没有这个文件）再问 GitHub 接口。"""
    try:
        with _get(manifest_url) as r:
            return json.load(r)
    except (OSError, ValueError) as manifest_error:
        try:
            with _get(api_url) as r:
                return json.load(r)
        except (OSError, ValueError) as api_error:
            raise RuntimeError(f"update.json：{manifest_error}；GitHub 接口：{api_error}") from api_error


def _latest_release():
    """优先走自定义反代，失败回退 GitHub 官方。"""
    try:
        return _fetch_host(PROXY_MANIFEST_URL, PROXY_API_URL), True
    except Exception:
        return _fetch_host(MANIFEST_URL, API_URL), False


def check(current):
    """有比 current 新的版本就返回 dict(version, notes, page, url, sha256)，否则返回 None。网络出错时抛异常。"""
    data, used_proxy = _latest_release()
    tag = data.get("tag_name") or ""
    latest, cur = parse(tag), parse(current) or (0, 0, 0)
    if not latest or latest <= cur:
        return None
    version = tag.lstrip("vV")
    info = {"version": version, "notes": data.get("body") or "", "page": data.get("html_url") or RELEASES_URL,
            "url": None, "sha256": None}
    if mode():
        want = asset_name(version)
        for a in data.get("assets") or []:
            if a.get("name") == want:
                digest = a.get("digest") or ""
                raw_url = a.get("browser_download_url")
                if used_proxy and isinstance(raw_url, str) and raw_url.startswith("https://github.com/"):
                    info["url"] = PROXY_GITHUB_PREFIX + raw_url[len("https://github.com/"):]
                else:
                    info["url"] = raw_url
                info["sha256"] = digest[7:].lower() if digest.startswith("sha256:") else None
                break
    return info


def can_install(info):
    return bool(mode() and info.get("url") and info.get("sha256"))


def can_write_app_dir():
    try:
        probe = APP_DIR / f".update-probe-{os.getpid()}"
        probe.write_text("")
        probe.unlink()
        return True
    except OSError:
        return False


class _ProxySlow(Exception):
    pass


class _HashMismatch(RuntimeError):
    pass


class DownloadCancelled(Exception):
    pass


class _SpeedMonitor:
    def __init__(self, warmup=SLOW_PROXY_WARMUP_SECONDS, window=SLOW_PROXY_WINDOW_SECONDS,
                 min_bps=SLOW_PROXY_MIN_BYTES_PER_SEC, clock=time.monotonic):
        self._warmup = warmup
        self._window = window
        self._min_bps = min_bps
        self._clock = clock
        self._started = clock()
        self._samples = deque()
        self._window_bytes = 0

    def _prune(self, now):
        while self._samples and now - self._samples[0][0] > self._window:
            self._window_bytes -= self._samples.popleft()[1]

    def record(self, nbytes, now=None):
        now = self._clock() if now is None else now
        if nbytes > 0:
            self._samples.append((now, nbytes))
            self._window_bytes += nbytes
        self._prune(now)

    def speed(self, now=None):
        now = self._clock() if now is None else now
        self._prune(now)
        return self._window_bytes / self._window

    def is_slow(self, now=None):
        now = self._clock() if now is None else now
        self._prune(now)
        if now - self._started < self._warmup:
            return False
        return (self._window_bytes / self._window) < self._min_bps


def _is_timeout_error(err):
    if isinstance(err, (TimeoutError, socket.timeout)):
        return True
    if isinstance(err, urllib.error.URLError) and isinstance(err.reason, (TimeoutError, socket.timeout)):
        return True
    return False


def _parse_content_range(header):
    if not header:
        return None
    m = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", header.strip(), re.IGNORECASE)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), (None if m.group(3) == "*" else int(m.group(3)))


def _sha256_file(path):
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 16):
            sha.update(chunk)
    return sha.hexdigest()


def _verify_sha256(target, expected):
    if _sha256_file(target) != expected:
        target.unlink(missing_ok=True)
        raise _HashMismatch("SHA-256 校验失败，下载的文件可能不完整")


def _download_once(url, target, progress=None, *, resume=False, monitor_slow=False,
                   timeout=TIMEOUT, cancel_check=None, opener=None, clock=time.monotonic,
                   warmup=SLOW_PROXY_WARMUP_SECONDS, window=SLOW_PROXY_WINDOW_SECONDS,
                   min_bps=SLOW_PROXY_MIN_BYTES_PER_SEC):
    if cancel_check and cancel_check():
        raise DownloadCancelled("下载已取消")
    saved = target.stat().st_size if (resume and target.is_file()) else 0
    headers = {"Range": f"bytes={saved}-"} if saved > 0 else {}
    monitor = _SpeedMonitor(warmup=warmup, window=window, min_bps=min_bps, clock=clock) if monitor_slow else None
    fetch = opener or _get

    try:
        resp = fetch(url, headers=headers, timeout=timeout)
    except Exception as e:
        if cancel_check and cancel_check():
            raise DownloadCancelled("下载已取消") from e
        if monitor_slow and _is_timeout_error(e):
            raise _ProxySlow("反代连接或首字节超时") from e
        raise

    f = None
    try:
        with resp as r:
            status = getattr(r, "status", None)
            if status is None and hasattr(r, "getcode"):
                status = r.getcode()
            content_length_raw = r.headers.get("Content-Length")
            content_length = int(content_length_raw) if content_length_raw and str(content_length_raw).isdigit() else 0

            if saved > 0 and status == 206:
                range_header = r.headers.get("Content-Range")
                parsed = _parse_content_range(range_header)
                if range_header and (not parsed or parsed[0] != saved):
                    raise RuntimeError(f"意外的 Content-Range: {range_header}")
                append = True
                done = saved
                if parsed and parsed[2] is not None:
                    total = parsed[2]
                elif content_length:
                    total = saved + content_length
                else:
                    total = 0
            else:
                append = False
                done = 0
                total = content_length

            while True:
                if cancel_check and cancel_check():
                    raise DownloadCancelled("下载已取消")
                try:
                    chunk = r.read(1 << 16)
                except Exception as e:
                    if cancel_check and cancel_check():
                        raise DownloadCancelled("下载已取消") from e
                    if monitor_slow and _is_timeout_error(e):
                        raise _ProxySlow("反代下载停滞") from e
                    raise
                if not chunk:
                    break
                if f is None:
                    f = open(target, "ab" if append else "wb")
                f.write(chunk)
                done += len(chunk)
                if progress and total:
                    progress(min(100, done * 100 // total))
                if monitor is not None:
                    monitor.record(len(chunk))
                    if monitor.is_slow():
                        f.flush()
                        raise _ProxySlow(f"反代速度过低 ({monitor.speed() / 1024:.0f} KB/s)")

            if f is None and not append:
                open(target, "wb").close()
            if total and done != total:
                raise RuntimeError(f"下载不完整：{done}/{total}")
    finally:
        if f is not None:
            f.close()


def download(info, progress=None, *, cancel_check=None, _opener=None, _clock=time.monotonic,
             _warmup=SLOW_PROXY_WARMUP_SECONDS, _window=SLOW_PROXY_WINDOW_SECONDS,
             _min_bps=SLOW_PROXY_MIN_BYTES_PER_SEC, _direct_timeout=DIRECT_TIMEOUT):
    """下载并校验，返回本地文件路径。progress(百分比) 在下载线程里调用。"""
    url = info["url"]
    direct_prefix = f"https://github.com/{REPO}/releases/download/"
    proxy_prefix = f"{PROXY_GITHUB_PREFIX}{REPO}/releases/download/"
    if not url or not (url.startswith(direct_prefix) or url.startswith(proxy_prefix)):
        raise RuntimeError("下载地址不属于项目仓库")
    if not info.get("sha256"):
        raise RuntimeError("缺少 SHA-256 校验值")
    work = Path(tempfile.gettempdir()) / f"LocalModelPanel-update-{info['version']}"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "update.zip"
    target.unlink(missing_ok=True)

    common = dict(cancel_check=cancel_check, opener=_opener, clock=_clock,
                  warmup=_warmup, window=_window, min_bps=_min_bps)

    if not url.startswith(PROXY_GITHUB_PREFIX):
        try:
            _download_once(url, target, progress, resume=False, monitor_slow=False, timeout=TIMEOUT, **common)
            _verify_sha256(target, info["sha256"])
            return target
        except Exception:
            target.unlink(missing_ok=True)
            raise

    direct_url = "https://github.com/" + url[len(PROXY_GITHUB_PREFIX):]
    try:
        _download_once(url, target, progress, resume=False, monitor_slow=True,
                       timeout=PROXY_MONITOR_READ_TIMEOUT, **common)
        _verify_sha256(target, info["sha256"])
        return target
    except DownloadCancelled:
        target.unlink(missing_ok=True)
        raise
    except _ProxySlow:
        try:
            _download_once(direct_url, target, progress, resume=True, monitor_slow=False,
                           timeout=_direct_timeout, **common)
            _verify_sha256(target, info["sha256"])
            return target
        except DownloadCancelled:
            target.unlink(missing_ok=True)
            raise
        except Exception as direct_err:
            if isinstance(direct_err, urllib.error.HTTPError) and direct_err.code == 416:
                target.unlink(missing_ok=True)
            try:
                _download_once(url, target, progress, resume=True, monitor_slow=False, timeout=TIMEOUT, **common)
                _verify_sha256(target, info["sha256"])
                return target
            except urllib.error.HTTPError as resume_err:
                if resume_err.code == 416:
                    target.unlink(missing_ok=True)
                    try:
                        _download_once(url, target, progress, resume=False, monitor_slow=False, timeout=TIMEOUT, **common)
                        _verify_sha256(target, info["sha256"])
                        return target
                    except Exception:
                        target.unlink(missing_ok=True)
                        raise
                target.unlink(missing_ok=True)
                raise
            except Exception:
                target.unlink(missing_ok=True)
                raise
    except Exception:
        target.unlink(missing_ok=True)
        try:
            _download_once(direct_url, target, progress, resume=False, monitor_slow=False, timeout=TIMEOUT, **common)
            _verify_sha256(target, info["sha256"])
            return target
        except Exception:
            target.unlink(missing_ok=True)
            raise


def start_install(path):
    """准备好新文件并启动更新脚本。调用后程序要马上退出。"""
    path = Path(path)
    work = path.parent
    files = work / "files"
    if files.exists():
        shutil.rmtree(files)
    files.mkdir()
    with zipfile.ZipFile(path) as z:
        z.extractall(files)
    source = files
    entries = list(files.iterdir())
    if len(entries) == 1 and entries[0].is_dir():   # zip 里只有一个顶层文件夹（LocalModelPanel\...）
        source = entries[0]
    if not (source / EXE.name).is_file() or not (source / "_internal").is_dir():
        raise RuntimeError(f"安装包里没有 {EXE.name} 和 _internal")
    for item in source.iterdir():   # 只换程序本身
        if item.name not in (EXE.name, "_internal"):
            shutil.rmtree(item) if item.is_dir() else item.unlink()
    script = work / "update.ps1"
    script.write_text(SCRIPT, encoding="utf-8-sig")
    args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script),
            "-ProcId", str(os.getpid()), "-Source", str(source), "-Target", str(APP_DIR), "-Exe", str(EXE),
            "-Log", str(work / "update.log")]
    # 重新打开的新程序要当成全新启动，不能沿用旧进程的 PyInstaller 环境（单文件版会去找已删除的解压目录）
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    subprocess.Popen(args, cwd=str(work), env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# 等旧进程退出 → 文件夹整个替换、文件逐个覆盖（被占用时重试）→ 重新打开程序。出错写进 update.log，仍然尝试打开程序。
SCRIPT = r"""param([int]$ProcId, [string]$Source, [string]$Target, [string]$Exe, [string]$Log)
$ErrorActionPreference = 'Stop'
function Retry([scriptblock]$Action) {
  for ($i = 0; ; $i++) {
    try { & $Action; return } catch { if ($i -ge 40) { throw }; Start-Sleep -Milliseconds 500 }
  }
}
try {
  try { Wait-Process -Id $ProcId -Timeout 120 } catch { }
  Start-Sleep -Milliseconds 500
  foreach ($item in Get-ChildItem -LiteralPath $Source -Force) {
    $dest = Join-Path $Target $item.Name
    if ($item.PSIsContainer) {
      if (Test-Path -LiteralPath $dest) { Retry { Remove-Item -LiteralPath $dest -Recurse -Force } }
      Retry { Copy-Item -LiteralPath $item.FullName -Destination $dest -Recurse -Force }
    } else {
      Retry { Copy-Item -LiteralPath $item.FullName -Destination $dest -Force }
    }
  }
  'ok ' + (Get-Date) | Out-File -LiteralPath $Log -Encoding utf8
} catch {
  ('failed ' + (Get-Date) + ': ' + $_) | Out-File -LiteralPath $Log -Encoding utf8
}
Start-Process -FilePath $Exe -WorkingDirectory $Target
"""

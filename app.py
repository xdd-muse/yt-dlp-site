#!/usr/bin/env python3
"""Private yt-dlp download site. Stdlib only; shells out to yt-dlp + ffmpeg.

Security defaults:
- Binds to 127.0.0.1 unless HOST is set (put Caddy/Nginx + HTTPS in front).
- Requires ACCESS_TOKEN (header X-Access-Token or ?token= for file download).
- Rejects non-http(s) URLs and URLs resolving to private/loopback addresses.
- One download at a time, size/duration caps, files auto-deleted after TTL.
"""
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
TOKEN = os.environ.get("ACCESS_TOKEN", "")
YTDLP = os.environ.get("YTDLP_BIN", "yt-dlp")
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "./downloads")).resolve()
MAX_MB = int(os.environ.get("MAX_MB", "500"))
MAX_MINUTES = int(os.environ.get("MAX_MINUTES", "120"))
TTL_SECONDS = int(os.environ.get("TTL_SECONDS", "3600"))
# Server-side default proxy for yt-dlp, e.g. socks5h://user:pass@host:1080
# or http://127.0.0.1:7890 (local Clash etc.). May contain credentials:
# it is never sent to the browser, only "a default proxy is set" is shown.
DEFAULT_PROXY = os.environ.get("PROXY_URL", "")
# VPNGate pool state published by vpngate-pool service; used as fallback
# attempts after the default proxy, or directly in "pool" mode.
POOL_STATE = os.environ.get("POOL_STATE", "/opt/vpngate-pool/state.json")
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


def pool_proxies():
    try:
        state = json.loads(Path(POOL_STATE).read_text())
        alive = [s["proxy"] for s in state.get("slots", [])
                 if s.get("status") == "alive" and s.get("proxy")]
    except Exception:
        return []
    if alive:  # rotate start point so load spreads across the pool
        off = int(time.time()) % len(alive)
        alive = alive[off:] + alive[:off]
    return alive

jobs = {}
lock = threading.Lock()
sem = threading.Semaphore(1)  # one download at a time

FORMATS = {
    "mp4_720": ["-f", "bv*[height<=?720][ext=mp4]+ba[ext=m4a]/b[height<=?720][ext=mp4]/b[height<=?720]",
                "--merge-output-format", "mp4"],
    "mp4_best": ["-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b", "--merge-output-format", "mp4"],
    "mp3": ["-x", "--audio-format", "mp3", "--audio-quality", "0"],
}

# Page lives in page.html next to this file (edit it freely; restart to apply).
PAGE = (Path(__file__).resolve().parent / "page.html").read_text(encoding="utf-8")


def url_is_public(url: str) -> bool:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # Some proxy setups (Clash fake-ip etc.) resolve public names into
        # 198.18.0.0/15. Only allow that range when explicitly enabled.
        if os.environ.get("ALLOW_FAKE_IP") == "1" and ip in ipaddress.ip_network("198.18.0.0/15"):
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


PROXY_SCHEMES = ("http", "https", "socks4", "socks5", "socks5h")


def proxy_is_valid(proxy: str) -> bool:
    """User-supplied proxies must be public; a private/local proxy (e.g.
    Clash on 127.0.0.1:7890) is only allowed via the server-side
    PROXY_URL env var, so the page can't be used to reach the LAN."""
    p = urlparse(proxy)
    if p.scheme not in PROXY_SCHEMES or not p.hostname or not p.port:
        return False
    return url_is_public(f"http://{p.hostname}")


def resolve_attempts(mode: str, custom: str):
    """Return (attempts, error). attempts is a list of (label, proxy)
    tried in order until one succeeds. proxy is a URL, "" for forced
    direct (yt-dlp --proxy "" ignores proxy env vars), or None to
    inherit the server environment as-is."""
    if mode == "direct":
        return [("直连", "")], None
    if mode == "custom":
        if not proxy_is_valid(custom):
            return None, "代理格式不对，或指向内网地址（本机代理请配在服务器 PROXY_URL 里）"
        return [("临时代理", custom)], None
    if mode == "pool":
        pool = pool_proxies()
        if not pool:
            return None, "代理池暂时没有可用节点，稍后再试或换服务器默认"
        return [("VPNGate代理池", p) for p in pool], None
    if mode == "default":
        attempts = []
        if DEFAULT_PROXY:
            attempts.append(("住宅代理", DEFAULT_PROXY))
        attempts += [("VPNGate代理池", p) for p in pool_proxies()[:3]]
        return attempts or [("直连", None)], None
    return None, "代理模式不对"


def test_proxy(proxy):
    """Check exit IP through the proxy (or direct) with curl."""
    cmd = ["curl", "-s", "-m", "15", "--noproxy", ""]
    if proxy:
        cmd += ["--proxy", proxy]
    else:
        cmd += ["--noproxy", "*"]
    cmd.append("https://api.ipify.org?format=json")
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env)
        ip = json.loads(out.stdout)["ip"]
        return ip, None
    except Exception:
        return None, "连不上（代理地址/账号/端口不对，或代理没开）"


def cleanup():
    while True:
        now = time.time()
        for job_id, job in list(jobs.items()):
            if now - job["created"] > TTL_SECONDS:
                if job.get("path"):
                    Path(job["path"]).unlink(missing_ok=True)
                jobs.pop(job_id, None)
        time.sleep(300)


NON_RETRYABLE = ("Unsupported URL", "Video unavailable", "Private video",
                 "Sign in to confirm your age", "not available in your country",
                 "does not pass filter")


def run_job(job_id: str, url: str, fmt: str, attempts):
    job = jobs[job_id]
    with sem:
        job["status"] = "running"
        out = DOWNLOAD_DIR / f"{job_id}.%(ext)s"
        last_error = ""
        for label, proxy in attempts:
            for partial in DOWNLOAD_DIR.glob(f"{job_id}.*"):
                partial.unlink(missing_ok=True)
            job.update(progress="", via=label, phase="解析链接中", pct=None,
                       speed_bps=None, eta_s=None, downloaded=None,
                       total=None, updated=time.time())
            cmd = [YTDLP, "--no-playlist", "--no-warnings", "--newline",
                   "--progress-template",
                   "download:DLPROG %(progress.downloaded_bytes)s "
                   "%(progress.total_bytes)s "
                   "%(progress.total_bytes_estimate)s "
                   "%(progress.speed)s %(progress.eta)s",
                   *(["--proxy", proxy] if proxy is not None else []),
                   "--max-filesize", f"{MAX_MB}M",
                   "--match-filter", f"duration <=? {MAX_MINUTES * 60}",
                   "--restrict-filenames", "-o", str(out),
                   "--print", "after_move:%(filepath)s",
                   *FORMATS[fmt], "--", url]
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                    env={**os.environ, "PYTHONUNBUFFERED": "1"})
                filepath = None
                tail = []
                for line in iter(proc.stdout.readline, ""):
                    line = line.strip()
                    tail.append(line)
                    if line.startswith("DLPROG "):
                        parts = line.split()[1:]
                        nums = []
                        for p in parts:
                            try:
                                nums.append(float(p))
                            except ValueError:
                                nums.append(None)
                        while len(nums) < 5:
                            nums.append(None)
                        downloaded, total, total_est, speed, eta = nums[:5]
                        total = total or total_est
                        job.update(phase="下载中", downloaded=downloaded,
                                   total=total, speed_bps=speed, eta_s=eta,
                                   updated=time.time())
                        if downloaded and total:
                            job["pct"] = round(downloaded / total * 100, 1)
                            job["progress"] = f"{job['pct']}%"
                    elif "[Merger]" in line:
                        job.update(phase="合并音视频中", updated=time.time())
                    elif "[ExtractAudio]" in line:
                        job.update(phase="转音频中", updated=time.time())
                    elif "[download] Destination" in line:
                        job.update(phase="下载中", updated=time.time())
                    if line.startswith(str(DOWNLOAD_DIR)):
                        filepath = line
                proc.wait(timeout=1800)
                if proc.returncode == 0 and filepath and Path(filepath).exists():
                    job.update(status="done", path=filepath,
                               filename=Path(filepath).name,
                               size=Path(filepath).stat().st_size)
                    return
                last_error = "\n".join(tail[-5:])
                if any(p in last_error for p in NON_RETRYABLE):
                    break
            except Exception as e:  # noqa: BLE001
                last_error = str(e)[:200]
        job.update(status="error",
                   error="下载失败：链接不支持、视频过大/过长、代理不通，或站点要求登录验证。可先点「测试代理出口 IP」排查。")





class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authed(self, query=None):
        if not TOKEN:
            return False
        given = self.headers.get("X-Access-Token", "")
        if not given and query:
            given = (query.get("token") or [""])[0]
        return secrets.compare_digest(given, TOKEN)

    def do_GET(self):
        p = urlparse(self.path)
        query = parse_qs(p.query)
        if p.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if p.path == "/healthz":
            return self.send_json(200, {"ok": True})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{32})(/file)?", p.path)
        if m:
            if not self.authed(query):
                return self.send_json(401, {"error": "口令不对"})
            job = jobs.get(m.group(1))
            if not job:
                return self.send_json(404, {"error": "任务不存在或已过期"})
            if m.group(2):
                if job["status"] != "done":
                    return self.send_json(409, {"error": "还没下载完"})
                data = Path(job["path"])
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{job["filename"]}"')
                self.send_header("Content-Length", str(data.stat().st_size))
                self.end_headers()
                with data.open("rb") as f:
                    while chunk := f.read(1 << 20):
                        self.wfile.write(chunk)
                return
            return self.send_json(200, {**{k: job.get(k) for k in
                                        ("status", "progress", "filename",
                                         "size", "error", "via", "phase",
                                         "pct", "speed_bps", "eta_s",
                                         "downloaded", "total", "updated")},
                                        "now": time.time()})
        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/jobs", "/api/proxy-test"):
            return self.send_json(404, {"error": "not found"})
        if not self.authed():
            return self.send_json(401, {"error": "口令不对"})
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 8192)
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self.send_json(400, {"error": "请求格式不对"})
        attempts, err = resolve_attempts(str(data.get("proxy_mode", "default")),
                                         str(data.get("proxy", "")).strip())
        if err:
            return self.send_json(400, {"error": err})
        if path == "/api/proxy-test":
            label, proxy = attempts[0]
            ip, err = test_proxy(proxy)
            if err:
                return self.send_json(502, {"error": err})
            return self.send_json(200, {"ip": ip, "mode": label,
                                        "pool_alive": len(pool_proxies())})
        url, fmt = str(data.get("url", "")), str(data.get("format", "mp4_720"))
        if fmt not in FORMATS:
            return self.send_json(400, {"error": "格式不支持"})
        if not url_is_public(url):
            return self.send_json(400, {"error": "链接不对，或指向内网地址"})
        job_id = uuid.uuid4().hex
        with lock:
            jobs[job_id] = {"status": "queued", "created": time.time(),
                            "progress": "", "via": ""}
        threading.Thread(target=run_job, args=(job_id, url, fmt, attempts),
                         daemon=True).start()
        return self.send_json(202, {"id": job_id})


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("必须设置 ACCESS_TOKEN 环境变量（访问口令），不要裸奔上线。")
    threading.Thread(target=cleanup, daemon=True).start()
    print(f"listening on http://{HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

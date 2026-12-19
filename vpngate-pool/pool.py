#!/usr/bin/env python3
"""VPNGate proxy pool manager.

Maintains N working VPNGate OpenVPN connections, each in its own network
namespace with a SOCKS5 proxy (microsocks) reachable from the host at
socks5h://10.98.<slot>.2:1080. A slot only counts as alive after its
egress IP is verified and a YouTube extraction through it succeeds.
Dead slots are torn down and refilled from the VPNGate public list.
State is published to state.json for the download site to consume.
"""
import base64
import csv
import io
import json
import os
import random
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path("/opt/vpngate-pool")
SLOTS = int(os.environ.get("POOL_SLOTS", "5"))
CHECK_INTERVAL = int(os.environ.get("POOL_CHECK_INTERVAL", "300"))
YTDLP = os.environ.get("YTDLP_BIN", "/opt/yt-dlp-site/yt-dlp-wrap.sh")
TEST_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
LIST_URL = "https://www.vpngate.net/api/iphone/"
COOLDOWN_SECONDS = 2 * 3600
MAX_TRIALS_PER_ROUND = 14
# Country preference for YouTube availability; lower is better.
COUNTRY_RANK = {"US": 0, "JP": 1, "KR": 1, "TW": 2, "TH": 3, "VN": 3,
                "RO": 4, "RU": 5}
# Server's own public IP; a slot only counts if its egress differs from
# this (i.e. traffic really left via the VPN). Set via environment so no
# real server address is committed. Empty = skip this check.
HOST_EGRESS = os.environ.get("HOST_EGRESS", "")

BASE.mkdir(parents=True, exist_ok=True)
(BASE / "slots").mkdir(exist_ok=True)
AUTH_FILE = BASE / "auth.txt"
if not AUTH_FILE.exists():
    AUTH_FILE.write_text("vpn\nvpn\n")
    AUTH_FILE.chmod(0o600)


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout)
    except Exception:
        return None


class Slot:
    def __init__(self, idx):
        self.idx = idx
        self.ns = f"vg{idx}"
        self.host_ip = f"10.98.{idx}.1"
        self.ns_ip = f"10.98.{idx}.2"
        self.proxy = f"socks5h://{self.ns_ip}:1080"
        self.ovpn_pid = None
        self.socks_proc = None
        self.server_ip = None
        self.country = None
        self.egress = None
        self.since = None
        self.alive = False

    def setup_netns(self):
        run(["ip", "netns", "add", self.ns])
        run(["ip", "link", "add", f"veth-{self.ns}", "type", "veth",
             "peer", "name", f"veth-{self.ns}0"])
        run(["ip", "link", "set", f"veth-{self.ns}0", "netns", self.ns])
        run(["ip", "addr", "add", f"{self.host_ip}/30", "dev",
             f"veth-{self.ns}"])
        run(["ip", "link", "set", f"veth-{self.ns}", "up"])
        run(["ip", "netns", "exec", self.ns, "ip", "addr", "add",
             f"{self.ns_ip}/30", "dev", f"veth-{self.ns}0"])
        run(["ip", "netns", "exec", self.ns, "ip", "link", "set",
             f"veth-{self.ns}0", "up"])
        run(["ip", "netns", "exec", self.ns, "ip", "link", "set", "lo", "up"])
        run(["ip", "netns", "exec", self.ns, "ip", "route", "add",
             "default", "via", self.host_ip])
        resolv = Path(f"/etc/netns/{self.ns}")
        resolv.mkdir(parents=True, exist_ok=True)
        (resolv / "resolv.conf").write_text("nameserver 8.8.8.8\n")

    def teardown_conn(self):
        if self.socks_proc:
            self.socks_proc.terminate()
            try:
                self.socks_proc.wait(timeout=5)
            except Exception:
                self.socks_proc.kill()
            self.socks_proc = None
        if self.ovpn_pid:
            run(["kill", str(self.ovpn_pid)])
            self.ovpn_pid = None
        self.alive = False
        self.egress = None
        self.server_ip = None
        self.country = None
        self.since = None

    def tun_up(self):
        r = run(["ip", "netns", "exec", self.ns, "ip", "link", "show",
                 "tun0"], timeout=10)
        return bool(r and r.returncode == 0)

    def egress_ip(self):
        r = run(["curl", "-s", "-m", "20", "--noproxy", "",
                 "--proxy", self.proxy, "https://api.ipify.org"],
                timeout=30)
        if r and r.returncode == 0:
            ip = r.stdout.strip()
            if ip and ip != HOST_EGRESS and all(
                    p.isdigit() for p in ip.split(".")):
                return ip
        return None

    def youtube_ok(self):
        r = run([YTDLP, "--proxy", self.proxy, "--no-playlist",
                 "--simulate", "--no-warnings", "-f",
                 "bv*[height<=?720][ext=mp4]+ba[ext=m4a]",
                 "--print", "%(title)s", "--", TEST_URL], timeout=60)
        return bool(r and r.returncode == 0 and r.stdout.strip())

    def try_connect(self, cand):
        cfg_path = BASE / "slots" / f"slot{self.idx}.ovpn"
        log_path = BASE / "slots" / f"slot{self.idx}.log"
        pid_path = BASE / "slots" / f"slot{self.idx}.pid"
        cfg = cand["config"]
        cfg = "\n".join(l for l in cfg.splitlines()
                        if not l.strip().startswith("auth-user-pass"))
        cfg += ("\nauth-nocache\nconnect-timeout 20\nconnect-retry 1 5\n"
                "connect-retry-max 2\nverb 3\nmute-replay-warnings\n")
        cfg_path.write_text(cfg)
        cfg_path.chmod(0o600)
        r = run(["ip", "netns", "exec", self.ns, "openvpn",
                 "--config", str(cfg_path), "--auth-user-pass",
                 str(AUTH_FILE), "--daemon", "--log", str(log_path),
                 "--writepid", str(pid_path)], timeout=20)
        if not r or r.returncode != 0:
            return False
        try:
            self.ovpn_pid = int(pid_path.read_text().strip())
        except Exception:
            return False
        deadline = time.time() + 35
        while time.time() < deadline:
            if self.tun_up():
                break
            try:
                if "AUTH_FAILED" in log_path.read_text(errors="ignore"):
                    return False
            except Exception:
                pass
            if run(["kill", "-0", str(self.ovpn_pid)],
                   timeout=5).returncode != 0:
                return False
            time.sleep(2)
        else:
            return False
        self.socks_proc = subprocess.Popen(
            ["ip", "netns", "exec", self.ns, "microsocks",
             "-i", self.ns_ip, "-p", "1080"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        egress = self.egress_ip()
        if not egress:
            return False
        if not self.youtube_ok():
            return False
        self.server_ip = cand["ip"]
        self.country = cand["country"]
        self.egress = egress
        self.since = time.time()
        self.alive = True
        return True

    def healthy(self):
        if not self.alive or not self.tun_up():
            return False
        if not self.egress_ip():
            return False
        if self.youtube_ok():
            return True
        time.sleep(20)
        return self.youtube_ok()


def load_cooldown():
    try:
        return json.loads((BASE / "cooldown.json").read_text())
    except Exception:
        return {}


def save_cooldown(cd):
    (BASE / "cooldown.json").write_text(json.dumps(cd))


def fetch_candidates(exclude_ips):
    try:
        req = urllib.request.Request(LIST_URL,
                                     headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=30).read().decode(
            "utf-8", "ignore")
    except Exception as e:
        log("fetch list failed:", e)
        return []
    lines = [l for l in data.splitlines() if not l.startswith("*")]
    rows = list(csv.DictReader(io.StringIO("\n".join(lines))))
    cd = load_cooldown()
    now = time.time()
    cands = []
    for r in rows:
        ip = r.get("IP", "")
        cc = r.get("CountryShort", "")
        if not ip or ip in exclude_ips:
            continue
        if now - cd.get(ip, 0) < COOLDOWN_SECONDS:
            continue
        if cc not in COUNTRY_RANK:
            continue
        try:
            speed = int(r["Speed"]) / 1e6
            sessions = int(r["NumVpnSessions"])
            config = base64.b64decode(
                r["OpenVPN_ConfigData_Base64"]).decode("utf-8", "ignore")
        except Exception:
            continue
        if "remote " not in config:
            continue
        score = speed / (1 + sessions / 50) * random.uniform(0.6, 1.4)
        cands.append({"ip": ip, "country": cc, "speed": speed,
                      "sessions": sessions, "config": config,
                      "score": score})
    cands.sort(key=lambda c: (COUNTRY_RANK[c["country"]], -c["score"]))
    return cands


def write_state(slots):
    state = {"updated": time.time(), "slots": [
        {"slot": s.idx, "proxy": s.proxy, "country": s.country,
         "egress": s.egress, "server": s.server_ip, "since": s.since,
         "status": "alive" if s.alive else "down"}
        for s in slots]}
    tmp = BASE / "state.json.tmp"
    tmp.write_text(json.dumps(state))
    tmp.replace(BASE / "state.json")


def fill_slot(slot, slots):
    exclude = {s.server_ip for s in slots if s.server_ip}
    cands = fetch_candidates(exclude)
    cd = load_cooldown()
    for cand in cands[:MAX_TRIALS_PER_ROUND]:
        log(f"slot{slot.idx} try {cand['country']} {cand['ip']} "
            f"({cand['speed']:.0f}Mbps claimed, {cand['sessions']} sessions)")
        if slot.try_connect(cand):
            log(f"slot{slot.idx} ALIVE {slot.country} egress "
                f"{slot.egress} via {slot.server_ip}")
            write_state(slots)
            return True
        log(f"slot{slot.idx} failed {cand['ip']}, cooldown")
        cd[cand["ip"]] = time.time()
        save_cooldown(cd)
        slot.teardown_conn()
        time.sleep(2)
    log(f"slot{slot.idx} no candidate worked this round")
    return False


def main():
    run(["sysctl", "-qw", "net.ipv4.ip_forward=1"])
    chk = run(["iptables", "-t", "nat", "-C", "POSTROUTING", "-s",
               "10.98.0.0/16", "-j", "MASQUERADE"])
    if not chk or chk.returncode != 0:
        run(["iptables", "-t", "nat", "-A", "POSTROUTING", "-s",
             "10.98.0.0/16", "-j", "MASQUERADE"])
    slots = [Slot(i) for i in range(SLOTS)]
    for s in slots:
        s.setup_netns()

    def shutdown(signum, frame):
        log("shutting down")
        for s in slots:
            s.teardown_conn()
        write_state(slots)
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    write_state(slots)
    while True:
        for s in slots:
            if not s.alive:
                fill_slot(s, slots)
        write_state(slots)
        alive = sum(1 for s in slots if s.alive)
        log(f"pool status: {alive}/{SLOTS} alive")
        if alive < SLOTS:
            time.sleep(60)
            continue
        time.sleep(CHECK_INTERVAL)
        for s in slots:
            if s.alive and not s.healthy():
                log(f"slot{s.idx} ({s.country} {s.server_ip}) died, "
                    "refilling")
                cd = load_cooldown()
                if s.server_ip:
                    cd[s.server_ip] = time.time()
                    save_cooldown(cd)
                s.teardown_conn()
                write_state(slots)


if __name__ == "__main__":
    main()

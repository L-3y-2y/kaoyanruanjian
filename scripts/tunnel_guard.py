"""Security guard for temporary public tunneling (Cloudflare quick tunnel).

Two modes, both READ-ONLY — they never change data or config:

  python scripts/tunnel_guard.py pre    # run BEFORE starting the tunnel
  python scripts/tunnel_guard.py post   # run AFTER stopping the tunnel

The checks are active attack simulations against the local backend: they try to
impersonate a local admin with a forged Host / forwarded header, and try a
cross-site POST. All must be refused. If any check fails, `pre` exits non-zero
so the .bat won't open a tunnel.
"""

import json
import re
import subprocess
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"


def request(path, method="GET", headers=None, body=None, timeout=6):
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # connection refused, timeout, ...
        return 0, str(exc)


def process_running(image):
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}"],
            capture_output=True, timeout=10,
        ).stdout.decode("utf-8", "replace").lower()
        return image.lower() in out
    except Exception:
        return False


def tunnel_running():
    """Any live tunnel process is stale/unsafe depending on the mode."""
    return process_running("cloudflared.exe") or process_running("cpolar.exe")


def firewall_local_only():
    """8000 inbound must be restricted to LocalSubnet (never 0.0.0.0/any)."""
    try:
        out = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule",
             "name=kaoyan-vocab-8000"],
            capture_output=True, timeout=15,
        ).stdout.decode("utf-8", "replace")
    except Exception:
        return None, "netsh unavailable"
    if "localsubnet" in out.lower():
        return True, "LocalSubnet only"
    if "任何" in out and "local" not in out.lower():
        return False, "inbound rule allows ANY remote IP"
    return None, "rule missing or unreadable"


def firewall_enabled():
    """Windows Firewall must be ON for domain / private / public profiles."""
    try:
        out = subprocess.run(
            ["netsh", "advfirewall", "show", "allprofiles", "state"],
            capture_output=True, timeout=15,
        ).stdout.decode("utf-8", "replace")
    except Exception:
        return None, "netsh unavailable"
    low = out.lower()
    on = low.count("启用") + low.count("\ton") + low.count(" on")
    off = low.count("关闭") + low.count(" off")
    if off:
        return False, "a firewall profile is OFF"
    if on >= 3:
        return True, "domain/private/public all ON"
    return None, "could not read profile states"


def db_port_not_exposed():
    """MySQL 3306 must not have an enabled inbound ALLOW rule.

    A matching *Block* rule is the desired hardening, not a failure. Querying
    only enabled inbound Allow rules also avoids mistaking a Block rule's name
    or description for an exposure.
    """
    try:
        out = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule",
             "name=all", "dir=in", "verbose"],
            capture_output=True, timeout=15,
        ).stdout.decode("utf-8", "replace")
    except Exception:
        return None, "netsh unavailable"
    # netsh's verbose output is sectioned by rule name. Ignore disabled rules
    # and Block rules: a 3306 Block rule is the desired hardening.
    sections = re.split(r"(?m)(?=^(?:规则名称|Rule Name):)", out)
    for section in sections:
        if not re.search(r"\b3306\b", section):
            continue
        if re.search(r"(?m)^(?:已启用|Enabled):\s*(?:否|No)\b", section):
            continue
        if re.search(r"(?m)^(?:操作|Action):\s*(?:阻止|Block)\b", section):
            continue
        return False, "an enabled inbound rule may allow TCP 3306 — review it"
    return True, "no inbound Allow rule for TCP 3306"


CHECKS = []


def record(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def run_checks(mode):
    CHECKS.clear()
    print(f"\n=== Security checks ({mode}) ===\n")

    # 1. backend must be alive
    code, _ = request("/api/health")
    record("backend healthy", code == 200, f"HTTP {code}")

    # 2. forged public Host must NOT unlock local identity
    code, body = request("/api/me", headers={"Host": "trial.example.com"})
    record("forged Host refused (no local identity)", code == 401, f"HTTP {code} {body[:40]}")

    # 3. forwarded header must NOT unlock local identity
    code, body = request("/api/me", headers={"X-Forwarded-For": "8.8.8.8"})
    record("forwarded header refused", code == 401, f"HTTP {code} {body[:40]}")

    # 4. admin endpoint must refuse a forged public Host
    code, _ = request("/api/admin/stats", headers={"Host": "trial.example.com"})
    record("admin endpoint locked", code in (401, 403), f"HTTP {code}")

    # 5. cross-site POST must be blocked by OriginGuard
    code, body = request(
        "/api/word/known", method="POST",
        headers={"Host": "trial.example.com", "Origin": "https://evil.com"},
        body={},
    )
    record("cross-site POST blocked", code == 403, f"HTTP {code} {body[:30]}")

    # 6. same-origin POST with public Host reaches auth layer (not a 403 bug)
    code, _ = request(
        "/api/word/known", method="POST",
        headers={"Host": "trial.example.com", "Origin": "https://trial.example.com"},
        body={},
    )
    record("same-origin POST not wrongly blocked", code in (401, 422), f"HTTP {code}")

    # 7. firewall inbound restricted to local subnet
    ok, detail = firewall_local_only()
    record("8000 inbound = LocalSubnet", ok is True, detail or "")

    # 8. Windows Firewall itself must be on for every profile
    ok, detail = firewall_enabled()
    record("Windows Firewall ON (all profiles)", ok is True, detail or "")

    # 9. database port must not be reachable from the network
    ok, detail = db_port_not_exposed()
    record("MySQL 3306 not exposed", ok is True, detail or "")

    # 10. tunnel process state depends on mode
    running = tunnel_running()
    if mode == "pre":
        record("no stale tunnel before start", not running,
               "none" if not running else "cloudflared/cpolar already running")
    else:
        record("tunnel closed", not running,
               "none" if not running else "STILL RUNNING")

    failed = [n for n, ok, _ in CHECKS if not ok]
    print(f"\n=== {len(CHECKS) - len(failed)}/{len(CHECKS)} passed "
          f"{'— SAFE' if not failed else '— UNSAFE: ' + ', '.join(failed)} ===\n")
    return not failed


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "pre"
    if mode not in ("pre", "post"):
        print("usage: tunnel_guard.py pre|post")
        sys.exit(2)
    sys.exit(0 if run_checks(mode) else 1)

#!/usr/bin/env python3
"""
agent.py - LAN bridge between the Cloudflare Worker and the LG TVs.

Runs on any always-on machine on the TV's network (this PC now, a Raspberry Pi, etc.).
It registers the TVs with the Worker, polls for queued on/off commands, runs them via
Wake-on-LAN / webOS SSAP (reusing lgtv_local.py), and reports power state back.

This is the piece that makes "Hey Google, turn off the TV" work: Google -> Worker (queues
the command) -> this agent (polls, executes on the LAN) -> TV.

Config: reverse/agent_config.json (git-ignored), e.g.
  { "worker": "https://lg-tv-power.<you>.workers.dev", "agent_token": "<AGENT_TOKEN secret>" }
Devices come from reverse/lgtv_device.json (run `lgtv_local.py scan` first; names/ids set there).

Usage:
  python agent.py            # run forever (poll loop)
  python agent.py --once     # one poll+report cycle (for testing/cron)
"""
import argparse, json, os, sys, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lgtv_local as tv   # reuse discovery + WoL + SSAP

CONFIG = os.path.join(HERE, "agent_config.json")
# Frugal pacing for Cloudflare's free tier (100k requests/day, 100k KV reads/day,
# only 1,000 KV WRITES/day). Polling at 4s = ~21,600 requests+reads/day. Writes happen
# only when a TV's on/off state actually changes, so idle costs zero writes.
POLL_SECONDS = 4.0
STATUS_EVERY = 60.0       # local (free) port re-check cadence; pushed only if changed


def cfg():
    if not os.path.exists(CONFIG):
        sys.exit(f"missing {CONFIG} — create it: "
                 '{"worker":"https://...workers.dev","agent_token":"..."}')
    return json.load(open(CONFIG))


def _req(c, path, body=None):
    url = c["worker"].rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET",
                               headers={"authorization": f"Bearer {c['agent_token']}",
                                        "content-type": "application/json",
                                        # Cloudflare blocks the default Python-urllib UA (err 1010)
                                        "user-agent": "Mozilla/5.0 (lg-tv-agent)"})
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode()[:200]}
    except Exception as e:
        return -1, {"error": f"{type(e).__name__}: {e}"}


def devices():
    devs = tv._load_devices() or []
    # Worker needs id+name (+room); keep ip/mac local-only is fine but harmless to omit.
    return [{"id": d.get("id") or f"tv-{d['ip'].split('.')[-1]}",
             "name": d.get("name") or d["ip"], "room": d.get("room")} for d in devs]


def _dev_by_id(did):
    for d in (tv._load_devices() or []):
        if (d.get("id") or f"tv-{d['ip'].split('.')[-1]}") == did:
            return d
    return None


def read_state(d):
    """Return {'on':bool,'online':bool}. online is ALWAYS True (the agent bridges the
    TV and can always Wake-on-LAN, so Google must keep it 'available' or it refuses the
    turn-ON). For on/off we use whether the webOS SSAP port is open: a fully powered-off
    TV closes 3001/3000, an on TV keeps it open. This is robust and contention-free —
    unlike a getPowerState handshake, which collides with concurrent control commands."""
    ip = d["ip"]
    on = tv._port_open(ip, 3001) or tv._port_open(ip, 3000)
    return {"on": bool(on), "online": True}


_last_states = {}   # id -> {"on":..,"online":..} last pushed to the Worker


def register_devices(c):
    """Tell the Worker our device list. Done ONCE at startup (one KV write)."""
    _req(c, "/agent/report", {"devices": devices()})


def report_changed_states(c, force=False):
    """Read each TV's state locally (cheap port check, no cloud) and push to the Worker
    ONLY the ones that changed. Idle => no request, no KV write — this is what keeps us
    inside Cloudflare's free-tier daily quotas (KV writes are capped at 1,000/day)."""
    changed = {}
    for d in (tv._load_devices() or []):
        did = d.get("id") or f"tv-{d['ip'].split('.')[-1]}"
        st = read_state(d)
        if force or _last_states.get(did) != st:
            changed[did] = st
            _last_states[did] = st
    if changed:
        _req(c, "/agent/report", {"states": changed})
    return bool(changed)


def run_command(cmd):
    d = _dev_by_id(cmd["id"])
    if not d:
        print(f"  ! unknown device {cmd['id']}"); return
    if cmd["on"]:
        tv.power_on(d)
    else:
        tv.power_off(d)


def cycle(c):
    """One poll: fetch queued commands (1 KV read) and run them."""
    code, data = _req(c, "/agent/poll")
    if code != 200:
        print(f"poll failed [{code}]: {data}"); time.sleep(5); return False
    cmds = data.get("commands", [])
    for cmd in cmds:
        print(f"-> command: {cmd['id']} {'ON' if cmd['on'] else 'OFF'}")
        try:
            run_command(cmd)
        except Exception as e:
            print(f"  ! {type(e).__name__}: {e}")
    if cmds:
        time.sleep(2)          # let the TV settle before reading state back
    return bool(cmds)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    c = cfg()
    print(f"agent -> {c['worker']}  ({len(devices())} TVs: " +
          ", ".join(d["name"] for d in devices()) + ")  poll={POLL_SECONDS}s")
    register_devices(c)                 # one-time device registration
    report_changed_states(c, force=True)  # one initial state push
    if a.once:
        cycle(c); report_changed_states(c); return
    last_status = 0.0
    while True:
        changed = cycle(c)
        now = time.time()
        # Re-check TV state every STATUS_EVERY (local, cheap); push only on change.
        if changed or now - last_status >= STATUS_EVERY:
            report_changed_states(c)
            last_status = now
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()

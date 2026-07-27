#!/usr/bin/env python3
"""
lgtv_cloud.py - CONTROL an LG webOS TV via the LG TV-IoT cloud (api.lgtviot.com).

Reverse-engineered from com.lgeha.nuts (see reverse/FINDINGS.md):
  host    : https://{country}.api.lgtviot.com          (staging: qt2-{country}....)
  headers : x-emp-token, x-user-no, x-country-code, x-requester=thinq_mobile,
            x-version, x-device-id (per-device), ...
  list    : GET  /v2.0/device/list
  info    : GET  /v2.0/device/info        (x-device-id header)
  control : POST /v2.0/device/change      body sets Power feature 1=ON / 0=OFF
            (ThingsFeature$PowerValue: VALUE_POWER_ON=1, VALUE_POWER_OFF=0)

Credentials live in reverse/lg_creds.json (git-ignored), produced by lg_login.py
or hand-filled from a mitmproxy capture:
  { "country": "us", "emp_token": "...", "user_no": "...",
    "device_id": "...optional...", "api_version": "1.0",
    "change_body": { ...optional captured /v2.0/device/change template... } }

Usage:
  python lgtv_cloud.py list                 # list devices (find your TV + its device_id)
  python lgtv_cloud.py info [device_id]     # raw device info
  python lgtv_cloud.py get  [device_id]     # parsed power state
  python lgtv_cloud.py power on|off [device_id]

If `change_body` is present in lg_creds.json it is used verbatim (with __ID__ /
__POWER__ placeholders substituted) — this is how you lock in the exact envelope
once you've captured it. Otherwise a best-guess body is sent.
"""
import json, os, sys, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CREDS = os.path.join(HERE, "lg_creds.json")


def creds():
    if not os.path.exists(CREDS):
        sys.exit(f"missing {CREDS} — run lg_login.py or hand-fill it (see module docstring)")
    return json.load(open(CREDS))


def host(c):
    cc = c.get("country", "us")
    pre = "qt2-" if c.get("staging") else ""
    return f"https://{pre}{cc}.api.lgtviot.com"


def headers(c, device_id=None):
    h = {
        "x-api-key": c.get("api_key", "6RMKh9KIWNHyLUKI"),  # CONFIRMED hardcoded in app
        "x-emp-token": c["emp_token"],
        "x-user-no": c.get("user_no", ""),
        "x-country-code": c.get("country", "us").upper(),
        "x-requester": c.get("requester", "thinq_mobile"),
        "x-version": c.get("api_version", "1.0"),
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "okhttp/4.9.2",
    }
    if device_id:
        h["x-device-id"] = device_id
    # Extra captured headers (x-device-product/platform/model/brand/fck, etc.) win.
    h.update(c.get("extra_headers", {}))
    return h


def _http(url, method="GET", body=None, hdrs=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, headers=dict(hdrs or {}), method=method)
    try:
        resp = urllib.request.urlopen(r, timeout=30)
        return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"


def device_list(c):
    s, b = _http(f"{host(c)}/v2.0/device/list", "GET", None, headers(c))
    if s != 200:
        sys.exit(f"device/list failed [{s}]: {b[:400]}")
    data = json.loads(b)
    return data if isinstance(data, list) else data.get("devices") or data.get("deviceList") or data.get("result") or []


def pick(c, device_id=None):
    if device_id:
        return device_id
    if c.get("device_id"):
        return c["device_id"]
    lst = device_list(c)
    if not lst:
        sys.exit("no devices found")
    d = lst[0]
    return d.get("deviceId") or d.get("device_id") or d.get("id") or d.get("uuid")


def device_info(c, device_id):
    s, b = _http(f"{host(c)}/v2.0/device/info", "GET", None, headers(c, device_id))
    return s, b


def set_power(c, device_id, on):
    tmpl = c.get("change_body")
    if tmpl:
        # Captured template with placeholders __ID__ / __POWER__ (1/0) / __POWER_BOOL__.
        raw = json.dumps(tmpl)
        raw = raw.replace("__ID__", device_id)
        raw = raw.replace('"__POWER__"', "1" if on else "0")
        raw = raw.replace("__POWER_BOOL__", "true" if on else "false")
        body = json.loads(raw)
    else:
        # Best guess until you capture the real envelope — see FINDINGS.md.
        body = {
            "deviceId": device_id,
            "requester": c.get("requester", "thinq_mobile"),
            "userNo": c.get("user_no", ""),
            "feature": "Power",
            "value": 1 if on else 0,
        }
    s, b = _http(f"{host(c)}/v2.0/device/change", "POST", body, headers(c, device_id))
    ok = "OK" if s == 200 else "FAIL"
    print(f"[{ok} {s}] POST /v2.0/device/change  body={json.dumps(body)}")
    if s != 200:
        print("   ->", b[:400])
    return s, b


def main():
    if len(sys.argv) < 2:
        print(__doc__); return
    c = creds()
    cmd = sys.argv[1]
    arg = sys.argv[2] if len(sys.argv) > 2 else None
    if cmd == "list":
        print(json.dumps(device_list(c), ensure_ascii=False, indent=2))
    elif cmd == "info":
        s, b = device_info(c, pick(c, arg))
        print(f"[{s}]", b[:2000])
    elif cmd == "get":
        s, b = device_info(c, pick(c, arg))
        print(f"[{s}]", b[:2000])
    elif cmd == "power":
        if arg not in ("on", "off"):
            sys.exit("usage: power on|off [device_id]")
        dev = sys.argv[3] if len(sys.argv) > 3 else None
        set_power(c, pick(c, dev), arg == "on")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()

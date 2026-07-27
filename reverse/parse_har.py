#!/usr/bin/env python3
"""
parse_har.py - extract LG TV-IoT credentials + the device/change body from a HAR.

Capture the LG ThinQ app's traffic (see capture.md), export a HAR (mitmweb:
File > Export; or Charles: File > Export Session > HAR), then:

    python parse_har.py thinq.har

It scans for requests to *.api.lgtviot.com and writes reverse/lg_creds.json with
country / emp_token / user_no / device_id, plus the captured /v2.0/device/change
request body turned into a reusable template (id -> __ID__, power 1/0 -> "__POWER__").
"""
import json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
CREDS = os.path.join(HERE, "lg_creds.json")


def headerval(headers, name):
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value")
    return None


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: python parse_har.py <file.har>")
    har = json.load(open(sys.argv[1], encoding="utf-8"))
    entries = har.get("log", {}).get("entries", [])

    emp_token = user_no = country = device_id = None
    change_body = None
    seen = []

    for e in entries:
        req = e.get("request", {})
        url = req.get("url", "")
        if "api.lgtviot.com" not in url:
            continue
        seen.append(f"{req.get('method')} {url}")
        hs = req.get("headers", [])
        emp_token = emp_token or headerval(hs, "x-emp-token")
        user_no = user_no or headerval(hs, "x-user-no")
        cc = headerval(hs, "x-country-code")
        if cc:
            country = country or cc.lower()
        did = headerval(hs, "x-device-id")
        if did:
            device_id = device_id or did
        m = re.search(r"https://(?:qt2-)?([a-z]{2})\.api\.lgtviot\.com", url)
        if m:
            country = country or m.group(1)
        if "/v2.0/device/change" in url and req.get("method") == "POST":
            txt = req.get("postData", {}).get("text")
            if txt:
                try:
                    change_body = json.loads(txt)
                except Exception:
                    change_body = txt

    if not seen:
        sys.exit("no api.lgtviot.com requests found in this HAR.")
    print("lgtviot requests seen:")
    for s in seen:
        print("  ", s)

    # Turn the captured change body into a template with placeholders.
    tmpl = None
    if isinstance(change_body, dict):
        raw = json.dumps(change_body)
        if device_id:
            raw = raw.replace(device_id, "__ID__")
        # power value 1/0 -> "__POWER__" (string sentinel the clients substitute)
        raw = re.sub(r'("[Vv]alue"\s*:\s*)(1|0)\b', r'\1"__POWER__"', raw)
        tmpl = json.loads(raw)
        print("\ncaptured device/change body (templated):")
        print(json.dumps(tmpl, indent=2))
    elif change_body:
        print("\ncaptured device/change body (non-JSON):", str(change_body)[:400])

    out = {
        "country": country or "us",
        "emp_token": emp_token or "FILL_ME",
        "user_no": user_no or "FILL_ME",
        "device_id": device_id or "",
        "requester": "thinq_mobile",
        "api_version": "1.0",
        "staging": False,
        "extra_headers": {},
        "change_body": tmpl,
    }
    if os.path.exists(CREDS):
        os.replace(CREDS, CREDS + ".bak")
        print(f"\n(backed up existing creds to {CREDS}.bak)")
    json.dump(out, open(CREDS, "w"), indent=2)
    print(f"\nwrote {CREDS}")
    if not emp_token:
        print("WARNING: no x-emp-token captured — make sure you toggled the TV while recording.")


if __name__ == "__main__":
    main()

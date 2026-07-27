#!/usr/bin/env python3
"""
lg_login.py - helpers for getting the LG TV-IoT credentials (x-emp-token, x-user-no).

There are two ways to obtain the credentials lgtv_cloud.py / the Worker need.

(A) CAPTURE (recommended, definitive) — see reverse/capture.md:
    Run the LG ThinQ app through mitmproxy, toggle the TV power, export a HAR, then:
        python parse_har.py thinq.har
    It writes reverse/lg_creds.json (country, emp_token, user_no, device_id) AND the
    exact /v2.0/device/change body template. This is the only way to lock the body.

(B) EMP OAUTH (no app, but fiddly) — the same flow wideq / HA SmartThinQ implement:
    1. gateway:  GET https://route.lgthinq.com/v1/service/application/gateway-uri
                 (country headers) -> regional empUri / thinq2Uri / oauthUri.
    2. login:    open the EMP login page in a browser, sign in, capture the
                 redirect URL containing the OAuth `code`/`access_token`.
    3. exchange: signature-signed POST to emp-oauth.lgecloud.com/oauth/1.0/oauth2/token
                 -> access_token (this is the x-emp-token) + refresh_token + userNo.
    Implementing (B) fully means porting wideq's signature scheme; (A) is faster.

This script implements the gateway lookup from (B) so you can confirm your region's
hosts, and scaffolds lg_creds.json. Fill emp_token/user_no via (A) or finish (B).

Usage:
  python lg_login.py gateway [COUNTRY] [LANG]    # e.g. gateway US en-US
  python lg_login.py init    [COUNTRY]           # write a blank lg_creds.json to fill
"""
import json, os, sys, uuid, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CREDS = os.path.join(HERE, "lg_creds.json")
GATEWAY = "https://route.lgthinq.com/v1/service/application/gateway-uri"


def _http(url, headers):
    r = urllib.request.Request(url, headers=headers, method="GET")
    try:
        resp = urllib.request.urlopen(r, timeout=30)
        return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"


def gateway(country="US", lang="en-US"):
    # Header scheme matches the thinq2 client (wideq). x-message-id is a random b64-ish id.
    headers = {
        "x-api-key": "VGhpblExX2",  # placeholder; the real thinq2 key is widely published
        "x-client-id": uuid.uuid4().hex,
        "x-country-code": country,
        "x-language-code": lang,
        "x-message-id": uuid.uuid4().hex[:22],
        "x-service-code": "SVC202",
        "x-service-phase": "OP",
        "x-thinq-app-level": "PRD",
        "x-thinq-app-os": "ANDROID",
        "x-thinq-app-type": "NUTS",
        "x-thinq-app-ver": "5.0.12120",
        "Accept": "application/json",
        "user-agent": "okhttp/4.9.2",
    }
    s, b = _http(GATEWAY, headers)
    print(f"[{s}] {GATEWAY}")
    print(b[:2000])
    print("\nNote: a 4xx here usually means the x-api-key placeholder needs the real")
    print("thinq2 key (see wideq's constants). The hosts you want are empUri / oauthUri /")
    print("thinq2Uri / countryCode in the JSON above.")


def init(country="us"):
    if os.path.exists(CREDS):
        sys.exit(f"{CREDS} already exists — refusing to overwrite")
    tmpl = {
        "country": country.lower(),
        "emp_token": "FILL_ME (x-emp-token)",
        "user_no": "FILL_ME (x-user-no)",
        "device_id": "",
        "requester": "thinq_mobile",
        "api_version": "1.0",
        "staging": False,
        "extra_headers": {},
        "change_body": None,
        "_note": "Fill emp_token/user_no/device_id from a capture (parse_har.py) or EMP OAuth."
    }
    json.dump(tmpl, open(CREDS, "w"), indent=2)
    print(f"wrote {CREDS} — fill it in.")


def main():
    if len(sys.argv) < 2:
        print(__doc__); return
    cmd = sys.argv[1]
    if cmd == "gateway":
        gateway(*(sys.argv[2:] or ["US", "en-US"]))
    elif cmd == "init":
        init(*(sys.argv[2:] or ["us"]))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()

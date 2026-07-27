# Capturing the LG TV-IoT credentials & control body (mitmproxy)

Goal: obtain `x-emp-token`, `x-user-no`, your TV's `device_id`, and the exact
`POST /v2.0/device/change` request body the app sends to power the TV on/off.
This pins down the one obfuscated piece (`buildChangeBody` / `change_body`).

## 1. Set up mitmproxy with the phone

1. `pip install mitmproxy` (or use Charles). Start `mitmweb` (has easy HAR export).
2. Phone + computer on the same wifi. Set the phone's wifi proxy to your computer's
   IP, port 8080.
3. Install mitmproxy's CA cert on the phone (`http://mitm.it`). On Android 7+ a
   user-CA isn't trusted by apps by default — ThinQ may also pin certs. If you see
   only TLS errors, options:
   - Use an Android emulator + `frida` with a TLS-unpinning script, or
   - rely on the **app on an older/rooted device**, or
   - capture just the **lgtviot** host (some LG hosts pin, the IoT API often doesn't).

## 2. Record the control  — FIRST decide if a cloud path even exists

The lgtviot REST API has **no** power-control endpoint (`device/change` is rename-only),
so the #1 question this capture answers is: **does toggling TV power fire ANY cloud
request, or only local LAN traffic?** (See reverse/FINDINGS.md "OPEN" section.)

1. Open LG ThinQ, go to your TV.
2. **Toggle TV power OFF, then ON** in the app (do each once, slowly), watching mitmweb live.
3. Note what happens when you toggle power:
   - **A cloud POST appears** (to `*.api.lgtviot.com` or any other LG host) → record its
     host + path + body. THAT is the control endpoint to wire into the Worker
     (`LG_CONTROL_PATH` + `LG_CHANGE_BODY`).
   - **Only local traffic** (a websocket to the TV's LAN IP on port 3000/3001, or UDP
     packets to port 9) → TV power is **LAN-only**; a cloud Worker can't do it and you
     need the plan-B LAN agent. Stop here and report that.
4. Also open the TV's detail once so the device list/info calls fire (those ARE cloud).

## 3. Export + parse

1. In mitmweb: **File → Export** → HAR → `thinq.har` (or Charles → Export Session → HAR).
2. `python parse_har.py thinq.har`
   → writes `reverse/lg_creds.json` (country, emp_token, user_no, device_id) and the
   templated `change_body`.

## 4. Verify control headlessly

```bash
python lgtv_cloud.py list            # confirm your TV + device_id
python lgtv_cloud.py power off
python lgtv_cloud.py power on         # needs Quick Start+ / Mobile TV On enabled on the TV
python lgtv_cloud.py get
```

When `power off`/`on` actually switch the TV, you're done — copy the values into the
Worker secrets/vars (`LG_EMP_TOKEN`, `LG_USER_NO`, `LG_COUNTRY`, `LG_DEVICE_ID`) and,
if the captured body differs from the default, mirror it in `src/index.js`
`buildChangeBody()`.

## Notes

- `x-emp-token` expires. If control starts returning 401, re-capture (or implement
  the EMP OAuth refresh in `lg_login.py` and store `LG_REFRESH`).
- If you captured extra required headers (`x-device-product/platform/model/brand/fck`),
  parse_har leaves an `extra_headers` slot in `lg_creds.json` — add them there and
  mirror them in the Worker's `lgHeaders()`.

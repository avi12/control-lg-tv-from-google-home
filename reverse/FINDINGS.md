# tv-fix — reverse-engineering notes (LG ThinQ `com.lgeha.nuts` 5.0.12120)

Goal: turn LG TVs **on/off** and expose them to **Google Home** (à la `ac-fix`).

## TL;DR — how the app controls TVs

The ThinQ app drives webOS TVs through **three** channels. The important
discovery: there is a **dedicated TV cloud** (`*.api.lgtviot.com`) that does
power on/off remotely — so an `ac-fix`-style **Worker-only, phone-only design
DOES work** (no LAN agent needed), as long as the TV is left in network-standby
("Quick Start+").

| Action | Mechanism | Cloud-reachable? |
|--------|-----------|------------------|
| **Power ON / OFF (remote)** | LG **TV-IoT cloud**: `POST https://{country}.api.lgtviot.com/v2.0/device/change`, body sets the `Power` feature (**0 = off, 1 = on**). Auth header `x-emp-token`. | ✅ **cloud** ← use this |
| Power OFF (same wifi, fast path) | webOS **SSAP** `ssap://system/turnOff` over a local websocket (Connect SDK `WebOSTVService`, port 3000/3001). | ❌ LAN only |
| Power ON (same wifi) | **Wake-on-LAN** magic packet, UDP **port 9**, ×3 to the TV's IP over wifi ("Mobile TV On"). SSAP `powerOn()` returns `notSupported`. | ❌ LAN only |
| Volume / input / channel / apps | SSAP `ssap://audio/*`, `ssap://tv/*`. | ❌ LAN only |
| Device list / metadata | thinq2 cloud `/service/devices`; lgtviot `/v2.0/device/list`. | ✅ cloud |

The app prefers local SSAP/WoL when the phone is on the same wifi (lower latency),
but falls back to the **lgtviot cloud** for remote control — which is exactly the
path our Worker uses. **Power-ON over cloud is model/config-dependent**: the TV must
keep its network module alive in standby ("Quick Start+" / "Mobile TV On" enabled),
otherwise the cloud can't reach it to wake it. Power-OFF always works.

### The TV cloud API — what's CONFIRMED vs OPEN

**Host:** `https://{country}.api.lgtviot.com` (e.g. `us`, `kr`); staging `qt2-{country}.api.lgtviot.com`.
From `smali_classes13/j0/a.smali` (`"https://%s.api.lgtviot.com"`).

**Retrofit interface** `smali_classes13/j0/i.smali` — the complete endpoint set:
- `GET  /v2.0/device/list`, `GET /v2.0/device/info`, `GET /v2.0/device/can_control`
- `POST /v2.0/device/change` — **device RENAME only** (body `{userNo, deviceId, requester, alias}`,
  built by `j0/e.smali` — verified field-by-field). The only `POST` that takes a JSON body besides reset.
- `POST /v2.0/device/reset`

**There is NO power-control endpoint in this REST API.** Every `j0/h` wrapper method maps
to one of the above (verified: only the rename method posts to `device/change`). So **TV
power on/off does NOT go through the lgtviot v2.0 REST API.**

**Headers (CONFIRMED):** interceptor `j0/h$b.smali` adds **`x-api-key: 6RMKh9KIWNHyLUKI`**
(hardcoded, verified) plus `x-emp-token`, `x-user-no`, `x-country-code`,
`x-requester` (= `"thinq_mobile"`), `x-version`, and per-call `x-device-id`.

**Power feature (CONFIRMED):** `smali_classes6/com/lge/lms/things/ThingsFeature$PowerValue.smali`
→ `VALUE_POWER_OFF = 0`, `VALUE_POWER_ON = 1`.

**Control flow (CONFIRMED up to the LMS boundary):** `tvservice/LGTvService.setPowerStatus()`
finds the device's `ThingsFeature$Power`, calls `setValue(ON|OFF)`, then hands it to
`ThingsServiceDelegate.control()` → IPC into the `com.lge.lms` library.

**OPEN — the actual power-control transport.** It is inside the obfuscated/IPC LMS library;
it is **not** the lgtviot REST API, and `com/lge/lms` contains **no hardcoded hosts**. Two
candidates, and they have very different consequences for a cloud Worker:
- **(likely) local Connect SDK** — webOS `ssap://system/turnOff` over the LAN websocket +
  Wake-on-LAN for power-on (both are definitely bundled and wired to `powerOff`/WoL).
  If this is the only power path → **a cloud Worker cannot do power; you'd need a LAN agent.**
- **(possible) an LMS cloud/MQTT control channel** whose host is fetched at runtime (the
  presence of `/v2.0/device/can_control` — returns `canControl`/`drControl` — hints remote
  control is at least gated/possible). If so → the Worker path works once that channel is found.

> ⚠️ **This is the make-or-break unknown, and static RE can't settle it.** The mitmproxy
> capture (`reverse/capture.md`) now has a FIRST job before grabbing any body: **toggle TV
> power and watch whether ANY cloud request fires at all** (vs only local socket / UDP:9
> traffic). If a cloud control request appears, capture its host + path + body — that's the
> real endpoint to wire into the Worker. If only local traffic appears, TV power is LAN-only
> and the project needs a small always-on LAN agent (plan B below).

## Evidence (smali)

- **Connect SDK bundled:** `com.connectsdk.service.WebOSTVService`,
  `NetcastTVService`, `DLNAService`, `DIALService`, `RokuService`, `AirPlayService`
  (Connect SDK is LG's open-source TV-control SDK).
- **Turn-off:** `smali_classes3/com/connectsdk3/service/WebOSTVService.smali`
  `powerOff()` → `ServiceCommand("ssap://system/turnOff")` → `.send()`.
- **Turn-on unsupported on socket:** same file, `powerOn()` → `ServiceCommandError.notSupported()`.
- **Wake-on-LAN:** `smali_classes13/d/g.smali` — `wakeOnLan(ip, mac)`:
  builds the magic packet, `new DatagramPacket(buf, ..., port=0x9)`, `DatagramSocket.send()` ×3.
  Log strings: `"wakeOnLan ipAddress: "`, `"wakeOnLan wifi not connected"`, `"wakeOnLan invalid parameter"`.
  This is the "Mobile TV On" feature (unicast magic packet over wifi).
- **SSAP command surface** (from `WebOSTVService.smali`): `ssap://system/turnOff`,
  `ssap://audio/{getVolume,setVolume,volumeUp,volumeDown,setMute}`,
  `ssap://tv/{channelUp,channelDown,openChannel,switchInput,getChannelList,getExternalInputList,getCurrentChannel}`,
  `ssap://webapp/*`, `ssap://com.webos.service.networkinput/getPointerInputSocket` (pointer/remote).

## The cloud (thinq2) stack — same family as `wideq` / HA "SmartThinQ"

- **Gateway:** `POST https://route.lgthinq.com/v1/service/application/gateway-uri`
  (headers `x-country`, `x-message-id`, `x-thinq-app-*`) → returns regional
  `thinq2Uri`, `empUri`, terms URIs.
- **Auth (EMP OAuth):** `https://emp-oauth.lgecloud.com` + login host
  `https://kr.emp.lgsmartplatform.com` (signature-based OAuth; QA hosts `qa-emp-oauth`,
  `qt2-kr.emp...` also present). Same flow `wideq`/`thinq2` libs implement.
- **Device control:** Retrofit `INetworkModuleIOTSS`
  → `POST proxy/v1/service/devices/{deviceId}/control-sync` (body = `JsonObject`).
  Also `GET proxy/v1/service/devices/{deviceId}` (status), `GET proxy/v1/service/devices` (list),
  `POST proxy/v1/service/devices/{deviceId}/config`.
- Other hosts seen: `common.lgthinq.com`, `kic*.lgthinq.com` (care/HLP webviews),
  `hdss*.lgthinq.com` (media/icons), `aic-hcss.lgthinq.com`, `chatbot.lgthinq.com`.
- Device-type codes live under `smali*/com/lgeha/nuts/shared/products/_<type>/` —
  TV-family parsers at `_701`, `_801` (and `_501/_504/_505` soundbar/audio).

## Decompile layout

- `decoded/` — full apktool output (`smali*`, `assets/`, `res/`, `AndroidManifest.xml`).
- Useful assets: `assets/lgthings_supported_device.xml` (device-type → name map; `"17":"TV"`),
  `assets/api_key.txt` (Amazon/Alexa key — not relevant), `assets/deep_link.json`.
- Reproduce: `java -jar reverse/apktool.jar d -f -o reverse/decoded apk/<apk>`.

## What this means for the Google-Home goal

User constraint (confirmed): **phone-only, nothing always-on at home**, and LG ships
**no** native ThinQ→Google-Home integration for these TVs. So we replicate `ac-fix`
exactly, pointed at the **lgtviot cloud** instead of Electra:

```
"Hey Google, turn off the TV"
  → Gemini/Google Home cloud
  → POST {SYNC|QUERY|EXECUTE} → our Cloudflare Worker
        ├ /authorize + /token   (single-user OAuth2, we are the auth server)
        └ lgtviot client: EMP token → POST {country}.api.lgtviot.com/v2.0/device/change {Power:0|1}
  → LG TV cloud → TV
```

This works **without any LAN device ONLY IF** a cloud power-control channel exists
(the OPEN question above). The capture settles it. If it does, power-**ON** still
needs the TV to keep its network alive in standby (**Quick Start+** + **Mobile TV On**)
or the cloud can't wake it; power-OFF is unconditional. If the capture shows power is
**LAN-only**, fall back to plan B (a tiny always-on LAN agent doing SSAP + WoL).

### Build plan (mirrors `ac-fix`)

1. **Auth / token mint.** Reuse the LG EMP login flow (`emp-oauth.lgecloud.com` +
   `route.lgthinq.com` gateway, the same flow `wideq`/HA SmartThinQ implement) to get
   the user's `x-emp-token` + `userNo` + country. Store a refresh path like `ac-fix`'s
   `refresh_token.txt`.
2. **Discover the exact `device/change` power body** with mitmproxy on the live app
   (toggle TV on/off, capture the request to `*.api.lgtviot.com`). Confirm the JSON
   envelope around `Power` (0/1) and the `deviceId` of the TV (from `/v2.0/device/list`).
3. **Python control client** (`reverse/lgtv_cloud.py`, à la `reverse/tadiran_mobile.py`):
   `python lgtv_cloud.py power on|off|get|list`. Verify end-to-end before touching Google.
4. **Cloudflare Worker** (`src/index.js`): single-user OAuth (`/authorize`,`/token`),
   SYNC (one `action.devices.types.TV` or `…SWITCH`/`OUTLET` + trait `OnOff`),
   QUERY (read state via `/v2.0/device/info`), EXECUTE (`device/change` Power 0/1),
   `/health`. Cache the EMP token in KV. Same `wrangler.toml` + secrets pattern as `ac-fix`.
5. **Register Google C2C integration** + link in the Home app + voice-test — identical
   to `ac-fix` steps 3–4.

The local SSAP/WoL primitives (`ssap://system/turnOff`, WoL magic packet to UDP 9)
are documented above as a **fallback** if a given TV refuses cloud power-on — but
they need a LAN agent, so they're plan B only.

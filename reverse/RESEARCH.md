# tv-fix — full research write-up

How we went from *"reverse-engineer the LG ThinQ APK to turn TVs on/off and link them to
Google Home"* to a **working, verified solution** — including the wrong turns, because the
wrong turns are where the real findings came from.

Goal, modeled on the sibling project `ac-fix` (which bridged a Tadiran AC's display light to
Google Home via a Cloudflare Worker talking to the vendor cloud).

Target: `com.lgeha.nuts` (LG ThinQ) v5.0.12120, a 191 MB APK.

---

## 1. Decompile & first map

- `apktool d` on the APK → `reverse/decoded/` (smali, assets, manifest).
- Asset triage: `lgthings_supported_device.xml` (device-type map; `"17":"TV"`),
  `api_key.txt` (an **Amazon/Alexa** key — red herring), `lgthings_config`.
- Endpoint sweep over smali surfaced the **thinq2** platform: gateway `route.lgthinq.com`,
  EMP OAuth `emp-oauth.lgecloud.com`, paths `/thinq/v1`, `/thinq/v2`. Same family the
  `wideq` / Home Assistant `SmartThinQ` projects use.
- Retrofit interface `INetworkModuleIOTSS` exposed the appliance control endpoint
  `POST proxy/v1/service/devices/{deviceId}/control-sync`.

Working hypothesis at this point (later proven wrong): "TVs are controlled via the thinq2
cloud like the AC — replicate `control-sync`."

## 2. How the app *actually* talks to a TV

Grepping for TV-specific control revealed the app bundles **Connect SDK**
(`com.connectsdk.service.WebOSTVService`) — LG's open-source local TV-control SDK:

- **Power OFF** → `WebOSTVService.powerOff()` builds SSAP `ssap://system/turnOff` over a
  **local websocket**. (`smali_classes3/.../WebOSTVService.smali`)
- **Power ON** → `powerOn()` returns **`notSupported`** — the socket can't wake a sleeping
  TV. Instead the app sends a **Wake-on-LAN** magic packet to **UDP port 9**
  (`smali_classes13/d/g.smali`, `wakeOnLan(ip, mac)` — log strings `"wakeOnLan ipAddress: "`).
- Full SSAP surface present: `ssap://audio/*`, `ssap://tv/*`, pointer/input socket, etc.

So TV power is fundamentally **local-network**, matching LG's "Mobile TV On → Turn On via
Wi-Fi/Bluetooth" feature (a phone→TV magic packet).

## 3. Was there *any* cloud path? (the part that took the longest)

The AC analogy kept pulling us toward a cloud control endpoint, so we chased it hard.

- An exploratory sub-agent claimed TV power = `POST /v2.0/device/change` with
  `{command:"powerControl", value:{power:1}}` on a dedicated **`api.lgtviot.com`** cloud.
  **Verified against smali and it was partly hallucinated** — the string `"powerControl"`
  exists nowhere in that path.
- We *did* confirm real facts about the **lgtviot** cloud:
  - Host `https://{country}.api.lgtviot.com` (`j0/a.smali`: `"https://%s.api.lgtviot.com"`).
  - Retrofit `j0/i.smali` endpoints: `/v2.0/device/{list,info,can_control,reset}` and
    `POST /v2.0/device/change`.
  - Hardcoded header **`x-api-key: 6RMKh9KIWNHyLUKI`** (`j0/h$b.smali`), plus `x-emp-token`,
    `x-user-no`, `x-country-code`, `x-requester:"thinq_mobile"`.
  - Power feature constants: `ThingsFeature$PowerValue` → `ON=1`, `OFF=0`.
- **But** tracing every `j0/h` wrapper proved `POST /v2.0/device/change` is **device-RENAME
  only** (body `{userNo, deviceId, requester, alias}`, built field-by-field in `j0/e.smali`).
  **There is no power-control endpoint in the lgtviot REST API.**
- TV power instead flows `LGTvService.setPowerStatus()` → `ThingsServiceDelegate.control()`
  → IPC into the obfuscated `com.lge.lms` library, which has **no hardcoded hosts**. Its
  real-time transport is **AWS IoT MQTT** (`ssl://<prefix>.iot.<region>.amazonaws.com:8883`,
  gateway returns `mqttServer`) + `kic-iotservice.lgthinq.com`.

Conclusion of the RE phase: a cloud control channel may exist for *cloud-registered* TVs, but
it's an MQTT path we couldn't pin from static analysis — and power-**on** is physically a LAN
magic packet regardless.

## 4. Web research — is cloud-only even possible?

(See `reverse/CLOUD-ONLY.md` for sources.)

- LG's official **ThinQ Connect** API (PAT-based; used by HA `lg_thinq` and `pythinqconnect`)
  defines **31 device types — none is TV**. TVs aren't cloud-controllable there.
- LG docs: turning a TV on from a phone is the local **Wi-Fi/Bluetooth** "Mobile TV On"
  feature. The entire open-source ecosystem (HA `webostv`, `bscpylgtv`) = **SSAP over LAN +
  Wake-on-LAN on the same subnet**. Nobody powers a deep-standby TV on from the cloud.
- Verdict: cloud-only ON is impossible unless the TV holds a live cloud link in standby
  (Quick Start+). Even then it needs the un-pinned MQTT channel.

## 5. The deciding fact (from the user)

The user checked the LG app: **the TVs are not registered to their LG cloud account at all —
the app reaches them only over local Wi-Fi.** That closes the cloud question entirely:

> There is no cloud path for these TVs. Control is purely local: SSAP + Wake-on-LAN.

This was also corroborated by their report of an app bug — when the TV is off the app shows it
"offline" and needs a force-stop/relaunch. That's exactly the SSAP-socket discovery failing
when `:3001` is down; WoL doesn't care, which is why we can do better than the app.

So the project **simplifies**: drop all LG-cloud work (no EMP token, no lgtviot, no AWS IoT,
no mitmproxy/frida capture, no expiring credentials). Use only WoL + webOS SSAP.

## 6. Building & proving local control (`lgtv_local.py`)

Dependency-free (stdlib only), so it runs even on a phone via Termux.

- **Discovery:** SSDP M-SEARCH (webOS STs incl. `urn:lge-com:service:webos-second-screen:1`),
  with a **subnet port-scan fallback** verified by an actual SSAP websocket handshake (so a
  random service on the port isn't mistaken for a TV). MAC resolved from the OS ARP table.
- **The port/TLS finding:** on the user's network, two candidates had ports open but the
  plaintext `:3000` handshake got an empty reset. Probing showed modern webOS (2022+) **only
  serves secure `wss://:3001`** (self-signed TLS); plaintext `:3000` is disabled. The client
  was updated to try `:3001` (TLS, cert verification off) first, falling back to `:3000`.
- **Power ON:** standard WoL magic packet (`b"\xff"*6 + mac*16`) to UDP 9 & 7, using the
  cached MAC (so it works when the TV is off and undiscoverable).
- **Power OFF / status:** a minimal stdlib RFC6455 websocket client does the webOS
  registration handshake (one-time on-screen pairing → client-key cached per TV), then sends
  `ssap://system/turnOff` or reads `ssap://com.webos.service.tvpower/power/getPowerState`.

### Verified live on the user's two TVs
```
scan      -> [0] TV Primary  192.168.1.xxx  4c:ba:d7:xx:xx:xx
             [1] TV Secondary 192.168.1.yyy  84:93:ec:yy:yy:yy   (LG Innotek OUI)
off --tv 0 -> paired, turnOff sent           (TV physically turned off)
on  --tv 0 -> WoL sent; status -> {"state":"Active"}   (TV physically turned on)
off/on --tv 1 -> same, confirmed             (both directions, both TVs)
```

## 7. Wiring to Google Home (`src/index.js` + `agent.py`)

Same Cloud-to-cloud shape as `ac-fix`, with a LAN agent because a Worker can't reach the LAN:

- **Worker** (`src/index.js`): single-user OAuth (`/authorize`, `/token`), Google fulfillment
  (`SYNC`/`QUERY`/`EXECUTE`/`DISCONNECT`), and a tiny **command queue** in KV. `EXECUTE` enqueues
  `{device,on}` and answers `SUCCESS` optimistically (sub-second, so Google never marks the
  device unreachable). `SYNC` reflects whatever TVs the agent registered; `QUERY` returns
  last reported state. New `/agent/poll` + `/agent/report` endpoints (bearer `AGENT_TOKEN`).
- **LAN agent** (`reverse/agent.py`): registers the TVs (from `lgtv_device.json`), long-polls
  `/agent/poll`, runs `lgtv_local`'s WoL/SSAP for each command, and reports power state back.
  Fast state reads (port-probe before the slow TLS handshake, so an off TV reports instantly).

### Verified
- `bun run test` → **20/20** (OAuth, SYNC/QUERY/EXECUTE, agent queue, optimistic state).
- Live end-to-end against a local mock Worker: agent registered both TVs, the mock queued an
  `ON` for TV Primary, the agent **polled it, fired the WoL packet, and reported state back**.

Remaining (user-side, needs their accounts; identical to `ac-fix`): deploy the Worker to
Cloudflare, run `agent.py` on an always-on LAN host (or an ESP32), and register + link the
Google Cloud-to-cloud integration. Runbook in `README.md`.

---

## What the reverse engineering actually yielded

| Question | Answer | Evidence |
|---|---|---|
| How does the app turn a TV **off**? | webOS SSAP `ssap://system/turnOff` over local `wss://:3001` | `WebOSTVService.smali` |
| How does it turn a TV **on**? | Wake-on-LAN magic packet, UDP 9 (sleeping TV has no socket) | `smali_classes13/d/g.smali`; `powerOn()=notSupported` |
| Is there a cloud control path? | Not for these TVs (not cloud-registered). lgtviot REST = account/rename only; power rides un-pinned AWS-IoT MQTT for cloud-registered sets | `j0/i.smali`, `j0/e.smali`, `com.lge.lms` |
| Confirmed cloud constants (unused, kept for reference) | `x-api-key: 6RMKh9KIWNHyLUKI`; Power ON=1/OFF=0 | `j0/h$b.smali`, `ThingsFeature$PowerValue` |
| Working solution | local WoL + SSAP, bridged to Google Home by a Worker + LAN agent | this repo, verified live |

The biggest lesson: the AC analogy (pure cloud) was a false lead for TVs, and one sub-agent's
plausible-but-fabricated cloud endpoint had to be caught by re-reading the smali. The honest
finding — *these TVs are LAN-only* — is what produced a robust solution with no vendor cloud,
no accounts, and no tokens to expire.

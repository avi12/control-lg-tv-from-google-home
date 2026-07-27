# Can LG webOS TV power be done cloud-only? — research conclusion

Short answer: **it depends on ONE thing — does your TV keep a cloud connection alive in
standby?** Two cases:

- **Deep-standby TV (default):** when "off", webOS and its cloud link are down; only the
  Wi-Fi/BT module's **Wake-on-LAN** listener remains, and it accepts only a **LAN-local
  magic packet**. No cloud can wake it → cloud-only ON is impossible; needs a LAN device.
- **"Quick Start+" / "Always Ready" TV (what the user reports having):** the TV keeps its
  network stack + a persistent **cloud connection** alive in standby. In this state LG's
  cloud *can* push an on/off command → **cloud-only on/off IS feasible**, provided we
  replicate the cloud control channel the app uses.

So the user's point is correct and changes the verdict: **if the TV is genuinely
cloud-connected in standby, cloud-only is on the table.** The remaining work is to find
and drive that cloud channel — see "The cloud control channel" below.

## The deep-standby case (for reference)

When a webOS TV is in true deep standby, the only thing listening is the Wi-Fi/Bluetooth
module's **Wake-on-LAN** listener (LAN-local magic packet only). LG's "turn the TV on from
your phone" (Settings → Mobile TV On → Turn On via Wi-Fi/Bluetooth) is exactly this — the
*phone* sends the packet over your home Wi-Fi; it doesn't work away from home. The
decompiled app matches (socket `powerOn()` = `notSupported`; WoL to UDP:9). This case
needs a LAN device (the $5 ESP32 bridge below).

## DECISIVE TEST (2 minutes, user-only) — does cloud on/off work away from home?

Take the phone **off the home Wi-Fi** (mobile data only, or a VPN), open LG ThinQ, and try
to turn the TV **ON** and **OFF** while the TV sits in its normal standby:
- **Both work** → the TV accepts cloud control in standby → cloud-only is viable; capture
  the control channel and wire it into the Worker (no LAN hardware needed).
- **Only OFF works / neither** → power-on needs a LAN packet → use the ESP32 bridge.

This single test settles the architecture; nothing in static RE can substitute for it.

## The cloud control channel (if the test passes)

The control command does NOT go through the lgtviot REST API (`/v2.0/device/change` is
device-rename only — verified). It goes through the obfuscated `com.lge.lms` layer over
LG's real-time messaging. The app's messaging stack is **AWS IoT MQTT**
(`ssl://<prefix>.iot.<region>.amazonaws.com:8883`, gateway returns `mqttServer`) plus
`kic-iotservice.lgthinq.com`. Two implications:
- To replicate it we must **capture** it. HTTP parts → mitmproxy. The MQTT publish →
  needs a TLS-unpinning hook (frida) to read the topic + payload, OR inference from the
  `kic-iotservice` HTTP API.
- A Cloudflare Worker CAN still drive it cloud-side: **AWS IoT has an HTTPS publish API**
  (`POST https://<ats-endpoint>/topics/<topic>` with SigV4), so the Worker can publish the
  control message without holding a persistent MQTT socket — once we know the endpoint,
  topic, credentials (Cognito/SigV4), and payload from the capture.

## Why power-ON can't be cloud-only — ONLY in the deep-standby case

- LG's setting is literally **Settings → General → "Mobile TV On" / "TV On with Mobile"
  → Turn On via Wi-Fi / via Bluetooth** — a local phone→TV mechanism, not a cloud one.
- The decompiled ThinQ app matches this: webOS socket `powerOn()` returns `notSupported`;
  power-on is a WoL magic packet to UDP **port 9** (`smali_classes13/d/g.smali`), and
  power-off is local SSAP `ssap://system/turnOff` (Connect SDK).
- The entire open-source ecosystem (Home Assistant `webostv`, `bscpylgtv`, `aiopylgtv`)
  controls the TV via **SSAP over LAN ports 3000/3001** and turns it on via **Wake-on-LAN
  on the same network**. WoL "only works if the TV is connected to the same network …
  routing it to a different subnet requires special router config or may not be possible."
- The official **ThinQ Connect** cloud API (PAT-based, what Home Assistant `lg_thinq` and
  the `pythinqconnect` SDK use) defines **31 device types and none is TV** — TVs aren't
  exposed as controllable cloud devices there at all (only an energy "DR" hook is mentioned
  in LG PR). So even LG's official public cloud API can't power a TV on.

## What this means for our goal

A Cloudflare-Worker-only design (no LAN device) can, at best, turn the TV **off** — and even
that requires replicating LG's undocumented consumer cloud channel (the obfuscated `com.lge.lms`
transport; needs a mitmproxy capture, and uses an expiring EMP token). It can **never** turn the
TV **on**. So a truly cloud-only solution cannot meet the "turn on AND off" goal. Something must
sit on the home LAN to emit the WoL packet.

## The minimal real solution — a ~$5 Wi-Fi micro-bridge (recommended)

The smallest possible "thing on the LAN" is **not a computer / Pi / Home Assistant** — it's a
**$3–6 ESP32 (or Pi Pico W)** flashed with tiny firmware, powered by any USB phone charger
(~0.3 W, plug it in behind the TV and forget it). It bridges our cloud Worker to the TV's
**open, stable local protocols** — no LG account, no EMP token, no app capture, nothing to expire:

```
"Hey Google, turn on/off the TV"
  → Google Home → Cloudflare Worker (OAuth + SYNC/QUERY/EXECUTE)   [already built]
  → persistent link (MQTT topic, or the bridge long-polls the Worker)
  → ESP32 on the LAN:
        ON    → Wake-on-LAN magic packet to the TV's MAC (UDP, same subnet)
        OFF   → webOS SSAP ws://<tv-ip>:3000  ssap://system/turnOff
        QUERY → SSAP power-state read
  → TV
```

Why this is the right call:
- **It actually turns the TV on** (the whole point), because the WoL packet originates on the LAN.
- **No LG cloud reverse-engineering at all** — drops the unresolved `com.lge.lms` transport, the
  mitmproxy capture, and the expiring `x-emp-token`. Uses only WoL + webOS SSAP, the same battle-
  tested protocols Home Assistant uses.
- **Minimal footprint**: a $5 chip on a charger is the least that physics allows; it's not the
  "always-on home machine / HA box" the user ruled out.
- One-time pairing: webOS shows an on-screen "accept" prompt the first time the bridge connects;
  it stores a client-key and never asks again.

## Lesser alternatives (situational)

- **Router-side WoL.** If the home router can send WoL on command and has a cloud/remote API
  (Fritz!Box, some ASUS/UniFi/Mikrotik/OpenWRT setups), the Worker could trigger it — no extra
  hardware. Depends entirely on the specific router; most consumer routers can't be driven from
  the cloud.
- **Phone-as-bridge (when home).** A small Android app / Tasker flow that sends WoL on an FCM
  push from the Worker. Works only while the phone is home on Wi-Fi — so on/off is unreliable
  away from home. Not recommended as the primary path.
- **OFF-only, cloud-only.** Accept that "on" is done with the remote/voice-on-TV, and ship just
  cloud **off**. Smallest scope, no hardware, but only half the goal.

## Recommendation

Keep the already-built Cloudflare Worker (Google OAuth + fulfillment) and add the **$5 ESP32
WoL+SSAP bridge**. It's the only design that reliably turns the TV both on and off, and it's
actually *simpler and more durable* than the cloud-RE path (no tokens, no capture, open protocols).
If even a $5 charger-powered chip is unacceptable, the honest fallback is **cloud OFF-only**.

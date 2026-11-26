# tv-fix — LG webOS TVs on/off, locally and via Google Home

Turn LG webOS TVs on/off without the (buggy) LG app — and optionally say
"Hey Google, turn off the living room TV". Reverse-engineered from the LG ThinQ
app (`com.lgeha.nuts`); full story in **`reverse/RESEARCH.md`**.

## Key finding

These TVs are **LAN-only** — not registered to LG's cloud, so there is no cloud
control path (see `reverse/CLOUD-ONLY.md`). Control is the open local webOS protocol set
that Home Assistant also uses:

- **Power ON** = Wake-on-LAN magic packet (works while the TV is in standby)
- **Power OFF / status** = webOS **SSAP** over `wss://<tv-ip>:3001` (TLS) — modern
  webOS disabled the old plaintext `:3000`.

Because the WoL/SSAP must originate on the home network, the Google-Home path uses a tiny
**LAN agent** (this PC, a Pi, or a ~$5 ESP32) as the muscle; a Cloudflare Worker is the
Google front-end (same Cloud-to-cloud shape as `ac-fix`).

## Part A — local control (works today, no cloud, no account)

`reverse/lgtv_local.py` — dependency-free; runs from any device on the TV's Wi-Fi
(a PC, or your phone via Termux).

```bash
python reverse/lgtv_local.py scan                  # auto-discover all TVs (run while ON)
python reverse/lgtv_local.py list                  # show cached TVs
python reverse/lgtv_local.py off --tv "Primary"    # SSAP turnOff (first run: accept prompt on TV)
python reverse/lgtv_local.py on  --tv "Primary"    # Wake-on-LAN (works from standby)
python reverse/lgtv_local.py status --tv 0
```

`--tv` takes an index, a name substring, or an IP (optional if there's one TV). Discovery
needs each TV **ON** the first time (an off TV answers nothing); it caches name+IP+MAC to
`reverse/lgtv_device.json` and a per-TV pairing key to `reverse/lgtv_keys.json`, so
afterwards `on` wakes even an off TV via the cached MAC.

## Part B — Google Home (voice)

```
"Hey Google, turn off the living room TV"
  → Google Home → Cloudflare Worker  (OAuth + SYNC/QUERY/EXECUTE)   src/index.js
  → command queued in KV
  → LAN agent polls, runs WoL/SSAP on your network                  reverse/agent.py
  → TV ; agent reports state back
```

### B1. Deploy the Worker (Cloudflare, free)
```bash
bun install
bunx wrangler login
bunx wrangler kv namespace create TV_KV          # paste the id into wrangler.toml
bunx wrangler secret put OAUTH_CLIENT_SECRET     # invent a long random string
bunx wrangler secret put AUTH_TOKEN              # invent another long random string
bunx wrangler secret put AGENT_TOKEN             # invent another; shared with the agent
bunx wrangler deploy                             # -> https://lg-tv-power.<you>.workers.dev
```
`bun run test` → 20/20 offline (OAuth + SYNC/QUERY/EXECUTE + agent queue).

### B2. Run the LAN agent (on any always-on box on the TV's network)
```bash
cp reverse/agent_config.example.json reverse/agent_config.json   # set worker URL + AGENT_TOKEN
python reverse/lgtv_local.py scan                # once, with TVs on, to populate device cache
python reverse/agent.py                          # runs forever; registers TVs, polls, executes
```
Check `https://lg-tv-power.<you>.workers.dev/health` → shows the agent "Ns ago" and the TVs.
(For a permanent install: a `systemd` service / Windows Task, or port `agent.py`'s ~30 lines
of WoL+SSAP to an ESP32 with ESPHome's `wake_on_lan`.)

### B3. Register the Google Cloud-to-cloud integration
At [console.home.google.com](https://console.home.google.com) (same Google account as your
Home app): new project → **Cloud-to-cloud** integration → device type **TV**.
- Fulfillment URL `…/fulfillment`, Authorization `…/authorize`, Token `…/token`
- Client ID `lg-tv-google` (= `OAUTH_CLIENT_ID`), Client secret = your `OAUTH_CLIENT_SECRET`
- grant type Authorization code; activate the **Test** tab.

### B4. Link & voice-test
Google Home app → **+ Add** → **Works with Google Home** → `[test] …` → auto-links and
fires SYNC (your TVs appear). Then: "Hey Google, turn off TV Primary." `bunx wrangler tail`
to watch.

## Files

- `reverse/RESEARCH.md` — the full reverse-engineering write-up (journey + findings).
- `reverse/lgtv_local.py` — local control: discovery + WoL + SSAP (no deps).
- `reverse/agent.py` — LAN bridge: polls the Worker, runs WoL/SSAP, reports state.
- `src/index.js` — Cloudflare Worker: OAuth + SYNC/QUERY/EXECUTE + agent queue + `/health`.
- `wrangler.toml`, `test/smoke.mjs` (20/20), `.dev.vars.example`, `reverse/agent_config.example.json`.
- `reverse/FINDINGS.md`, `reverse/CLOUD-ONLY.md` — detailed RE notes & the cloud-only analysis.
- `reverse/decoded/` — full apktool output of the ThinQ APK (git-ignored).

## The APK

The reverse-engineered ThinQ APK (`com.lgeha.nuts`, 183 MB) is too large for git; it's
attached to the [latest GitHub Release](../../releases/latest). Decode it yourself with
`java -jar apktool.jar d <apk>`.

## License

MIT — see [`LICENSE`](LICENSE).

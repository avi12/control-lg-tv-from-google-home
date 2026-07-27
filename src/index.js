/**
 * LG webOS TVs -> Google Home, via a LAN agent (Cloud-to-cloud).
 *
 * These TVs are LAN-only (not on LG's cloud): power-on needs a Wake-on-LAN packet and
 * power-off uses webOS SSAP — both must originate on the home network. So this Worker is
 * the Google front-end (same shape as ac-fix), and a small **LAN agent** (reverse/agent.py,
 * running on a home machine / $5 ESP32) does the actual WoL/SSAP. They talk through a tiny
 * command queue in KV:
 *
 *   "Hey Google, turn off the living room TV"
 *      -> Google Home cloud -> THIS Worker (/fulfillment EXECUTE)
 *      -> Worker enqueues {device, on:false} in KV, answers SUCCESS optimistically
 *      -> LAN agent long-polls /agent/poll, runs SSAP turnOff, reports state to /agent/report
 *
 * The agent also *registers the device list* (it knows the TVs from lgtv_device.json), so
 * SYNC reflects whatever TVs the agent sees — no device config in the Worker.
 *
 * Paths:
 *   GET  /authorize     OAuth2 authorize (Google account-linking; single user)
 *   POST /token         OAuth2 token endpoint
 *   POST /fulfillment   SYNC / QUERY / EXECUTE / DISCONNECT   (auth: Google bearer AUTH_TOKEN)
 *   GET  /agent/poll    LAN agent pulls + clears queued commands   (auth: bearer AGENT_TOKEN)
 *   POST /agent/report  LAN agent reports device list + states     (auth: bearer AGENT_TOKEN)
 *   GET  /health        status (shows known devices + last states)
 */

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      switch (url.pathname) {
        case "/authorize":    return handleAuthorize(request, env, url);
        case "/token":        return handleToken(request, env);
        case "/fulfillment":  return handleFulfillment(request, env);
        case "/agent/poll":   return handleAgentPoll(request, env);
        case "/agent/report": return handleAgentReport(request, env);
        case "/health":       return handleHealth(env);
        default:              return new Response("lg-tv -> google home bridge. see /health", { status: 200 });
      }
    } catch (err) {
      return json({ error: "internal", detail: String(err && err.message || err) }, 500);
    }
  },
};

/* ---- OAuth (single user; we own both sides) — identical to ac-fix ------------ */
async function handleAuthorize(request, env, url) {
  const p = url.searchParams;
  if (p.get("client_id") !== env.OAUTH_CLIENT_ID) return new Response("bad client_id", { status: 400 });
  if (p.get("response_type") !== "code") return new Response("bad response_type", { status: 400 });
  const redirect = p.get("redirect_uri") || "";
  if (!redirect.startsWith("https://oauth-redirect.googleusercontent.com/") &&
      !redirect.startsWith("https://oauth-redirect-sandbox.googleusercontent.com/")) {
    return new Response("bad redirect_uri", { status: 400 });
  }
  const code = randomToken();
  await env.TV_KV.put(`authcode:${code}`, "1", { expirationTtl: 300 });
  const back = new URL(redirect);
  back.searchParams.set("code", code);
  if (p.get("state")) back.searchParams.set("state", p.get("state"));
  return Response.redirect(back.toString(), 302);
}

async function handleToken(request, env) {
  let form;
  try { form = await request.formData(); } catch { return json({ error: "invalid_request" }, 400); }
  const { id, secret } = clientCreds(request, form);
  if (!timingSafeEqual(id, env.OAUTH_CLIENT_ID) || !timingSafeEqual(secret, env.OAUTH_CLIENT_SECRET)) {
    return json({ error: "invalid_client" }, 401);
  }
  const grant = form.get("grant_type");
  if (grant === "authorization_code") {
    const code = form.get("code");
    if (!code || !(await env.TV_KV.get(`authcode:${code}`))) return json({ error: "invalid_grant" }, 400);
    await env.TV_KV.delete(`authcode:${code}`);
    return json({ token_type: "Bearer", access_token: env.AUTH_TOKEN, refresh_token: env.AUTH_TOKEN, expires_in: 3600 });
  }
  if (grant === "refresh_token") {
    if (!timingSafeEqual(form.get("refresh_token"), env.AUTH_TOKEN)) return json({ error: "invalid_grant" }, 400);
    return json({ token_type: "Bearer", access_token: env.AUTH_TOKEN, expires_in: 3600 });
  }
  return json({ error: "unsupported_grant_type" }, 400);
}

function clientCreds(request, form) {
  let id = form.get("client_id"), secret = form.get("client_secret");
  if (!id || !secret) {
    const a = request.headers.get("authorization") || "";
    if (a.startsWith("Basic ")) {
      try { const d = atob(a.slice(6)); const i = d.indexOf(":");
            if (i >= 0) { id = id || d.slice(0, i); secret = secret || d.slice(i + 1); } } catch {}
    }
  }
  return { id, secret };
}

/* ---- Google smart-home fulfillment ------------------------------------------ */
async function handleFulfillment(request, env) {
  if (!timingSafeEqual(request.headers.get("authorization") || "", `Bearer ${env.AUTH_TOKEN}`)) {
    return json({ error: "unauthorized" }, 401);
  }
  const body = await request.json();
  const requestId = body.requestId;
  const intent = body.inputs && body.inputs[0] && body.inputs[0].intent;
  const devices = await getDevices(env);

  if (intent === "action.devices.SYNC") {
    return json({
      requestId,
      payload: {
        agentUserId: "lg-tv-user",
        devices: devices.map((d) => ({
          id: d.id,
          type: "action.devices.types.TV",
          traits: ["action.devices.traits.OnOff"],
          name: { name: d.name, nicknames: [d.name], defaultNames: [`LG ${d.name}`] },
          willReportState: false,
          roomHint: d.room || undefined,
          deviceInfo: { manufacturer: "LG", model: "webOS TV", hwVersion: "1.0", swVersion: "1.0" },
        })),
      },
    });
  }

  if (intent === "action.devices.QUERY") {
    const reqIds = (body.inputs[0].payload.devices || []).map((d) => d.id);
    const out = {};
    for (const id of reqIds) {
      const st = await env.TV_KV.get(`state:${id}`, "json");
      out[id] = st ? { online: !!st.online, status: "SUCCESS", on: !!st.on }
                   : { online: false, status: "OFFLINE" };
    }
    return json({ requestId, payload: { devices: out } });
  }

  if (intent === "action.devices.EXECUTE") {
    const out = [];
    for (const cmd of body.inputs[0].payload.commands || []) {
      const ids = (cmd.devices || []).map((d) => d.id);
      for (const ex of cmd.execution || []) {
        if (ex.command === "action.devices.commands.OnOff") {
          const on = !!ex.params.on;
          for (const id of ids) await enqueue(env, id, on);   // hand to the LAN agent
          out.push({ ids, status: "SUCCESS", states: { on, online: true } });
        } else {
          out.push({ ids, status: "ERROR", errorCode: "actionNotAvailable" });
        }
      }
    }
    if (!out.length) out.push({ ids: [], status: "ERROR", errorCode: "actionNotAvailable" });
    return json({ requestId, payload: { commands: out } });
  }

  if (intent === "action.devices.DISCONNECT") return json({});
  return json({ requestId, payload: { errorCode: "notSupported" } });
}

/* ---- command queue + device/state store (shared with the LAN agent) --------- */
async function getDevices(env) {
  return (await env.TV_KV.get("devices", "json")) || [];
}

// Enqueue a command and optimistically set desired state (Google reads it back fast).
async function enqueue(env, id, on) {
  const q = (await env.TV_KV.get("queue", "json")) || [];
  q.push({ id, on, ts: Date.now() });
  await env.TV_KV.put("queue", JSON.stringify(q));
  const st = (await env.TV_KV.get(`state:${id}`, "json")) || {};
  await env.TV_KV.put(`state:${id}`, JSON.stringify({ ...st, on, online: true }));
}

/* ---- LAN agent endpoints ---------------------------------------------------- */
function agentAuthed(request, env) {
  return timingSafeEqual(request.headers.get("authorization") || "", `Bearer ${env.AGENT_TOKEN}`);
}

// Agent pulls all pending commands (and the queue is cleared). ONE KV read per call,
// and a write only when there were actually commands — kept deliberately frugal so a
// 24/7 polling agent stays within Cloudflare's free-tier daily quotas (esp. KV writes,
// which are capped at 1,000/day). No long-poll busy-read loop.
async function handleAgentPoll(request, env) {
  if (!agentAuthed(request, env)) return json({ error: "unauthorized" }, 401);
  const q = (await env.TV_KV.get("queue", "json")) || [];
  if (q.length) await env.TV_KV.put("queue", "[]");   // write only when non-empty
  return json({ commands: q });
}

// Agent registers the device list and reports live states.
async function handleAgentReport(request, env) {
  if (!agentAuthed(request, env)) return json({ error: "unauthorized" }, 401);
  const body = await request.json();
  if (Array.isArray(body.devices)) {
    await env.TV_KV.put("devices", JSON.stringify(body.devices));
  }
  if (body.states && typeof body.states === "object") {
    for (const [id, st] of Object.entries(body.states)) {
      await env.TV_KV.put(`state:${id}`, JSON.stringify({ on: !!st.on, online: st.online !== false }));
    }
  }
  await env.TV_KV.put("agent:lastSeen", String(Date.now()));
  return json({ ok: true });
}

async function handleHealth(env) {
  const devices = await getDevices(env);
  const lastSeen = await env.TV_KV.get("agent:lastSeen");
  const states = {};
  for (const d of devices) states[d.id] = await env.TV_KV.get(`state:${d.id}`, "json");
  const agentAgeSec = lastSeen ? Math.round((Date.now() - Number(lastSeen)) / 1000) : null;
  return json({ ok: true, agent: agentAgeSec == null ? "never" : `${agentAgeSec}s ago`,
                devices, states });
}

/* ---- helpers ---------------------------------------------------------------- */
function json(o, status = 200) { return new Response(JSON.stringify(o), { status, headers: { "content-type": "application/json" } }); }
function randomToken() { const a = new Uint8Array(24); crypto.getRandomValues(a); return [...a].map(b => b.toString(16).padStart(2, "0")).join(""); }
function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let o = 0; for (let i = 0; i < a.length; i++) o |= a.charCodeAt(i) ^ b.charCodeAt(i); return o === 0;
}

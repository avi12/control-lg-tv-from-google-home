// Offline smoke tests for the Worker: OAuth + Google fulfillment + LAN-agent queue.
// No network. Run: node test/smoke.mjs
import worker from "../src/index.js";

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.error("  FAIL:", msg); } }
function eq(a, b, msg) { ok(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)})`); }

const AUTH_TOKEN = "test-auth-token";
const AGENT_TOKEN = "test-agent-token";

function makeKV() {
  const m = new Map();
  return {
    async get(k, t) { const v = m.has(k) ? m.get(k) : null; return t === "json" && v != null ? JSON.parse(v) : v; },
    async put(k, v) { m.set(k, v); },
    async delete(k) { m.delete(k); },
  };
}

const env = {
  OAUTH_CLIENT_ID: "lg-tv-google", OAUTH_CLIENT_SECRET: "test-secret",
  AUTH_TOKEN, AGENT_TOKEN, TV_KV: makeKV(),
};

const req = (path, opts = {}) => worker.fetch(new Request(`https://w.dev${path}`, opts), env);
const gbearer = { authorization: `Bearer ${AUTH_TOKEN}` };
const abearer = { authorization: `Bearer ${AGENT_TOKEN}` };
const ful = (b) => req("/fulfillment", { method: "POST", headers: gbearer, body: JSON.stringify(b) });

async function main() {
  // --- OAuth authorize + token ---
  {
    const r = await req(`/authorize?client_id=lg-tv-google&response_type=code&state=s1` +
      `&redirect_uri=${encodeURIComponent("https://oauth-redirect.googleusercontent.com/r/p")}`, { redirect: "manual" });
    ok(r.status === 302, "authorize redirects");
    const loc = new URL(r.headers.get("location"));
    const code = loc.searchParams.get("code");
    ok(code, "authorize returns a code");
    eq(loc.searchParams.get("state"), "s1", "authorize echoes state");
    const form = new URLSearchParams({ grant_type: "authorization_code", code, client_id: "lg-tv-google", client_secret: "test-secret" });
    const t = await (await req("/token", { method: "POST", body: form })).json();
    eq(t.access_token, AUTH_TOKEN, "token returns bearer");
  }
  { // bad client secret
    const form = new URLSearchParams({ grant_type: "refresh_token", refresh_token: AUTH_TOKEN, client_id: "lg-tv-google", client_secret: "WRONG" });
    ok((await req("/token", { method: "POST", body: form })).status === 401, "token rejects bad secret");
  }

  // --- agent auth required ---
  ok((await req("/agent/poll")).status === 401, "agent/poll rejects missing token");
  ok((await req("/fulfillment", { method: "POST", body: "{}" })).status === 401, "fulfillment rejects missing bearer");

  // --- agent registers two TVs ---
  {
    const r = await req("/agent/report", { method: "POST", headers: abearer, body: JSON.stringify({
      devices: [{ id: "tv-primary", name: "TV Primary", room: "Living Room" },
                { id: "tv-secondary", name: "TV Secondary", room: "Bedroom" }],
      states: { "tv-primary": { on: true, online: true }, "tv-secondary": { on: false, online: true } },
    }) });
    ok(r.status === 200, "agent/report ok");
  }

  // --- SYNC reflects the agent's devices ---
  {
    const j = await (await ful({ requestId: "1", inputs: [{ intent: "action.devices.SYNC" }] })).json();
    eq(j.payload.devices.length, 2, "SYNC has 2 devices");
    eq(j.payload.devices[0].type, "action.devices.types.TV", "SYNC device type TV");
    ok(j.payload.devices[0].traits.includes("action.devices.traits.OnOff"), "SYNC OnOff trait");
    eq(j.payload.devices[1].name.name, "TV Secondary", "SYNC second device name");
  }

  // --- QUERY reflects reported state ---
  {
    const j = await (await ful({ requestId: "2", inputs: [{ intent: "action.devices.QUERY", payload: { devices: [{ id: "tv-primary" }, { id: "tv-secondary" }] } }] })).json();
    eq(j.payload.devices["tv-primary"].on, true, "QUERY primary on");
    eq(j.payload.devices["tv-secondary"].on, false, "QUERY secondary off");
  }

  // --- EXECUTE enqueues for the agent + sets desired state ---
  {
    const j = await (await ful({ requestId: "3", inputs: [{ intent: "action.devices.EXECUTE", payload: { commands: [
      { devices: [{ id: "tv-secondary" }], execution: [{ command: "action.devices.commands.OnOff", params: { on: true } }] }] } }] })).json();
    eq(j.payload.commands[0].status, "SUCCESS", "EXECUTE success");
    eq(j.payload.commands[0].states.on, true, "EXECUTE optimistic on=true");
  }

  // --- agent polls and gets exactly that command, queue then clears ---
  {
    const p1 = await (await req("/agent/poll", { headers: abearer })).json();
    eq(p1.commands.length, 1, "agent gets 1 queued command");
    eq(p1.commands[0], { id: "tv-secondary", on: true, ts: p1.commands[0].ts }, "queued command shape");
    const p2 = await (await req("/agent/poll", { headers: abearer })).json();
    eq(p2.commands.length, 0, "queue cleared after poll");
  }

  // --- QUERY now reflects the optimistic desired state from EXECUTE ---
  {
    const j = await (await ful({ requestId: "4", inputs: [{ intent: "action.devices.QUERY", payload: { devices: [{ id: "tv-secondary" }] } }] })).json();
    eq(j.payload.devices["tv-secondary"].on, true, "QUERY reflects post-EXECUTE state");
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(1); });

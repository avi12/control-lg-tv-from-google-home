#!/usr/bin/env python3
"""
lgtv_local.py - control an LG webOS TV directly on your LAN. No app, no cloud, no deps.

This is exactly what the LG ThinQ app does locally, but reliable:
  power ON  = Wake-on-LAN magic packet (UDP) to the TV's MAC  (works in standby)
  power OFF = webOS SSAP  ssap://system/turnOff  over ws://<tv-ip>:3000
  status    = SSAP power-state read

Runs anywhere on the same Wi-Fi: a PC, or your phone via Termux (`pkg install python`).
Pure standard library — no pip install.

First run does a one-time pairing: the TV shows an "accept" prompt; press OK on the TV.
The returned client-key is saved to reverse/lgtv_key.txt and reused forever after.

It auto-discovers the TV on your LAN (SSDP, then a port-3000 scan), resolves its MAC
from the ARP table, and caches it to reverse/lgtv_device.json — so you never type an
IP or MAC. Run `scan` once while the TV is ON; after that `on/off/status` just work
(WoL uses the cached MAC even when the TV is off and undiscoverable).

Supports MULTIPLE TVs: `scan` finds them all and names them; pick one with --tv.

Usage:
  python lgtv_local.py scan                       # find all TVs, cache name+ip+mac (TVs ON)
  python lgtv_local.py list                        # show cached TVs
  python lgtv_local.py on  --tv "Living Room"      # WoL (works in standby); --tv = index|name|ip
  python lgtv_local.py off --tv 0
  python lgtv_local.py status --tv bedroom
  # if there's only one TV, --tv is optional.
  # overrides: --ip 192.168.1.50  --mac AA:BB:CC:DD:EE:FF
"""
import argparse, base64, json, os, re, socket, ssl, struct, subprocess, sys, secrets, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
KEYSFILE = os.path.join(HERE, "lgtv_keys.json")   # {ip: client-key} — one per TV
DEVFILE = os.path.join(HERE, "lgtv_device.json")  # cached list of discovered TVs


def _load_keys():
    return json.load(open(KEYSFILE)) if os.path.exists(KEYSFILE) else {}


def _save_key(ip, key):
    keys = _load_keys(); keys[ip] = key
    json.dump(keys, open(KEYSFILE, "w"), indent=2)


def _forget_key(ip):
    keys = _load_keys()
    if keys.pop(ip, None) is not None:
        json.dump(keys, open(KEYSFILE, "w"), indent=2)


# ---------- discovery: find the TV's IP + MAC on the LAN ---------------------
# webOS TVs answer SSDP for these search targets (Connect SDK uses the first one).
_SSDP_STS = [
    "urn:lge-com:service:webos-second-screen:1",
    "urn:schemas-upnp-org:device:MediaRenderer:1",
    "urn:dial-multiscreen-org:service:dial:1",
    "ssdp:all",
]


def _local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80)); return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def _ssdp_search(timeout=3):
    """Return {ip: {"location": url|None, "lg": bool}} for SSDP responders."""
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(timeout)
    for st in _SSDP_STS:
        msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
               'MAN: "ssdp:discover"\r\nMX: 2\r\nST: ' + st + "\r\n\r\n")
        try:
            s.sendto(msg.encode(), ("239.255.255.250", 1900))
        except OSError:
            pass
    end = time.time() + timeout
    while time.time() < end:
        try:
            data, addr = s.recvfrom(2048)
        except (socket.timeout, OSError):
            break
        text = data.decode(errors="replace")
        ip = addr[0]
        low = text.lower()
        is_lg = ("webos" in low or "lg electronics" in low or "lge" in low or
                 "second-screen" in low or "lg smart" in low)
        loc = None
        m = re.search(r"(?im)^location:\s*(\S+)", text)
        if m:
            loc = m.group(1)
        cur = found.setdefault(ip, {"location": None, "lg": False})
        cur["lg"] = cur["lg"] or is_lg
        if loc and not cur["location"]:
            cur["location"] = loc
    s.close()
    return found


def _friendly_name(location):
    """Fetch the UPnP description XML and pull <friendlyName> (best-effort)."""
    if not location:
        return None
    try:
        import urllib.request
        xml = urllib.request.urlopen(location, timeout=3).read().decode(errors="replace")
        m = re.search(r"<friendlyName>(.*?)</friendlyName>", xml, re.S)
        return m.group(1).strip() if m else None
    except Exception:
        return None


def _port_open(ip, port=3000, timeout=0.4):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _is_webos(ip, timeout=2.0):
    """True if the host speaks the webOS SSAP websocket. Modern webOS (2022+) only
    serves secure ws on :3001 (TLS, self-signed); older sets also do plain :3000.
    Only does the handshake (HTTP 101) — does NOT register, so no on-screen prompt."""
    try:
        sock = _ws_connect(ip, timeout=timeout)
        sock.close()
        return True
    except Exception:
        return False


def _scan_subnet_for_3000():
    """Fallback: scan the local /24 for webOS TVs (port 3001/3000 + SSAP handshake)."""
    base = ".".join(_local_ip().split(".")[:3])
    hits, lock = [], threading.Lock()
    def probe(n):
        ip = f"{base}.{n}"
        if (_port_open(ip, 3001) or _port_open(ip, 3000)) and _is_webos(ip):
            with lock: hits.append(ip)
    threads = [threading.Thread(target=probe, args=(n,)) for n in range(1, 255)]
    for t in threads: t.start()
    for t in threads: t.join()
    return hits


def _mac_for_ip(ip):
    """Read the TV's MAC from the OS ARP cache (after we've talked to it)."""
    _port_open(ip)  # ensure an ARP entry exists
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["arp", "-a", ip], capture_output=True, text=True, timeout=5).stdout
        else:
            out = subprocess.run(["ip", "neigh", "show", ip], capture_output=True, text=True, timeout=5).stdout
            if not out.strip():
                out = subprocess.run(["arp", "-n", ip], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    m = re.search(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", out)
    return m.group(0).replace("-", ":").lower() if m else None


def discover(verbose=True):
    """Find ALL webOS TVs on the LAN; resolve name+MAC; cache list to DEVFILE.
    Returns list of {name, ip, mac, broadcast}."""
    if verbose: print("searching via SSDP...")
    resp = _ssdp_search()
    cands = {ip: info for ip, info in resp.items()
             if _port_open(ip, 3001) or _port_open(ip, 3000)}  # SSAP port open = a TV
    if not cands:
        if verbose: print("no SSDP hit; scanning the subnet for webOS TVs (:3001/:3000)...")
        cands = {ip: {"location": None, "lg": True} for ip in _scan_subnet_for_3000()}
    if not cands:
        if verbose: print("no webOS TV found. Are the TVs ON and on this same Wi-Fi?")
        return []
    prev = {d["ip"]: d for d in (_load_devices() or [])}   # keep id/name/room/mac across rescans
    devices = []
    for ip in sorted(cands, key=lambda x: tuple(int(p) for p in x.split("."))):
        old = prev.get(ip, {})
        # a user-set name in the cache wins over the SSDP friendlyName
        name = old.get("name") or _friendly_name(cands[ip].get("location")) or f"TV-{ip.split('.')[-1]}"
        mac = _mac_for_ip(ip) or old.get("mac")
        devices.append({"id": old.get("id") or f"tv-{ip.split('.')[-1]}", "name": name,
                        "room": old.get("room"), "ip": ip, "mac": mac,
                        "broadcast": old.get("broadcast", "255.255.255.255")})
    json.dump(devices, open(DEVFILE, "w"), indent=2)
    if verbose:
        print(f"found {len(devices)} TV(s) -> cached to {DEVFILE}:")
        for i, d in enumerate(devices):
            print(f"  [{i}] {d['name']:<22} ip={d['ip']:<15} mac={d['mac'] or '?? (ARP miss; rerun)'}")
    return devices


def _load_devices():
    if not os.path.exists(DEVFILE):
        return None
    data = json.load(open(DEVFILE))
    return data if isinstance(data, list) else [data]   # tolerate old single-device cache


def _select(devices, sel):
    """Pick a device by index, name (substring, case-insensitive), or IP."""
    if sel is None:
        if len(devices) == 1:
            return devices[0]
        names = ", ".join(f"[{i}] {d['name']} ({d['ip']})" for i, d in enumerate(devices))
        sys.exit(f"multiple TVs — pick one with --tv <index|name|ip>:\n  {names}")
    if sel.isdigit() and int(sel) < len(devices):
        return devices[int(sel)]
    for d in devices:                       # exact ip, then name substring
        if d["ip"] == sel:
            return d
    for d in devices:
        if sel.lower() in (d.get("name") or "").lower():
            return d
    sys.exit(f"no TV matches {sel!r}. Known: " +
             ", ".join(f"{d['name']} ({d['ip']})" for d in devices))


def _resolve(sel=None, ip=None, mac=None):
    """Return a device dict for the requested TV (args > cache > discovery)."""
    if ip:                                  # explicit override
        return {"name": ip, "ip": ip, "mac": mac, "broadcast": "255.255.255.255"}
    devices = _load_devices()
    if not devices:
        devices = discover()
    if not devices:
        sys.exit("no TV available")
    d = _select(devices, sel)
    if mac:
        d = {**d, "mac": mac}
    return d


# ---------- Wake-on-LAN (power on) -------------------------------------------
def wake_on_lan(mac, broadcast="255.255.255.255"):
    mac = mac.replace(":", "").replace("-", "").strip()
    if len(mac) != 12:
        sys.exit(f"bad MAC: {mac!r}")
    packet = b"\xff" * 6 + bytes.fromhex(mac) * 16
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for port in (9, 7):                       # standard WoL ports
        s.sendto(packet, (broadcast, port))
        s.sendto(packet, (broadcast, port))   # send twice; cheap, helps reliability
    s.close()
    print(f"WoL magic packet sent to {mac} via {broadcast}:9,7")


# ---------- minimal RFC6455 websocket client (stdlib only) -------------------
def _ws_connect(ip, timeout=8):
    """Connect+upgrade to the webOS SSAP websocket. Tries secure wss://:3001 first
    (modern webOS, self-signed TLS), then plaintext ws://:3000 (older sets)."""
    last = None
    for port, secure in ((3001, True), (3000, False)):
        try:
            raw = socket.create_connection((ip, port), timeout=timeout)
            if secure:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE          # webOS uses a self-signed cert
                sock = ctx.wrap_socket(raw, server_hostname=ip)
            else:
                sock = raw
            key = base64.b64encode(secrets.token_bytes(16)).decode()
            sock.sendall((f"GET / HTTP/1.1\r\nHost: {ip}:{port}\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                          f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
            sock.settimeout(timeout)
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = sock.recv(256)
                if not chunk:
                    raise RuntimeError("closed during handshake")
                resp += chunk
            if b" 101 " not in resp.split(b"\r\n")[0]:
                raise RuntimeError(f"no 101: {resp[:60]!r}")
            return sock
        except Exception as e:
            last = e
            try: raw.close()
            except Exception: pass
    raise RuntimeError(f"ws connect failed ({ip}): {last}")


def _ws_send(sock, text):
    data = text.encode()
    hdr = bytearray([0x81])                    # FIN + text frame
    n = len(data)
    mask = secrets.token_bytes(4)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126); hdr += struct.pack(">H", n)
    else:
        hdr.append(0x80 | 127); hdr += struct.pack(">Q", n)
    hdr += mask
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    sock.sendall(bytes(hdr) + masked)


def _ws_recv(sock):
    """Read one TEXT message, transparently handling control frames: reply to PING,
    skip PONG, raise on CLOSE. webOS interleaves these, and ignoring them caused the
    payload to be a non-JSON control frame (JSONDecodeError)."""
    def rd(n):
        buf = b""
        while len(buf) < n:
            c = sock.recv(n - len(buf))
            if not c:
                raise ConnectionError("ws closed")
            buf += c
        return buf
    while True:
        b0, b1 = rd(2)
        opcode = b0 & 0x0F
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", rd(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", rd(8))[0]
        payload = rd(ln) if ln else b""        # server->client frames are not masked
        if opcode == 0x8:                       # CLOSE
            code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
            reason = payload[2:].decode(errors="replace") if len(payload) > 2 else ""
            detail = " ".join(v for v in (str(code) if code else "", reason) if v)
            raise ConnectionError(f"ws closed by peer{f' ({detail})' if detail else ''}")
        if opcode == 0x9:                       # PING -> PONG (masked, opcode 0xA)
            mask = secrets.token_bytes(4)
            hdr = bytes([0x8A, 0x80 | len(payload)]) + mask
            sock.sendall(hdr + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
            continue
        if opcode in (0xA, 0x0):                # PONG / continuation -> ignore
            continue
        return payload.decode(errors="replace")  # TEXT (0x1)


# Standard webOS registration manifest (permissions incl. power control).
def _register_payload(client_key):
    manifest = {
        "manifestVersion": 1,
        "permissions": [
            "CONTROL_POWER", "CONTROL_DISPLAY", "CONTROL_AUDIO",
            "CONTROL_INPUT_TV", "READ_TV_CURRENT_CHANNEL", "READ_POWER_STATE",
            "READ_CURRENT_CHANNEL", "TEST_SECURE", "CONTROL_INPUT_JOYSTICK",
            "CONTROL_INPUT_MEDIA_RECORDING", "CONTROL_INPUT_MEDIA_PLAYBACK",
            "READ_INSTALLED_APPS", "LAUNCH", "LAUNCH_WEBAPP", "APP_TO_APP",
            "CONTROL_INPUT_TEXT", "CONTROL_MOUSE_AND_KEYBOARD", "READ_UPDATE_INFO",
        ],
    }
    p = {"forcePairing": False, "manifest": manifest, "pairingType": "PROMPT"}
    if client_key:
        p["client-key"] = client_key
    return {"type": "register", "id": "register_0", "payload": p}


def _ssap(ip, uri=None, do_register_only=False, retries=2):
    # webOS throttles bursts of SSAP registrations with close code 1008
    # "Try Again Later (EWS)". Retry GENTLY with a real gap — hammering only deepens
    # the throttle. In normal use (occasional commands) the throttle never trips.
    for attempt in range(retries):
        try:
            return _ssap_once(ip, uri, do_register_only)
        except ConnectionError:
            if attempt == retries - 1:
                raise
            time.sleep(8)
    return None


def _ssap_once(ip, uri=None, do_register_only=False):
    key = _load_keys().get(ip)
    sock = _ws_connect(ip)
    try:
        _ws_send(sock, json.dumps(_register_payload(key)))
        # Wait for "registered" (may be preceded by a "PROMPT" response).
        for _ in range(60):
            msg = json.loads(_ws_recv(sock))
            t = msg.get("type")
            if t == "response" and msg.get("payload", {}).get("pairingType") == "PROMPT":
                print(f"** Accept the pairing prompt ON THE TV ({ip}) screen now... **")
            elif t == "registered":
                new_key = msg["payload"].get("client-key", key)
                if new_key and new_key != key:
                    _save_key(ip, new_key)
                    print(f"paired with {ip}; client-key saved to {KEYSFILE}")
                break
            elif t == "error":
                raise RuntimeError(f"register error: {msg.get('error')}")
        else:
            raise RuntimeError("no 'registered' response (did you accept on the TV?)")
        if do_register_only or not uri:
            return None
        _ws_send(sock, json.dumps({"type": "request", "id": "cmd_1", "uri": uri}))
        # The command is sent above; some (e.g. turnOff) close the socket with no
        # reply — that's success, not an error.
        try:
            return json.loads(_ws_recv(sock))
        except (ConnectionError, ValueError):
            return None
    finally:
        try: sock.close()
        except Exception: pass


def power_off(dev):
    _ssap(dev["ip"], "ssap://system/turnOff")
    print(f"turnOff sent to {dev['name']} ({dev['ip']})")


def screen_off(dev):
    # Instant: blanks the panel immediately; the TV stays on in a low-power state
    # (still reachable, wakes instantly). Subsecond, unlike a full power-off.
    _ssap(dev["ip"], "ssap://com.webos.service.tvpower/power/turnOffScreen")
    print(f"screen off sent to {dev['name']} ({dev['ip']})")


def screen_on(dev):
    _ssap(dev["ip"], "ssap://com.webos.service.tvpower/power/turnOnScreen")
    print(f"screen on sent to {dev['name']} ({dev['ip']})")


def power_on(dev):
    if not dev.get("mac"):
        sys.exit(f"no MAC cached for {dev['name']} ({dev['ip']}) — run `scan` while it's ON, "
                 f"or pass --mac")
    wake_on_lan(dev["mac"], dev.get("broadcast", "255.255.255.255"))
    print(f"  (woke {dev['name']} / {dev['ip']})")


def status(dev):
    r = _ssap(dev["ip"], "ssap://com.webos.service.tvpower/power/getPowerState")
    print(f"{dev['name']} ({dev['ip']}): " + (json.dumps(r.get('payload', r)) if r else "(no response)"))


def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("cmd", choices=["scan", "on", "off", "screenoff", "screenon", "status", "pair", "list", "find"])
    ap.add_argument("--tv", help="which TV: index, name (substring), or IP")
    ap.add_argument("--ip", help="override: target this IP directly")
    ap.add_argument("--mac", help="override: use this MAC for WoL")
    a = ap.parse_args()
    if a.cmd == "find":
        print(__doc__); return
    if a.cmd == "scan":
        discover(); return
    if a.cmd == "list":
        for i, d in enumerate(_load_devices() or []):
            print(f"  [{i}] {d['name']:<22} ip={d['ip']:<15} mac={d.get('mac') or '?'}")
        return
    dev = _resolve(a.tv, a.ip, a.mac)
    if a.cmd == "on":
        power_on(dev)
    elif a.cmd == "off":
        power_off(dev)
    elif a.cmd == "screenoff":
        screen_off(dev)
    elif a.cmd == "screenon":
        screen_on(dev)
    elif a.cmd == "status":
        status(dev)
    elif a.cmd == "pair":
        _forget_key(dev["ip"])
        _ssap(dev["ip"], do_register_only=True)


if __name__ == "__main__":
    main()

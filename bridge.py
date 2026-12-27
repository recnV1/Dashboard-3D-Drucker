"""Bruecke: liest Bambu-Drucker im LAN und startet Drucke. Start: python bridge.py"""
import ftplib, io, json, re, ssl, time, zipfile
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import paho.mqtt.client as mqtt

HERE = Path(__file__).parent
CFG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
PRINTERS = {p["serial"]: p for p in CFG["printers"]}
DATA = {s: {} for s in PRINTERS}
SEEN, START, CACHE = {}, {}, {}
CLIENTS, UPLOADS = {}, {}
LOCAL = ("localhost:8765", "127.0.0.1:8765")

TLS = ssl.create_default_context()      # Drucker nutzt ein selbstsigniertes Zertifikat
TLS.check_hostname = False
TLS.verify_mode = ssl.CERT_NONE

def on_connect(c, serial, *_):
    c.subscribe(f"device/{serial}/report")
    c.publish(f"device/{serial}/request", json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))

def merge(old, new):
    """Teilupdates zusammenfuehren, auch die AMS-Listen (nach id)."""
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(old.get(k), dict):
            merge(old[k], v)
        elif k in ("ams", "tray") and isinstance(v, list) and isinstance(old.get(k), list):
            known = {e.get("id"): e for e in old[k]}
            for e in v:
                if e.get("id") in known and set(e) != {"id"}:
                    merge(known[e.get("id")], e)
                else:
                    known[e.get("id")] = e      # neues oder geleertes Fach
            old[k] = list(known.values())
        else:
            old[k] = v

def loaded(d):
    ams = d.get("ams") or {}
    now = int(ams.get("tray_now", 255))
    if now == 255:
        return None
    if now == 254:
        tray, slot = d.get("vt_tray") or {}, "Externe Spule"
    else:
        unit, pos = divmod(now, 4)
        tray = next((t for a in ams.get("ams", []) if int(a["id"]) == unit
                     for t in a.get("tray", []) if int(t["id"]) == pos), {})
        slot = f"AMS {unit + 1}, Fach {pos + 1}"
    color = (tray.get("tray_color") or "")[:6]
    return dict(slot=slot, type=tray.get("tray_type") or "unbekannt",
                name=tray.get("tray_sub_brands") or "", color="#" + color if color else "")

def delete(serial):
    u, s = UPLOADS[serial], status()[serial]
    if s["state"] in ("PREPARE", "RUNNING", "PAUSE") and s["job"] == u["name"].removesuffix(".gcode.3mf"):
        raise ValueError("Die Datei wird gerade gedruckt")
    f = ftps(PRINTERS[serial])
    try:
        f.delete("/" + u["name"])
    finally:
        f.close()
    del UPLOADS[serial]
    CACHE.clear()

def on_message(c, serial, msg):
    d = DATA[serial]
    merge(d, json.loads(msg.payload).get("print", {}))   # A1/P1 senden nur Aenderungen
    SEEN[serial] = time.time()
    state = d.get("gcode_state")
    if state in ("RUNNING", "PAUSE", "PREPARE"):
        if serial not in START:
            start = int(d.get("gcode_start_time") or 0)
            START[serial] = start or time.time()
    else:
        START.pop(serial, None)

def status():
    out = {}
    for s, d in DATA.items():
        errors = [f"{h.get('attr', 0):08X}_{h.get('code', 0):08X}" for h in d.get("hms", [])]
        if d.get("print_error"):
            errors.insert(0, f"{d['print_error']:08X}")
        out[s] = dict(nozzle=d.get("nozzle_temper"), nozzle_target=d.get("nozzle_target_temper"),
            bed=d.get("bed_temper"), bed_target=d.get("bed_target_temper"),
            filament=loaded(d), online=time.time() - SEEN.get(s, 0) < 120, state=d.get("gcode_state"),
            job=d.get("subtask_name"), file=d.get("gcode_file"), percent=d.get("mc_percent"),
            remaining=d.get("mc_remaining_time"), layer=d.get("layer_num"), layers=d.get("total_layer_num"),
            elapsed=time.time() - START[s] if s in START else None,
            error="Fehlercode " + ", ".join(errors) if errors else "")
    return out

class FTPS(ftplib.FTP_TLS):
    """Implizites FTPS (Port 990) mit wiederverwendeter TLS-Sitzung."""
    @property
    def sock(self): return self._s
    @sock.setter
    def sock(self, v):
        self._s = v if v is None or isinstance(v, ssl.SSLSocket) else self.context.wrap_socket(v)
    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        return self.context.wrap_socket(conn, session=self.sock.session), size

def ftps(p):
    f = FTPS(context=TLS)
    f.connect(p["ip"], 990, timeout=20)
    f.login("bblp", p["access_code"])
    f.prot_p()
    f.voidcmd("TYPE I")
    return f

def upload(serial, name, data):
    z = zipfile.ZipFile(io.BytesIO(data))
    plates = [m.group(1) for n in z.namelist() if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))]
    if not plates:
        raise ValueError("Datei ist nicht gesliced")
    res = parse(z, plates[0])
    f = ftps(PRINTERS[serial])
    try:
        conn = f.transfercmd("STOR /" + name)
        conn.sendall(data)
        conn.close()
        f.voidresp()
    finally:
        f.close()
    CACHE.clear()
    UPLOADS[serial] = dict(name=name, plate=plates[0], filaments=res["filaments"])
    return res

def start(serial, slot):
    u, s = UPLOADS[serial], status()[serial]
    if not s["online"] or s["state"] not in ("IDLE", "FINISH", "FAILED"):
        raise ValueError("Drucker ist nicht frei oder offline")
    mapping = []
    if slot >= 0:
        if len(u["filaments"]) != 1:
            raise ValueError("Mehrfarbdrucke bitte in Bambu Studio starten")
        mapping = [-1] * (u["filaments"][0]["id"] - 1) + [slot]
    cmd = dict(sequence_id="0", command="project_file", param=f"Metadata/plate_{u['plate']}.gcode",
        url="ftp:///" + u["name"], subtask_name=u["name"].removesuffix(".gcode.3mf"),
        use_ams=slot >= 0, ams_mapping=mapping, bed_leveling=True, flow_cali=False,
        vibration_cali=True, layer_inspect=False, timelapse=False,
        project_id="0", profile_id="0", task_id="0", subtask_id="0")
    CLIENTS[serial].publish(f"device/{serial}/request", json.dumps({"print": cmd}))

def download(p, names):
    f = ftps(p)
    try:
        for path in (d + n for n in names for d in ("/cache/", "/")):
            try:
                conn = f.transfercmd("RETR " + path)
            except ftplib.error_perm:
                continue
            buf = io.BytesIO()
            while chunk := conn.recv(65536):
                buf.write(chunk)
            conn.close()
            f.voidresp()
            return buf
        raise FileNotFoundError("Druckdatei nicht auf dem Speicher gefunden")
    finally:
        f.close()

def segments(gcode):
    """Aussenwaende als Linien [x1,y1,x2,y2,z]; Boegen werden vereinfacht."""
    x = y = z = 0.0
    wall, out = False, []
    for line in gcode.splitlines():
        if line.startswith(("; FEATURE:", ";TYPE:")):
            wall = "outer wall" in line.lower()
        elif line.startswith(("G0 ", "G1 ", "G2 ", "G3 ")):
            v = {k: float(n) for k, n in re.findall(r"([XYZE])(-?\d*\.?\d+)", line.split(";")[0])}
            nx, ny, z = v.get("X", x), v.get("Y", y), v.get("Z", z)
            if wall and v.get("E", 0) > 0 and (nx, ny) != (x, y):
                out.append([x, y, nx, ny, z])
            x, y = nx, ny
    heights = sorted({s[4] for s in out})
    keep = set(heights[::max(1, len(out) // 8000)])     # ganze Schichten auslassen
    return [s for s in out if s[4] in keep]

def model(serial):
    d, p = DATA[serial], PRINTERS[serial]
    job, file = d.get("subtask_name") or "", d.get("gcode_file") or ""
    if (serial, job, file) not in CACHE:
        base = file.split("/")[-1]
        names = [job + ".gcode.3mf", job + ".3mf"] + ([base] if base.endswith(".3mf") else [])
        z = zipfile.ZipFile(download(p, names))
        m = re.search(r"plate_(\d+)", file)
        CACHE[(serial, job, file)] = parse(z, m.group(1) if m else "1")
    return CACHE[(serial, job, file)]

def parse(z, n):
    res = {"segments": segments(z.read(f"Metadata/plate_{n}.gcode").decode("utf-8", "ignore")),
           "filaments": [], "seconds": None}
    for plate in ET.fromstring(z.read("Metadata/slice_info.config")).findall("plate"):
        meta = {e.get("key"): e.get("value") for e in plate.findall("metadata")}
        if meta.get("index", n) == n:
            res["seconds"] = int(meta.get("prediction", 0)) or None
            res["filaments"] = [{"id": int(e.get("id", 1)), "type": e.get("type"),
                                 "grams": float(e.get("used_g", 0))} for e in plate.findall("filament")]
    return res

class Web(BaseHTTPRequestHandler):
    def send(self, body, kind="application/json", code=200):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        if self.headers.get("Origin") == CFG.get("origin"):
            self.send_header("Access-Control-Allow-Origin", CFG["origin"])
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Filename")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self): self.send(b"")

    def do_POST(self):
        # Nur das eigene Dashboard darf hochladen und drucken
        allowed = [CFG.get("origin")] + ["http://" + h for h in LOCAL]
        if self.headers.get("Host") not in LOCAL or self.headers.get("Origin") not in allowed:
            return self.send(b"", code=403)
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            serial = q["serial"][0]
            size = int(self.headers.get("Content-Length", 0))
            if size > 200_000_000:
                raise ValueError("Datei ist zu gross")
            body = self.rfile.read(size)
            if url.path == "/upload":
                name = re.sub(r"[^A-Za-z0-9._-]", "_", q["name"][0])
                if not name.endswith(".gcode.3mf"):
                    raise ValueError("Nur .gcode.3mf-Dateien")
                res = upload(serial, name, body)
            elif url.path == "/print":
                start(serial, int(q["slot"][0]))
                res = {}
            elif url.path == "/delete":
                delete(serial)
                res = {}
            else:
                return self.send(b"", code=404)
        except Exception as e:
            res = {"error": str(e)}
        self.send(json.dumps(res).encode())

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/status":
            self.send(json.dumps(status()).encode())
        elif url.path == "/model":
            try:
                res = model(parse_qs(url.query)["serial"][0])
            except Exception as e:
                res = {"error": f"Vorschau nicht verfügbar: {e}"}
            self.send(json.dumps(res).encode())
        elif url.path == "/":
            self.send((HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        else:
            self.send(b"", code=404)

    def log_message(self, *a): pass

for serial, p in PRINTERS.items():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, userdata=serial)
    client.username_pw_set("bblp", p["access_code"])
    client.tls_set_context(TLS)
    client.on_connect, client.on_message = on_connect, on_message
    client.connect_async(p["ip"], 8883)
    client.loop_start()
    CLIENTS[serial] = client

print("Dashboard: http://localhost:8765")
ThreadingHTTPServer(("127.0.0.1", 8765), Web).serve_forever()

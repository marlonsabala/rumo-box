"""The starter of the Rumo box. It knows nothing about Rumo: the paired Mac sends the program, and this keeps it running.

Port 8766 is only for the Mac: pairing, sending the program, and asking how it goes. The program itself answers on 8765.
"""
import base64, hashlib, hmac, ipaddress, json, os, re, secrets, shutil, signal, socket, subprocess, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA = os.environ.get("BOX_DATA", "/data")
PORT = int(os.environ.get("BOX_PORT", "8766"))
PAIR, APP, NEW, OLD, STATE = (os.path.join(DATA, n) for n in ("box.json", "app", "app.new", "app.old", "rumo"))
NAME = re.compile(r"(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+\.[a-z]{1,6}$")
OPEN = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "100.64.0.0/10")]      # this device, and Tailscale
lock = threading.RLock()


def write(path, raw):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".part", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    os.replace(path + ".part", path)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def allowed(ip):
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
        a = getattr(a, "ipv4_mapped", None) or a
        return any(a.version == n.version and a in n for n in OPEN)
    except ValueError:
        return False


class Box:
    def __init__(self):
        os.umask(0o077)
        if read(os.path.join(DATA, "options.json")).get("forget_mac"):
            for p in (PAIR,):
                if os.path.exists(p):
                    os.remove(p)
        self.pair, self.child, self.tries, self.began, self.stop = read(PAIR), None, 0, 0, False
        self.new_code()

    def new_code(self):
        self.code, self.tries = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(8)), 0
        if not self.pair.get("token"):
            print("\n  Rumo's code: %s-%s\n  Type it in Rumo on your Mac: Settings, Always on.\n" % (self.code[:4], self.code[4:]))

    def claim(self, given):
        with lock:
            if self.pair.get("token"):
                return 409, {"error": "This box is already paired with a Mac."}
            if not hmac.compare_digest(re.sub(r"[^A-Z0-9]", "", str(given).upper()).encode(), self.code.encode()):
                self.tries += 1
                if self.tries >= 5:
                    self.new_code()
                return 403, {"error": "That isn’t the code in the box’s log."}
            self.pair = {"token": secrets.token_urlsafe(32)}
            write(PAIR, json.dumps(self.pair).encode())
            print("Paired with a Mac.")
            return 200, dict(self.pair)

    def put(self, body):
        """One file of the program, or of what Rumo already knew when it moved here."""
        name, where = str(body.get("name") or ""), {"app": NEW, "data": STATE}.get(body.get("dir"))
        if not where or not NAME.match(name):
            return 400, {"error": "Bad name."}
        if body.get("first") and where == NEW:
            shutil.rmtree(NEW, ignore_errors=True)
        path, raw = os.path.join(where, name), base64.b64decode(body.get("b64") or "")
        if body.get("more"):      # big files come in pieces
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            with open(path, "ab") as f:
                f.write(raw)
        else:
            write(path, raw)
        return 200, {"ok": True}

    def start(self, body):
        with lock:
            if body.get("hash"):
                if not os.path.exists(os.path.join(NEW, "hub", "hub.py")):
                    return 400, {"error": "The program didn’t arrive whole."}
                self.kill()
                shutil.rmtree(OLD, ignore_errors=True)
                if os.path.isdir(APP):
                    os.rename(APP, OLD)
                os.rename(NEW, APP)
                self.pair["app"] = str(body["hash"])[:80]
                write(PAIR, json.dumps(self.pair).encode())
            else:
                self.kill()
            self.run()
        return 200, {"ok": True}

    def ring(self, body, post=None):
        """A notification on Marlon's iPhone, through the Home Assistant app. This is all that Rumo can ask of Home Assistant."""
        key = os.environ.get("SUPERVISOR_TOKEN")
        if not key:
            return 200, {"error": "Home Assistant isn’t here."}

        try:      # the name isn't always known on the host's network; the address is fixed
            host = socket.gethostbyname("supervisor")
        except OSError:
            host = "172.30.32.2"

        def ask(path, data=None):
            r = urllib.request.Request("http://%s/core/api/" % host + path, data=None if data is None else json.dumps(data).encode(), headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            with urllib.request.urlopen(r, timeout=8) as f:
                return json.loads(f.read() or b"null")
        ask = post or ask
        try:
            names = [n for d in ask("services") if d.get("domain") == "notify" for n in d.get("services", {}) if n.startswith("mobile_app_") and "marlon" in n.lower() and "mac" not in n.lower()]
            if not names:
                return 200, {"error": "The Home Assistant app isn’t on your iPhone yet, or may not notify."}
            for n in names[:3]:
                ask("services/notify/" + n, {"title": str(body.get("title") or "Rumo")[:80], "message": str(body.get("body") or "")[:300], "data": {"push": {"interruption-level": "time-sensitive"}, "url": "rumo://now"}})
            return 200, {"ok": True}
        except (OSError, ValueError) as e:
            return 200, {"error": "Home Assistant didn’t take it: " + str(e)[:80]}

    def halt(self):
        with lock:
            self.kill()
        return 200, {"ok": True}

    def run(self):
        if not self.pair.get("token") or not os.path.exists(os.path.join(APP, "hub", "hub.py")) or self.child and self.child.poll() is None:
            return
        home = os.path.join(DATA, "home")
        os.makedirs(home, mode=0o700, exist_ok=True)
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": home, "RUMO_BOX": "1", "RUMO_DATA": STATE, "RUMO_CODE": os.path.join(APP, "web"), "TZ": "Europe/London", "LANG": "C.UTF-8", **{k: v for k, v in os.environ.items() if k == "RUMO_PORT"}}
        self.child = subprocess.Popen([sys.executable, "-I", "-B", "-u", os.path.join(APP, "hub", "hub.py")], stdin=subprocess.PIPE, env=env)
        keys = read(os.path.join(STATE, "keys.json"))
        self.child.stdin.write(json.dumps(dict(keys, boxToken=self.pair["token"])).encode() + b"\n")
        self.child.stdin.flush()
        self.began = time.time()
        print("Rumo is running.")

    def kill(self):
        c, self.child = self.child, None
        if c and c.poll() is None:
            c.terminate()
            try:
                c.wait(10)
            except subprocess.TimeoutExpired:
                c.kill()
                c.wait(10)

    def watch(self):
        """Starts Rumo again if it stops. An update that keeps falling over is taken back."""
        falls = 0
        while not self.stop:
            time.sleep(2)
            with lock:
                if self.child and self.child.poll() is not None:
                    falls = falls + 1 if time.time() - self.began < 60 else 1
                    print("Rumo stopped (%s)." % self.child.returncode)
                    self.child = None
                    if falls >= 3 and os.path.isdir(OLD):
                        shutil.rmtree(APP, ignore_errors=True)
                        os.rename(OLD, APP)
                        self.pair["app"], falls = "taken back", 0
                        write(PAIR, json.dumps(self.pair).encode())
                        print("The last update didn't work, so the one before is back.")
                    wait = min(60, 5 * falls)
                else:
                    continue
            time.sleep(wait)
            with lock:
                self.run()

    def state(self):
        return 200, {"ok": True, "app": self.pair.get("app"), "running": bool(self.child and self.child.poll() is None), "since": int(self.began)}


def handler(box):
    class H(BaseHTTPRequestHandler):
        server_version, sys_version, timeout = "RumoBox", "", 60

        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if not allowed(self.client_address[0]):
                return self.close_connection
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 12_000_000:
                    return self.reply(413, {"error": "Too large."})
                if self.path == "/hello":
                    return self.reply(200, {"rumoBox": 1, "paired": bool(box.pair.get("token"))})
                if self.path == "/claim":
                    return self.reply(*box.claim(json.loads(self.rfile.read(min(n, 1000)) or b"{}").get("code")))
                given, token = (self.headers.get("Authorization") or "").replace("Bearer ", "", 1), box.pair.get("token")
                if not token or not hmac.compare_digest(given.encode(), token.encode()):
                    return self.reply(401, {"error": "Not paired."})
                body = json.loads(self.rfile.read(n) or b"{}")
                todo = {"/put": lambda: box.put(body), "/start": lambda: box.start(body), "/halt": box.halt, "/ring": lambda: box.ring(body), "/state": box.state}.get(self.path)
                return self.reply(*todo()) if todo else self.reply(404, {"error": "Not found."})
            except (ValueError, TypeError, AttributeError):
                return self.reply(400, {"error": "Bad request."})
    return H


def main():
    box = Box()

    def leave(*_):
        box.stop = True
        box.kill()
        os._exit(0)
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    with lock:
        box.run()
    threading.Thread(target=box.watch, daemon=True).start()
    s = ThreadingHTTPServer(("0.0.0.0", PORT), handler(box))
    s.daemon_threads = True
    s.serve_forever()


if __name__ == "__main__":
    main()

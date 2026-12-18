"""Cage Timer - a lock countdown for OBS that reacts to Chaturbate tips.

Needs only Python 3.9 or newer. Double-click to start and keep the window open.
  Control panel:       http://127.0.0.1:8777/
  OBS browser source:  http://127.0.0.1:8777/overlay
Everything stays on this computer (cage_timer_data.json, next to this file).
Never share that json file: it contains your Chaturbate token.
"""
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

PORT = 8777
API_HOST = "eventsapi.chaturbate.com"
DATA = Path(__file__).resolve().with_name("cage_timer_data.json")
HOUR = 3600

DEFAULTS = {
    "locked": False, "start": 0, "unlock": 0, "max_days": 14, "lock_no": "",
    "rules": [[25, 2], [35, -2], [100, 12], [140, -12], [50, "dice"]],
    "api_url": "", "next_url": "", "seen": [], "log": [], "undo": [], "log_id": 0,
}


class Timer:
    def __init__(self, path=DATA):
        self.path = Path(path)
        self.mutex = threading.RLock()
        self.status = "Not connected"
        self.generation = 0
        self.s = json.loads(json.dumps(DEFAULTS))
        if self.path.exists():
            self.s.update(json.loads(self.path.read_text("utf-8")))

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s, indent=1), "utf-8")
        os.replace(tmp, self.path)

    def add_log(self, text):
        self.s["log_id"] += 1
        self.s["log"] = (self.s["log"] + [
            {"id": self.s["log_id"], "t": time.time(), "text": text}])[-50:]

    def lock(self, days, max_days, lock_no):
        with self.mutex:
            now = time.time()
            max_days = min(max(float(max_days), 0.05), 60)
            days = min(max(float(days), 0.01), max_days)
            self.s.update(locked=True, start=now, unlock=now + days * 86400,
                          max_days=max_days, lock_no=str(lock_no)[:30], undo=[])
            self.add_log("Locked for %g days" % days)
            self.save()

    def unlock(self):
        with self.mutex:
            self.s.update(locked=False, undo=[])
            self.add_log("Unlocked")
            self.save()

    def change(self, hours, who):
        """Move the unlock time, never before now or past the maximum."""
        with self.mutex:
            if not self.s["locked"]:
                return
            now = time.time()
            old = self.s["unlock"]
            cap = self.s["start"] + self.s["max_days"] * 86400
            new = max(now, min(max(old, now) + hours * HOUR, max(cap, now)))
            self.s["undo"] = (self.s["undo"] + [new - max(old, now)])[-20:]
            self.s["unlock"] = new
            note = ""
            if hours > 0 and new >= cap:
                note = " (maximum reached)"
            elif hours < 0 and new <= now:
                note = " (time's up!)"
            self.add_log("%s: %+gh%s" % (who, hours, note))
            self.save()

    def undo(self):
        with self.mutex:
            if self.s["locked"] and self.s["undo"]:
                self.s["unlock"] -= self.s["undo"].pop()
                self.add_log("Last change undone")
                self.save()

    def tip(self, tokens, who):
        with self.mutex:
            for amount, action in self.s["rules"]:
                if amount == tokens:
                    break
            else:
                return
            if not self.s["locked"]:
                self.add_log("%s tipped %d, but no lock is running" % (who, tokens))
                self.save()
            elif action == "dice":
                self.dice(who)
            else:
                self.change(action, who)

    def dice(self, who):
        roll = random.SystemRandom().randint(1, 6)
        self.change(roll if roll % 2 else -roll, "%s rolled %d" % (who, roll))

    def set_rules(self, rules):
        clean, used = [], set()
        for amount, action in rules:
            amount = int(amount)
            if amount < 1 or amount in used:
                raise ValueError("Each tip amount must be a different number")
            used.add(amount)
            if action != "dice":
                action = float(action)
                if not -720 <= action <= 720:
                    raise ValueError("Hours must be between -720 and 720")
            clean.append([amount, action])
        with self.mutex:
            self.s["rules"] = clean
            self.save()

    # ---- Chaturbate ----
    def connect(self, url):
        url = url.strip()
        if url and not good_url(url):
            raise ValueError("That is not an Events API link. It should start with "
                             "https://%s/events/" % API_HOST)
        with self.mutex:
            self.s.update(api_url=url, next_url="")
            self.generation += 1
            self.status = "Connecting..." if url else "Not connected"
            self.save()

    def handle(self, data):
        with self.mutex:
            for event in data.get("events", []):
                eid = str(event.get("id", ""))
                if eid and eid in self.s["seen"]:
                    continue
                if eid:
                    self.s["seen"] = (self.s["seen"] + [eid])[-500:]
                if event.get("method") == "tip":
                    obj = event.get("object") or {}
                    tip = obj.get("tip") or {}
                    who = (obj.get("user") or {}).get("username")
                    if tip.get("isAnon") or not who:
                        who = "Anonymous"
                    self.tip(int(tip.get("tokens", 0)), who)
            nxt = data.get("nextUrl") or ""
            self.s["next_url"] = nxt if good_url(nxt) else ""
            self.save()

    def poll_forever(self):
        wait = 2
        while True:
            with self.mutex:
                gen = self.generation
                url = self.s["next_url"] or self.s["api_url"]
            if not url:
                time.sleep(1)
                continue
            status, pause = "Connected", 0.3
            data = None
            try:
                data = fetch(url)
                wait = 2
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404):
                    status = "Link refused (%d). Make a new one." % e.code
                    pause = 30
                else:
                    status, pause = "Chaturbate error %d, retrying" % e.code, wait
                    wait = min(wait * 2, 60)
                with self.mutex:
                    if gen == self.generation:
                        self.s["next_url"] = ""
            except Exception:
                status, pause = "No connection, retrying", wait
                wait = min(wait * 2, 60)
            with self.mutex:
                if gen != self.generation:
                    continue
                if data is not None:
                    try:
                        self.handle(data)
                    except Exception as e:
                        status = "Could not read an event (%s)" % type(e).__name__
                        pause = 5
                self.status = status
            end = time.time() + pause
            while time.time() < end and gen == self.generation:
                time.sleep(0.2)

    def public(self):
        with self.mutex:
            s = self.s
            return {k: s[k] for k in ("locked", "start", "unlock", "max_days",
                                      "lock_no", "rules")} | {
                "now": time.time(), "log": s["log"][-12:],
                "status": self.status, "has_url": bool(s["api_url"]),
                "can_undo": bool(s["undo"])}


def good_url(url):
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.netloc == API_HOST
                and p.path.startswith("/events/") and len(p.path) > 10)
    except ValueError:
        return False


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "cage-timer/1.0"})
    with urllib.request.urlopen(req, timeout=100) as r:
        return json.loads(r.read().decode("utf-8"))


OVERLAY = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Overlay</title><style>
body{margin:0;background:transparent;font-family:"Segoe UI",system-ui,sans-serif;color:#fff}
#box{display:inline-block;margin:10px;padding:16px 26px;border-radius:18px;
background:rgba(28,10,32,.82);border:2px solid #ff5fa8}
#label{font-size:22px;font-weight:600;color:#ffb3d4}
#clock{font-size:60px;font-weight:700;line-height:1.15;font-variant-numeric:tabular-nums;white-space:nowrap}
#news{font-size:24px;min-height:32px;color:#ffe08a;max-width:560px;overflow:hidden;
white-space:nowrap;text-overflow:ellipsis}
</style></head><body><div id="box"><div id="label"></div><div id="clock"></div>
<div id="news"></div></div><script>
let s=null,skew=0,last=null,queue=[],busy=false;const $=i=>document.getElementById(i);
function fmt(x){x=Math.max(0,Math.ceil(x));const p=n=>String(n).padStart(2,'0');
return Math.floor(x/86400)+'d '+p(Math.floor(x/3600)%24)+':'+p(Math.floor(x/60)%60)+':'+p(x%60)}
function draw(){if(!s)return;const left=s.unlock-(Date.now()/1000+skew);
$('label').textContent=s.locked?'LOCKED'+(s.lock_no?'  #'+s.lock_no:''):'CAGE';
$('clock').textContent=!s.locked?'Unlocked':left>0?fmt(left):"Time's up!"}
function news(){if(busy||!queue.length)return;busy=true;$('news').textContent=queue.shift();
setTimeout(()=>{$('news').textContent='';busy=false;news()},5000)}
async function load(){try{s=await(await fetch('/state')).json();skew=s.now-Date.now()/1000;
const top=s.log.length?s.log[s.log.length-1].id:0;
if(last!==null)s.log.filter(l=>l.id>last).forEach(l=>queue.push(l.text));last=top;news();draw()}catch(e){}}
setInterval(draw,250);setInterval(load,1000);load();
</script></body></html>"""

PANEL = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Cage Timer</title><style>
*{box-sizing:border-box}body{margin:0;background:#1b1620;color:#f4edf6;font:16px/1.45 "Segoe UI",system-ui,sans-serif}
main{max-width:620px;margin:auto;padding:16px}section{border-top:1px solid #453a4d;padding:16px 0}
h2{font-size:17px;margin:0 0 10px}#clock{font-size:46px;font-weight:700;font-variant-numeric:tabular-nums}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin:8px 0}
button{font:inherit;padding:9px 14px;border-radius:8px;border:1px solid #67566f;background:#352b3c;color:#fff;cursor:pointer}
button:hover{background:#463950}button.main{background:#c22a70;border-color:#c22a70}button:disabled{opacity:.45}
button:focus-visible,input:focus-visible{outline:3px solid #ffb3d4}
label{font-size:14px;color:#cfc1d6}input{display:block;font:inherit;padding:8px;border-radius:8px;border:1px solid #67566f;background:#120e16;color:#fff;width:110px}
input.wide{width:100%}label.wide{flex:1 1 260px}#msg{color:#ffd27a;min-height:24px}ul{list-style:none;padding:0;margin:0}
li{padding:3px 0;overflow-wrap:anywhere}small,.dim{color:#b9a9c1}
</style></head><body><main>
<div id="clock">...</div><div id="until" class="dim"></div><div>Tips: <b id="status"></b></div><div id="msg" role="status"></div>
<section><h2>Change time by hand</h2><div class="row">
<button data-h="2">+2h</button><button data-h="-2">-2h</button><button data-h="12">+12h</button><button data-h="-12">-12h</button>
<button id="dice">Roll die</button><button id="undo">Undo last</button></div></section>
<section><h2>Lock</h2><div class="row">
<label>Days<input id="days" type="number" step="any" value="3"></label>
<label>Maximum days<input id="max" type="number" step="any" value="14"></label>
<label>Lock number<input id="no"></label></div>
<div class="row"><button class="main" id="lock">Start lock</button><button id="unlock">Unlock now</button></div></section>
<section><h2>Recent changes</h2><ul id="log"></ul></section>
<section><h2>Connect to tips</h2><div class="row"><label class="wide">Events API link (keep it private)
<input id="url" class="wide" type="password" autocomplete="off" placeholder="https://eventsapi.chaturbate.com/events/..."></label>
<button id="connect">Connect</button><button id="disconnect">Disconnect</button></div></section>
<section><h2>Tip rules</h2><small>Exact amounts only. Hours can be negative. Type "dice" for a die roll.</small>
<div id="rules"></div><div class="row"><button id="addrule">Add rule</button><button id="saverules">Save rules</button></div></section>
</main><script>
let s=null,skew=0,drawn=false;const $=i=>document.getElementById(i);
function fmt(x){x=Math.max(0,Math.ceil(x));const p=n=>String(n).padStart(2,'0');
return Math.floor(x/86400)+'d '+p(Math.floor(x/3600)%24)+':'+p(Math.floor(x/60)%60)+':'+p(x%60)}
function draw(){if(!s)return;const left=s.unlock-(Date.now()/1000+skew);
$('clock').textContent=!s.locked?'Unlocked':left>0?fmt(left):"Time's up!";
$('until').textContent=s.locked?'Unlocks '+new Date(s.unlock*1000).toLocaleString()+', latest possible '+new Date((s.start+s.max_days*86400)*1000).toLocaleString():'No lock running'}
function rule(a='',h=''){const r=document.createElement('div');r.className='row';
[['Tokens',a],['Hours',h]].forEach(([n,v])=>{const l=document.createElement('label'),i=document.createElement('input');l.textContent=n;i.value=v;l.append(i);r.append(l)});
const b=document.createElement('button');b.textContent='Remove';b.onclick=()=>r.remove();r.append(b);$('rules').append(r)}
async function load(){try{s=await(await fetch('/state')).json();skew=s.now-Date.now()/1000;$('status').textContent=s.status;
$('undo').disabled=!s.can_undo;$('dice').disabled=!s.locked;document.querySelectorAll('[data-h]').forEach(b=>b.disabled=!s.locked);
$('unlock').disabled=!s.locked;$('log').replaceChildren(...s.log.slice().reverse().map(l=>{const e=document.createElement('li');
e.textContent=new Date(l.t*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})+'  '+l.text;return e}));
if(!drawn){drawn=true;s.rules.forEach(r=>rule(...r))}draw()}catch(e){$('status').textContent='Timer program is closed'}}
async function send(o,ok=''){try{const r=await fetch('/do',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(o)});
const j=await r.json();$('msg').textContent=j.error||ok;await load();return !j.error}catch(e){$('msg').textContent='Timer program is closed'}}
document.querySelectorAll('[data-h]').forEach(b=>b.onclick=()=>send({do:'change',hours:+b.dataset.h}));
$('dice').onclick=()=>send({do:'dice'});$('undo').onclick=()=>send({do:'undo'});
$('lock').onclick=()=>{if(s&&s.locked&&!confirm('Replace the lock that is running now?'))return;
send({do:'lock',days:$('days').value,max:$('max').value,no:$('no').value},'Lock started')};
$('unlock').onclick=()=>{if(confirm('End this lock?'))send({do:'unlock'})};
$('connect').onclick=async()=>{if(!$('url').value.trim()){$('msg').textContent='Paste your Events API link first';return}
if(await send({do:'connect',url:$('url').value},'Link saved'))$('url').value=''};
$('disconnect').onclick=()=>send({do:'connect',url:''},'Disconnected');
$('addrule').onclick=()=>rule();$('saverules').onclick=()=>send({do:'rules',rules:[...$('rules').children].map(r=>[...r.querySelectorAll('input')].map(i=>i.value.trim().toLowerCase()))},'Rules saved');
setInterval(draw,250);setInterval(load,1000);load();
</script></body></html>"""


def make_handler(timer, port):
    hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body, kind="application/json"):
            body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            origin = self.headers.get("Origin")
            return (self.headers.get("Host") in hosts and
                    (origin is None or urlsplit(origin).netloc in hosts))

        def do_GET(self):
            if not self.allowed():
                return self.reply(403, "{}")
            path = urlsplit(self.path).path
            if path == "/":
                self.reply(200, PANEL, "text/html")
            elif path == "/overlay":
                self.reply(200, OVERLAY, "text/html")
            elif path == "/state":
                self.reply(200, json.dumps(timer.public()))
            else:
                self.reply(404, "{}")

        def do_POST(self):
            if (not self.allowed() or self.path != "/do" or
                    self.headers.get("Content-Type") != "application/json"):
                return self.reply(403, '{"error":"Not allowed"}')
            try:
                d = json.loads(self.rfile.read(min(int(self.headers["Content-Length"]), 20000)))
                what = d["do"]
                if what == "change":
                    timer.change(float(d["hours"]), "By hand")
                elif what == "dice":
                    timer.dice("By hand,")
                elif what == "undo":
                    timer.undo()
                elif what == "lock":
                    timer.lock(d["days"], d["max"], d["no"])
                elif what == "unlock":
                    timer.unlock()
                elif what == "connect":
                    timer.connect(d["url"])
                elif what == "rules":
                    timer.set_rules(d["rules"])
                self.reply(200, "{}")
            except (ValueError, KeyError, TypeError) as e:
                text = str(e)
                if "convert" in text or "invalid literal" in text or isinstance(e, KeyError):
                    text = "Please fill in numbers only"
                self.reply(400, json.dumps({"error": text}))

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"


def main():
    address = "http://127.0.0.1:%d/" % PORT
    try:
        timer = Timer()
        server = Server(("127.0.0.1", PORT), make_handler(timer, PORT))
    except OSError:
        print("Cage Timer already seems to be running:", address)
        webbrowser.open(address)
        input("Press Enter to close this window.")
        return
    except ValueError:
        input("cage_timer_data.json is damaged. Rename it and start again. Press Enter to close.")
        return
    threading.Thread(target=timer.poll_forever, daemon=True).start()
    print("Cage Timer is running. Keep this window open while you stream.")
    print("Control panel:     ", address)
    print("OBS browser source:", address + "overlay")
    webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
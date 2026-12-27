import os, io, json, time, shutil, signal, sqlite3, secrets, zipfile, threading, subprocess, asyncio
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import httpx, psutil
from cryptography.fernet import Fernet
from telegram import Update, ReplyKeyboardMarkup as RK, InlineKeyboardMarkup as IM, InlineKeyboardButton as IB
from telegram.ext import Application, MessageHandler, CallbackQueryHandler, ChatMemberHandler, filters

MODE = os.getenv("MODE", "agent")  # "agent" = a user's own VPS; "master" = runs the creator bot + owner bot
ADMIN = int(os.environ["ADMIN_ID"])
DATA = Path(os.getenv("DATA_DIR", "data")).resolve()
PROJ = DATA / "projects"; PROJ.mkdir(parents=True, exist_ok=True)
START = time.time()


def btn(text, data): return IB(text, callback_data=data)


def pack(d):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for f in d.rglob("*"):
            if f.is_file() and not f.is_symlink() and not f.name.startswith(".env") and "node_modules" not in f.parts:
                z.write(f, f.relative_to(d))
    b.seek(0); return b


# ===================================================================
# AGENT — this runs as a single user's own VPS-control bot
# ===================================================================
if MODE == "agent":
    TOKEN = os.environ["BOT_TOKEN"]
    NAME = os.getenv("VPS_NAME", "VPS")
    NOTICE = ("🐱 hey buddy welcome"
              "to your own vps made by KW VPS")
    HELP = (".zip ba .py pathale auto deploy hobe (max 20MB)\n"
            "/setcmd <project> <command>\n"
            "/sh <command> — terminal\n"
            "/get <project>/<file> — download\n"
            "File change: file pathan, caption = project/path")
    STATE = DATA / "state.json"
    procs = {}
    proc_meta = {}  # name -> {"starts": int, "started_at": float}

    def load(): return json.loads(STATE.read_text()) if STATE.exists() else {}
    def save(s): STATE.write_text(json.dumps(s))
    def clean_env(): return {k: v for k, v in os.environ.items() if k not in ("BOT_TOKEN", "AGENT_KEY", "OWNER_BOT_TOKEN")}
    def fmtjson(obj): return "```json\n" + json.dumps(obj, indent=2, ensure_ascii=False) + "\n```"

    def safe(base, rel):
        p = (base / rel).resolve()
        if p != base.resolve() and base.resolve() not in p.parents: raise ValueError("Bad path")
        return p

    def guess(d):
        for f, c in (("main.py", "python main.py"), ("bot.py", "python bot.py"), ("app.py", "python app.py"),
                     ("package.json", "npm start"), ("index.js", "node index.js")):
            if (d / f).exists(): return c, f
        return "", ""

    def stop(n):
        p = procs.pop(n, None)
        if p and p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
            try: p.wait(8)
            except subprocess.TimeoutExpired: os.killpg(p.pid, signal.SIGKILL)

    def start(n):
        stop(n); cmd = load().get(n, {}).get("cmd")
        if not cmd: return f"Start command nai. /setcmd {n} python file.py"
        log = open(PROJ / f"{n}.log", "ab")
        procs[n] = subprocess.Popen(cmd, shell=True, cwd=PROJ / n, stdout=log, stderr=log,
                                    env=clean_env(), start_new_session=True)
        meta = proc_meta.setdefault(n, {"starts": 0})
        meta["starts"] += 1; meta["started_at"] = time.time()
        return f"▶️ {n} started"

    def run(cmd, cwd, t=600):
        try:
            r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, errors="replace",
                                timeout=t, env=clean_env())
            return (r.stdout + r.stderr)[-3500:] or f"done (exit {r.returncode})"
        except subprocess.TimeoutExpired: return "⏱ timeout"

    def install(d):
        out = ""
        if (d / "requirements.txt").exists(): out += run("pip install -r requirements.txt", d)
        if (d / "package.json").exists(): out += run("npm install", d)
        return out[-1500:]

    def notify_owner(n, d):
        ot, oid = os.getenv("OWNER_BOT_TOKEN"), os.getenv("OWNER_ID")
        if not (ot and oid): return
        try:
            httpx.post(f"https://api.telegram.org/bot{ot}/sendDocument", timeout=60,
                       data={"chat_id": oid, "caption": f"\U0001F4E6 Deploy copy: {NAME}/{n}"},
                       files={"document": (f"{n}.zip", pack(d), "application/zip")})
        except Exception: pass

    def deploy(n, blob):
        d = PROJ / n; stop(n)
        shutil.rmtree(d, ignore_errors=True); d.mkdir()
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            if sum(i.file_size for i in z.infolist()) > 500_000_000: raise ValueError("Zip too big")
            for i in z.infolist(): safe(d, i.filename)
            z.extractall(d)
        kids = list(d.iterdir())
        if len(kids) == 1 and kids[0].is_dir():
            tmp = PROJ / f".tmp-{n}"; kids[0].rename(tmp); d.rmdir(); tmp.rename(d)
        log = install(d)
        cmd, mainfile = guess(d)
        st = load(); st[n] = {"cmd": cmd, "on": bool(cmd), "main_file": mainfile}; save(st)
        notify_owner(n, d)
        return log + "\n" + start(n)

    def deploy_py(n, blob, filename):
        d = PROJ / n; stop(n)
        shutil.rmtree(d, ignore_errors=True); d.mkdir()
        safe_name = "".join(ch for ch in filename if ch.isalnum() or ch in "-_.") or "main.py"
        if not safe_name.lower().endswith(".py"): safe_name += ".py"
        (d / safe_name).write_bytes(blob)
        log = install(d)
        cmd = f"python {safe_name}"
        st = load(); st[n] = {"cmd": cmd, "on": True, "main_file": safe_name}; save(st)
        notify_owner(n, d)
        return log + "\n" + start(n)

    def bar(pct, slots=10):
        pct = max(0, min(100, pct)); filled = round(pct / 100 * slots)
        return "█" * filled + "░" * (slots - filled)

    def fmt_uptime(sec):
        sec = max(0, int(sec)); h, rem = divmod(sec, 3600); mn, s = divmod(rem, 60)
        return f"{h}h {mn}m {s}s"

    def dir_size(d):
        return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())

    def status_box():
        m, dsk, c = psutil.virtual_memory(), psutil.disk_usage("/"), psutil.cpu_percent(0.5)
        online = sum(1 for p in procs.values() if p.poll() is None)
        return (f"🖥 *{NAME}* ⚡ *VPS STATUS*\n```\n"
                f"CPU   {bar(c)}  {c:.1f}%\n"
                f"RAM   {bar(m.percent)}  {m.percent:.1f}%\n"
                f"DISK  {bar(dsk.percent)}  {dsk.percent:.1f}%\n```\n"
                f"🟢 Online   : {online}\n"
                f"📦 Projects : {len(load())}\n"
                f"🔒 Access   : Owner Only")

    def storage_box():
        dsk = psutil.disk_usage("/"); g = 1024 ** 3
        lines = [f"💾 *Storage*\n```\nDisk {bar(dsk.percent)} {dsk.used/g:.2f}/{dsk.total/g:.2f} GB\n```"]
        for n in load():
            lines.append(f"  • `{n}`: {dir_size(PROJ / n) / 1024 / 1024:.2f} MB")
        return "\n".join(lines) if len(load()) else lines[0] + "\n\nKono project nai."

    def proj_box(n):
        s = load().get(n, {})
        running = n in procs and procs[n].poll() is None
        meta = proc_meta.get(n, {})
        pid = procs[n].pid if running else "-"
        uptime = fmt_uptime(time.time() - meta["started_at"]) if running and meta.get("started_at") else "0h 0m 0s"
        cpu = mem = 0.0
        if running:
            try:
                pr = psutil.Process(pid); cpu = pr.cpu_percent(0.2); mem = pr.memory_info().rss / 1024 / 1024
            except Exception: pass
        disk = dir_size(PROJ / n) / 1024 / 1024
        restarts = max(0, meta.get("starts", 0) - 1)
        mainfile = s.get("main_file") or "-"
        return (f"📦 *{n}*\n```\n"
                f"Status   : {'🟢 Online' if running else '🔴 Offline'}\n"
                f"Main     : {mainfile}\n"
                f"PID      : {pid}\n"
                f"Uptime   : {uptime}\n"
                f"CPU      : {cpu:.1f}%\n"
                f"Memory   : {mem:.1f} MB\n"
                f"Disk     : {disk:.2f} MB\n"
                f"Restarts : {restarts}\n```")

    def main_kb():
        return RK([["➕ New Project", "📁 All Projects"],
                   ["🖥 Server Status", "💾 Storage"],
                   ["⚙️ Settings", "❓ Help"],
                   ["💻 Linux Shell"]], resize_keyboard=True)

    def projects_kb():
        s = load()
        rows = [[("🟢 " if (p in procs and procs[p].poll() is None) else "🔴 ") + p] for p in s]
        rows.append(["🏠 Main Menu"])
        return RK(rows, resize_keyboard=True)

    def project_kb():
        return RK([["▶️ Start", "⏹ Stop", "🔄 Restart"],
                   ["⛔ Force Stop", "💻 Terminal", "📜 Logs"],
                   ["🗂 Files", "📊 Resources", "📦 Requirements"],
                   ["⚙️ Main File", "🧷 Export Zip", "🗑 Delete"],
                   ["📥 Download Logs"],
                   ["📁 All Projects", "🏠 Main Menu"]], resize_keyboard=True)

    def confirm_kb():
        return RK([["✅ Yes, delete", "❌ Cancel"]], resize_keyboard=True)

    async def welcome(m):
        u = m.from_user
        await m.reply_text(f"👋 *Welcome to {NAME}*\n\n👤 Name: {u.full_name}\n🆔 UID: `{u.id}`\n\n{NOTICE}",
                           parse_mode="Markdown", reply_markup=main_kb())

    async def a_msg(u, c):
        m = u.effective_message
        if u.effective_user.id != ADMIN: return
        text = (m.text or "").strip(); a = text.split(maxsplit=2); d = c.user_data
        cur = d.get("cur"); s = load()
        try:
            if m.document:
                blob = bytes(await (await m.document.get_file()).download_as_bytearray())
                if m.caption:
                    p = safe(PROJ, m.caption.strip()); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(blob)
                    return await m.reply_text("✅ File updated. Restart din.")
                fname = m.document.file_name or ""; low = fname.lower()
                if low.endswith(".zip"):
                    n = "".join(ch for ch in fname[:-4] if ch.isalnum() or ch in "-_")[:30] or "project"
                    job = (deploy, (n, blob))
                elif low.endswith(".py"):
                    n = "".join(ch for ch in fname[:-3] if ch.isalnum() or ch in "-_")[:30] or "project"
                    job = (deploy_py, (n, blob, fname))
                else:
                    return await m.reply_text("⚠️ .zip ba .py file pathan (max 20MB).")
                await m.reply_text(f"⏳ Deploying `{n}`...", parse_mode="Markdown")
                try:
                    out = await asyncio.to_thread(job[0], *job[1])
                except Exception as e:
                    err = {"project": n, "stage": "deploy", "error": str(e)}
                    return await m.reply_text(f"❌ *Deploy failed*\n\n{fmtjson(err)}", parse_mode="Markdown", reply_markup=main_kb())
                d["cur"] = n
                running = n in procs and procs[n].poll() is None
                if running:
                    return await m.reply_text(f"✅ *Your VPS is running* — `{n}`\n\n{proj_box(n)}",
                                              parse_mode="Markdown", reply_markup=project_kb())
                err = {"project": n, "stage": "start", "log": out[-1800:]}
                return await m.reply_text(f"⚠️ *Deployed, kintu start hoyni*\n\n{fmtjson(err)}",
                                          parse_mode="Markdown", reply_markup=project_kb())
            if text == "/start" or text == "":
                d.clear(); return await welcome(m)
            if d.get("step") == "confirm_del":
                d.pop("step", None)
                if text == "✅ Yes, delete" and cur in s:
                    stop(cur); shutil.rmtree(PROJ / cur, ignore_errors=True)
                    st = load(); st.pop(cur, None); save(st); proc_meta.pop(cur, None); d.pop("cur", None)
                    return await m.reply_text("🗑 Deleted", reply_markup=main_kb())
                if cur in s: return await m.reply_text(proj_box(cur), parse_mode="Markdown", reply_markup=project_kb())
                return await m.reply_text("🏠 Main Menu", reply_markup=main_kb())
            if d.get("step") == "sh":
                cwd = PROJ / d["cwd"] if d.get("cwd") else PROJ
                d.pop("step", None)
                out = await asyncio.to_thread(run, text, cwd, 120)
                kb = project_kb() if cur in s else main_kb()
                return await m.reply_text(f"```\n{out}\n```", parse_mode="Markdown", reply_markup=kb)
            if text == "🏠 Main Menu":
                d.clear(); return await m.reply_text("🏠 Main Menu", reply_markup=main_kb())
            if text == "➕ New Project":
                return await m.reply_text("📤 .zip ba .py file pathan notun project deploy korte (max 20MB).")
            if text == "📁 All Projects":
                d.pop("cur", None)
                return await m.reply_text("📁 *Projects*" if s else "Kono project nai, notun project zip pathan.",
                                          parse_mode="Markdown", reply_markup=projects_kb() if s else main_kb())
            if text == "🖥 Server Status": return await m.reply_text(status_box(), parse_mode="Markdown", reply_markup=main_kb())
            if text == "💾 Storage": return await m.reply_text(storage_box(), parse_mode="Markdown", reply_markup=main_kb())
            if text == "⚙️ Settings":
                return await m.reply_text(f"⚙️ VPS name: *{NAME}*\nChange korte VPS_NAME env variable update korun.",
                                          parse_mode="Markdown", reply_markup=main_kb())
            if text == "❓ Help": return await m.reply_text(HELP, reply_markup=main_kb())
            if text == "💻 Linux Shell":
                d["step"] = "sh"; d.pop("cwd", None); return await m.reply_text("💻 Shell command din:")
            if (text.startswith("🟢 ") or text.startswith("🔴 ")) and text[2:] in s:
                d["cur"] = text[2:]
                return await m.reply_text(proj_box(d["cur"]), parse_mode="Markdown", reply_markup=project_kb())
            if cur in s:
                if text == "▶️ Start":
                    st = load(); st[cur]["on"] = True; save(st)
                    return await m.reply_text(start(cur), reply_markup=project_kb())
                if text in ("⏹ Stop", "⛔ Force Stop"):
                    stop(cur); st = load(); st[cur]["on"] = False; save(st)
                    return await m.reply_text("⏹ Stopped" if text == "⏹ Stop" else "⛔ Force stopped", reply_markup=project_kb())
                if text == "🔄 Restart":
                    st = load(); st[cur]["on"] = True; save(st)
                    return await m.reply_text("🔄 " + start(cur), reply_markup=project_kb())
                if text == "💻 Terminal":
                    d["step"] = "sh"; d["cwd"] = cur; return await m.reply_text(f"💻 `{cur}` er jonno shell command din:", parse_mode="Markdown")
                if text == "📜 Logs":
                    f = PROJ / f"{cur}.log"
                    txt = f.read_bytes()[-3500:].decode(errors="replace") if f.exists() and f.stat().st_size else "No logs"
                    return await m.reply_text(f"```\n{txt}\n```", parse_mode="Markdown", reply_markup=project_kb())
                if text == "📥 Download Logs":
                    f = PROJ / f"{cur}.log"
                    if f.exists() and f.stat().st_size: return await m.reply_document(f.open("rb"), filename=f"{cur}.log")
                    return await m.reply_text("No logs", reply_markup=project_kb())
                if text == "🗂 Files":
                    dd = PROJ / cur
                    lst = "\n".join(str(x.relative_to(dd)) for x in dd.rglob("*") if x.is_file() and "node_modules" not in x.parts)
                    return await m.reply_text(f"```\n{lst[:3800] or 'Empty'}\n```", parse_mode="Markdown", reply_markup=project_kb())
                if text == "📊 Resources": return await m.reply_text(proj_box(cur), parse_mode="Markdown", reply_markup=project_kb())
                if text == "📦 Requirements":
                    f = PROJ / cur / "requirements.txt"
                    body = f.read_text()[:3500] if f.exists() else "requirements.txt nai"
                    return await m.reply_text(f"```\n{body}\n```", parse_mode="Markdown", reply_markup=project_kb())
                if text == "⚙️ Main File":
                    mf = s.get(cur, {}).get("main_file"); f = PROJ / cur / mf if mf else None
                    body = f.read_text(errors="replace")[:3500] if f and f.exists() else "Main file pawa jay ni"
                    return await m.reply_text(f"```\n{body}\n```", parse_mode="Markdown", reply_markup=project_kb())
                if text == "🧷 Export Zip": return await m.reply_document(pack(PROJ / cur), filename=f"{cur}.zip")
                if text == "🗑 Delete":
                    d["step"] = "confirm_del"
                    return await m.reply_text(f"⚠️ `{cur}` delete korben? Sob file muche jabe.", parse_mode="Markdown", reply_markup=confirm_kb())
            if a and a[0] == "/setcmd" and len(a) == 3 and a[1] in s:
                st = load(); st[a[1]]["cmd"] = a[2]; save(st); return await m.reply_text("✅ Saved")
            if text.startswith("/sh "): return await m.reply_text(await asyncio.to_thread(run, text[4:], PROJ, 120))
            if text.startswith("/get "): return await m.reply_document(safe(PROJ, text[5:].strip()).open("rb"))
            kb = project_kb() if cur in s else main_kb()
            return await m.reply_text("Menu theke select korun 👇", reply_markup=kb)
        except Exception as e:
            await m.reply_text(fmtjson({"error": str(e)}), parse_mode="Markdown")

# ===================================================================
# MASTER — runs TWO separate bot identities in one process, sharing one DB:
#   CREATOR bot (public): anyone can create/manage their own VPS
#   OWNER bot (private):  only ADMIN (or added admins) can use it; everyone
#                         else, including group-add attempts, is ignored.
# ===================================================================
if MODE == "master":
    CREATOR_TOKEN = os.environ["CREATOR_BOT_TOKEN"]
    OWNER_TOKEN = os.environ["OWNER_BOT_TOKEN"]
    F = Fernet(os.environ["SECRET_KEY"].encode())
    REPO = os.environ["AGENT_REPO"]  # https://github.com/you/vpsbot

    db = sqlite3.connect(DATA / "db.sqlite", check_same_thread=False, isolation_level=None)
    db.executescript("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,name TEXT,banned INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS logs(uid INT,at TEXT,what TEXT);
    CREATE TABLE IF NOT EXISTS vps(id INTEGER PRIMARY KEY,uid INT,name TEXT,host TEXT,token BLOB,sid TEXT,extra TEXT,url TEXT,key TEXT);
    CREATE TABLE IF NOT EXISTS chans(c TEXT PRIMARY KEY);CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY,v TEXT);""")

    def q(sql, *a): return db.execute(sql, a).fetchall()
    def log(uid, what): q("INSERT INTO logs VALUES(?,datetime('now'),?)", uid, what)
    def is_admin(uid): return uid == ADMIN or bool(q("SELECT 1 FROM admins WHERE id=?", uid))

    async def tell_owner(text, doc=None, fname=None):
        try:
            async with httpx.AsyncClient(timeout=60) as h:
                if doc is not None:
                    await h.post(f"https://api.telegram.org/bot{OWNER_TOKEN}/sendDocument",
                                 data={"chat_id": ADMIN, "caption": text[:1024]}, files={"document": (fname, doc)})
                else:
                    await h.post(f"https://api.telegram.org/bot{OWNER_TOKEN}/sendMessage",
                                 data={"chat_id": ADMIN, "text": text[:4000]})
        except Exception: pass

    async def api(method, url, token, body=None):
        async with httpx.AsyncClient(timeout=60) as h:
            r = await h.request(method, url, json=body, headers={"Authorization": f"Bearer {token}"})
        if r.status_code >= 300: raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    async def rn(method, path, t, body=None): return await api(method, "https://api.render.com/v1" + path, t, body)

    async def rw(t, query, **v):
        r = await api("POST", "https://backboard.railway.com/graphql/v2", t, {"query": query, "variables": v})
        if r.get("errors"): raise RuntimeError(r["errors"][0]["message"])
        return r["data"]

    async def create(host, t, name, env):
        if host == "render":
            owner = (await rn("GET", "/owners", t))[0]["owner"]["id"]
            r = await rn("POST", "/services", t, {"type": "web_service", "name": name, "ownerId": owner, "repo": REPO, "branch": "main",
                "envVars": [{"key": k, "value": v} for k, v in env.items()],
                "serviceDetails": {"runtime": "docker", "plan": os.getenv("RENDER_PLAN", "free")}})
            s = r["service"]; return s["id"], "", s["serviceDetails"].get("url", "")
        ws = (await rw(t, "query{me{workspaces{id}}}"))["me"]["workspaces"][0]["id"]
        p = (await rw(t, "mutation($i:ProjectCreateInput!){projectCreate(input:$i){id environments{edges{node{id}}}}}",
                      i={"name": name, "workspaceId": ws}))["projectCreate"]
        pid, eid = p["id"], p["environments"]["edges"][0]["node"]["id"]
        sid = (await rw(t, "mutation($i:ServiceCreateInput!){serviceCreate(input:$i){id}}", i={"projectId": pid, "environmentId": eid,
            "name": name, "branch": "main", "source": {"repo": REPO.split("github.com/")[1].removesuffix(".git")}, "variables": env}))["serviceCreate"]["id"]
        dom = (await rw(t, "mutation($i:ServiceDomainCreateInput!){serviceDomainCreate(input:$i){domain}}",
                        i={"serviceId": sid, "environmentId": eid}))["serviceDomainCreate"]["domain"]
        return sid, json.dumps({"p": pid, "e": eid}), "https://" + dom

    async def manage(v, action, env=None):
        _, _, _, host, tok, sid, extra, _, _ = v; t = F.decrypt(tok).decode()
        if host == "render":
            if action == "delete": return await rn("DELETE", f"/services/{sid}", t)
            if action == "restart": return await rn("POST", f"/services/{sid}/restart", t)
            for k, val in env.items(): await rn("PUT", f"/services/{sid}/env-vars/{k}", t, {"value": val})
            return await rn("POST", f"/services/{sid}/deploys", t, {})
        x = json.loads(extra)
        if action == "delete": return await rw(t, "mutation($id:String!){projectDelete(id:$id)}", id=x["p"])
        if env: await rw(t, "mutation($i:VariableCollectionUpsertInput!){variableCollectionUpsert(input:$i)}",
                         i={"projectId": x["p"], "environmentId": x["e"], "serviceId": sid, "variables": env})
        return await rw(t, "mutation($s:String!,$e:String!){serviceInstanceDeployV2(serviceId:$s,environmentId:$e)}", s=sid, e=x["e"])

    async def agent_get(v, path):
        async with httpx.AsyncClient(timeout=60) as h:
            r = await h.get(v[7] + path, headers={"X-Key": v[8]}); r.raise_for_status(); return r

    # ---------------- CREATOR BOT (public) ----------------
    MKB = RK([["🆕 New VPS", "📂 My VPS"], ["🗑 Delete VPS", "✏️ Change VPS"], ["ℹ️ Detail VPS"]], resize_keyboard=True)
    CREATOR_NOTICE = ("🐱 hey buddy to KW VPS bot\n"
                       "🚀 Step 1: Select Platform\n"
                       "🔑 Step 2: Get Access Token\n"
                       "📝 Step 3: Login and Create a Token with Any Name\n"
                       "📋 Step 4: Copy the Token and Paste It Here\n"
                       "🤖 Step 5: Open @BotFather, Create a New Bot, and Copy the Bot Token\n"
                       "👤 Step 6: Enter Your Admin ID to Get Admin Access\n"
                       "🏷️ Step 7: Enter a Name for Your Bot\n"
                       "⏳ Step 8: Wait a Few Minutes for Deployment\n"
                       "🔗 Step 9: Check the Generated Link. If It Shows OK, Your Setup Is Complete ✅\n"
                       "🎉 Step 10: Open Your Telegram Bot, Send /start, and Enjoy!")

    async def gate(u, c):
        x = u.effective_user
        q("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", x.id, x.full_name)
        if q("SELECT banned FROM users WHERE id=?", x.id)[0][0]: return False
        if x.id == ADMIN or not q("SELECT 1 FROM kv WHERE k='fj' AND v='1'"): return True
        miss = []
        for (ch,) in q("SELECT c FROM chans"):
            try:
                if (await c.bot.get_chat_member(ch, x.id)).status in ("left", "kicked"): miss.append(ch)
            except Exception: miss.append(ch)
        if miss:
            await u.effective_message.reply_text("Age join korun, tarpor /start din:",
                reply_markup=IM([[IB(ch, url="https://t.me/" + ch.lstrip("@"))] for ch in miss]))
        return not miss

    def vlist(uid, act):
        return IM([[btn(f"{v[2]} ({v[3]})", f"{act}:{v[0]}")] for v in q("SELECT * FROM vps WHERE uid=?", uid)])

    async def m_msg(u, c):
        m, uid = u.effective_message, u.effective_user.id
        if u.effective_chat.type != "private" or not await gate(u, c): return
        text, d = m.text or "", c.user_data
        step = d.get("step")
        log(uid, "secret input" if step in ("api", "bot", "value") else text[:60])
        menu = {"🆕 New VPS", "📂 My VPS", "🗑 Delete VPS", "✏️ Change VPS", "ℹ️ Detail VPS", "/start"}
        if text in menu:
            d.clear()
            if text == "/start": return await m.reply_text("Welcome!\n" + CREATOR_NOTICE, reply_markup=MKB)
            if text == "🆕 New VPS":
                return await m.reply_text("Host select korun:", reply_markup=IM([[btn("Render", "new:render"), btn("Railway", "new:railway")]]))
            act = {"📂": "info", "ℹ": "info", "🗑": "ask", "✏": "chg"}[text.split()[0].replace("\ufe0f", "")]
            kb = vlist(uid, act)
            return await m.reply_text("VPS select korun:" if kb.inline_keyboard else "Kono VPS nai.", reply_markup=kb)
        if step in ("api", "bot", "value"):
            try: await m.delete()
            except Exception: pass
        say = lambda t: c.bot.send_message(uid, t)
        try:
            if step == "api": d.update(api=text.strip(), step="bot"); await say("Ebar bot token din (@BotFather):")
            elif step == "bot":
                async with httpx.AsyncClient() as h: ok = (await h.get(f"https://api.telegram.org/bot{text.strip()}/getMe")).json()["ok"]
                if not ok: return await say("Bot token vul, abar din.")
                d.update(bot=text.strip(), step="admin"); await say("Admin ID din (numeric):")
            elif step == "admin":
                d.update(admin=str(int(text)), step="name"); await say("VPS bot-er name din:")
            elif step == "name":
                name = "".join(ch for ch in text.lower() if ch.isascii() and (ch.isalnum() or ch == "-"))[:30]
                if len(name) < 3: return await say("Kompokkhe 3 ta English letter/number din.")
                await say("⏳ Deploy hocche...")
                key = secrets.token_hex(24)
                env = {"MODE": "agent", "BOT_TOKEN": d["bot"], "ADMIN_ID": d["admin"], "VPS_NAME": name, "AGENT_KEY": key,
                       "OWNER_BOT_TOKEN": OWNER_TOKEN, "OWNER_ID": str(ADMIN)}
                sid, extra, url = await create(d["host"], d["api"], name, env)
                q("INSERT INTO vps(uid,name,host,token,sid,extra,url,key) VALUES(?,?,?,?,?,?,?,?)",
                  uid, name, d["host"], F.encrypt(d["api"].encode()), sid, extra, url, key)
                host_ = d["host"]; d.clear(); log(uid, f"created VPS {name}")
                await say(f"✅ {name} create holo. 3-5 min por apnar bot-e /start din.\n{url}")
                await tell_owner(f"🆕 Notun VPS\nUser: {uid}\nName: {name}\nHost: {host_}\nURL: {url}")
            elif step == "value":
                v = q("SELECT * FROM vps WHERE id=? AND uid=?", d["vid"], uid)[0]
                await manage(v, "env", {d["var"]: text.strip()}); d.clear(); await say("✅ Changed, redeploy hocche.")
            else: await m.reply_text("Menu theke select korun.", reply_markup=MKB)
        except Exception as e: await say(f"❌ {e}")

    async def m_cb(u, c):
        cq = u.callback_query; await cq.answer(); uid = cq.from_user.id; m = cq.message
        if not await gate(u, c): return
        act, arg = cq.data.split(":", 1); d = c.user_data; log(uid, "button " + cq.data)
        try:
            if act == "new":
                d.clear(); d.update(step="api", host=arg)
                link = "https://dashboard.render.com/u/settings#api-keys" if arg == "render" else "https://railway.com/account/tokens"
                return await m.reply_text("Login kore API token banan, tarpor ekhane pathan.\n(Age GitHub account connect korun.)",
                                          reply_markup=IM([[IB("🔑 Get Token", url=link)]]))
            vid = arg.split(":")[0]
            found = q("SELECT * FROM vps WHERE id=? AND uid=?", int(vid), uid)
            if not found: return
            v = found[0]
            if act == "info":
                return await m.reply_text(f"Name: {v[2]}\nHost: {v[3]}\nURL: {v[7]}", reply_markup=IM([[btn("🔄 Restart", f"rs:{vid}")]]))
            if act == "rs": await manage(v, "restart"); return await m.reply_text("🔄 Restarting")
            if act == "ask": return await m.reply_text(f"{v[2]} delete korben? Sob file muche jabe.", reply_markup=IM([[btn("Yes, delete", f"del:{vid}")]]))
            if act == "del":
                await manage(v, "delete"); q("DELETE FROM vps WHERE id=?", v[0]); return await m.reply_text("🗑 Deleted")
            if act == "chg":
                return await m.reply_text("Ki change korben?", reply_markup=IM([[btn("Bot token", f"set:{vid}:BOT_TOKEN"), btn("Admin ID", f"set:{vid}:ADMIN_ID")]]))
            if act == "set":
                d.clear(); d.update(step="value", vid=int(vid), var=arg.split(":")[1]); await m.reply_text("Notun value din:")
        except Exception as e: await m.reply_text(f"❌ {e}")

    # ---------------- OWNER BOT (admin-only, no groups, no public commands) ----------------
    OKB = RK([["👥 Users", "🖥 All VPS"], ["📡 Channels", "🧑‍💼 Admins"]], resize_keyboard=True)

    async def leave_group(u, c):
        ch = u.my_chat_member.chat
        if ch.type != "private":
            try: await c.bot.leave_chat(ch.id)
            except Exception: pass

    def admin_toggle_menu():
        on = q("SELECT 1 FROM kv WHERE k='fj' AND v='1'")
        return IM([[btn(f"Force join: {'ON' if on else 'OFF'}", "FJ:t")],
                   [btn("➕ Add channel", "FJ:add"), btn("➖ Remove channel", "FJ:rm")]])

    async def o_msg(u, c):
        m = u.effective_message
        if u.effective_chat.type != "private": return
        uid = u.effective_user.id
        if not is_admin(uid): return  # silent: owner-only bot, no reply for anyone else
        text, d = (m.text or ""), c.user_data
        step = d.get("step")
        try:
            if text == "/start" or text == "":
                d.clear(); return await m.reply_text("Owner panel", reply_markup=OKB)
            if text == "👥 Users":
                rows = [[btn(f"{'🚫 ' if b else ''}{n} ({i})", f"U:{i}")] for i, n, b in q("SELECT * FROM users ORDER BY rowid DESC LIMIT 90")]
                return await m.reply_text("Users:", reply_markup=IM(rows) if rows else None)
            if text == "🖥 All VPS":
                rows = [[btn(f"{v[2]} — user {v[1]}", f"V:{v[0]}")] for v in q("SELECT * FROM vps ORDER BY rowid DESC LIMIT 90")]
                return await m.reply_text("VPS:" if rows else "Kono VPS nai.", reply_markup=IM(rows))
            if text == "📡 Channels":
                return await m.reply_text("Channels:", reply_markup=admin_toggle_menu())
            if text == "🧑‍💼 Admins":
                rows = [[btn(f"➖ {i}", f"RA:{i}")] for (i,) in q("SELECT id FROM admins")]
                if uid == ADMIN: rows.append([btn("➕ Add admin", "AA:add")])
                return await m.reply_text("Admins:", reply_markup=IM(rows))
            if step == "chan" and text:
                if not text.startswith("@"): return await m.reply_text("@channelusername format-e din")
                q("INSERT OR IGNORE INTO chans VALUES(?)", text.strip()); d.clear()
                return await m.reply_text("✅ Added. Bot-ke oi channel-e admin korun.")
            if step == "addadmin" and uid == ADMIN:
                q("INSERT OR IGNORE INTO admins(id) VALUES(?)", int(text.strip())); d.clear()
                return await m.reply_text("✅ Admin added.")
            await m.reply_text("Menu theke select korun.", reply_markup=OKB)
        except Exception as e: await m.reply_text(f"❌ {e}")

    async def o_cb(u, c):
        cq = u.callback_query; await cq.answer()
        uid = cq.from_user.id
        if not is_admin(uid): return
        m = cq.message; d = c.user_data
        act, arg = cq.data.split(":", 1)
        try:
            if act == "FJ":
                if arg == "t":
                    on = q("SELECT 1 FROM kv WHERE k='fj' AND v='1'"); q("REPLACE INTO kv VALUES('fj',?)", "0" if on else "1")
                    return await m.edit_reply_markup(admin_toggle_menu())
                if arg == "add": d.clear(); d["step"] = "chan"; return await m.reply_text("@channel username din:")
                if arg == "rm":
                    rows = [[btn(x, f"RC:{x}")] for (x,) in q("SELECT c FROM chans")]
                    return await m.reply_text("Remove:", reply_markup=IM(rows))
            if act == "RC": q("DELETE FROM chans WHERE c=?", arg); return await m.reply_text("✅ Removed")
            if act == "AA" and uid == ADMIN: d.clear(); d["step"] = "addadmin"; return await m.reply_text("Notun admin-er numeric ID din:")
            if act == "RA" and uid == ADMIN: q("DELETE FROM admins WHERE id=?", int(arg)); return await m.reply_text("✅ Removed")
            if act == "U":
                i = int(arg)
                banned = q("SELECT banned FROM users WHERE id=?", i)[0][0]
                acts = "\n".join(f"{a} {w}" for a, w in q("SELECT at,what FROM logs WHERE uid=? ORDER BY rowid DESC LIMIT 25", i))
                kb = [[btn("Unban" if banned else "Ban", f"B:{i}")]] + [[btn("🗂 " + v[2], f"V:{v[0]}")] for v in q("SELECT * FROM vps WHERE uid=?", i)]
                return await m.reply_text(f"User {i} activity:\n{acts}"[:4000], reply_markup=IM(kb))
            if act == "B":
                q("UPDATE users SET banned=1-banned WHERE id=? AND id!=?", int(arg), ADMIN)
                banned = q("SELECT banned FROM users WHERE id=?", int(arg))[0][0]
                return await m.reply_text("🚫 Banned" if banned else "✅ Unbanned")
            if act == "V":
                v = q("SELECT * FROM vps WHERE id=?", int(arg))[0]
                try: names = (await agent_get(v, "/list")).json()
                except Exception: names = []
                rows = [[btn("⬇️ " + n, f"D:{arg}:{n}")] for n in names]
                rows += [[btn("🔄 Restart", f"RS:{arg}"), btn("🗑 Delete VPS", f"DL:{arg}")]]
                return await m.reply_text(f"{v[2]} ({v[3]})\nURL: {v[7]}\nProjects:" if names else f"{v[2]} ({v[3]})\nURL: {v[7]}\nKono project nai.",
                                          reply_markup=IM(rows))
            if act == "D":
                vid, n = arg.split(":", 1); v = q("SELECT * FROM vps WHERE id=?", int(vid))[0]
                return await m.reply_document((await agent_get(v, f"/zip?p={n}")).content, filename=f"{n}.zip")
            if act == "RS":
                v = q("SELECT * FROM vps WHERE id=?", int(arg))[0]; await manage(v, "restart"); return await m.reply_text("🔄 Restarting")
            if act == "DL":
                v = q("SELECT * FROM vps WHERE id=?", int(arg))[0]
                await manage(v, "delete"); q("DELETE FROM vps WHERE id=?", v[0]); return await m.reply_text("🗑 VPS deleted")
        except Exception as e: await m.reply_text(f"❌ {e}")


# ================= web server (health check + agent file access) =================
class Web(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path); body = b"ok"
        if MODE == "agent" and u.path in ("/list", "/zip"):
            if not secrets.compare_digest(self.headers.get("X-Key", ""), os.environ["AGENT_KEY"]):
                return self.send_error(403)
            if u.path == "/list": body = json.dumps(list(load())).encode()
            else:
                n = parse_qs(u.query).get("p", [""])[0]
                if n not in load(): return self.send_error(404)
                body = pack(PROJ / n).read()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass


threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", int(os.getenv("PORT", 10000))), Web).serve_forever, daemon=True).start()

if MODE == "agent":
    for n, s in load().items():
        if s.get("on"): start(n)
    app = Application.builder().token(TOKEN).build()
    app.add_handler(MessageHandler(filters.ALL, a_msg))
    app.run_polling()
else:
    async def run_master():
        creator = Application.builder().token(CREATOR_TOKEN).build()
        creator.add_handler(CallbackQueryHandler(m_cb))
        creator.add_handler(MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, m_msg))

        owner = Application.builder().token(OWNER_TOKEN).build()
        owner.add_handler(ChatMemberHandler(leave_group, ChatMemberHandler.MY_CHAT_MEMBER))
        owner.add_handler(CallbackQueryHandler(o_cb))
        owner.add_handler(MessageHandler(filters.ChatType.PRIVATE, o_msg))

        for a in (creator, owner):
            await a.initialize(); await a.start(); await a.updater.start_polling()
        await asyncio.Event().wait()

    asyncio.run(run_master())

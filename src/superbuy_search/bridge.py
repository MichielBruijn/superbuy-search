"""Lokale bridge: geeft fetch-opdrachten door aan de Firefox-extensie,
bewaart passieve captures en sessies, en serveert de resultatenpagina."""

import asyncio
import hmac
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import time
import uuid
from collections import deque
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import DATA_DIR, HOST, PORT, REMOTE_TOKEN
from .core import (CLOSED_MSG, CONFIG_URL, PLATFORMS, SearchError, detail_data, detail_job, detail_risk, is_limited,
                   learn_risk, parse_closed, parse_search, remember_risk, risk_cache, search_job)

STATIC = Path(__file__).parent / "static"
SESSIONS = DATA_DIR / "sessions"
CAPTURES_FILE = DATA_DIR / "captures.jsonl"
SUPERBUY_URL = re.compile(r"^https://([a-z0-9-]+\.)*superbuy\.com/")
MIN_INTERVAL = 1.2  # seconden tussen opdrachten, niet hameren op Superbuy
CRAWLER_INTERVAL = (4.0, 7.0)  # zoek-/detailcalls: willekeurig, Superbuy rate-limit op /crawler
RATE_LIMITED = 20231101  # "Request too often"; daarna toont de site een hCaptcha
cooldown = {"until": 0.0, "strikes": 0}

pending: dict[str, asyncio.Future] = {}
captures: deque = deque(maxlen=300)
# één worker per Firefox met de extensie: "local" (deze pc) of het IP van bijv. je telefoon
LOCAL = "local"
workers: dict[str, dict] = {}
fetch_lock = asyncio.Lock()
last_fetch = 0.0


# --- extensie-kant ---

def worker_id(req: Request) -> str:
    host = req.client.host if req.client else ""
    return LOCAL if host in ("127.0.0.1", "::1") else host


def worker(wid: str) -> dict:
    return workers.setdefault(wid, {"last_poll": 0.0, "tabs": 0, "version": None, "queue": asyncio.Queue()})


async def ext_poll(req: Request):
    w = worker(worker_id(req))
    w["tabs"] = int(req.query_params.get("tabs", 0))
    w["version"] = req.query_params.get("v")
    deadline = time.time() + 25
    while (left := deadline - time.time()) > 0:
        w["last_poll"] = time.time()
        try:
            job = await asyncio.wait_for(w["queue"].get(), timeout=left)
        except TimeoutError:
            break
        if job["id"] in pending:  # anders al verlopen (worker was weg)
            w["last_poll"] = time.time()
            return JSONResponse(job)
    return Response(status_code=204)


async def ext_result(req: Request):
    res = await req.json()
    fut = pending.pop(res.get("id"), None)
    if fut and not fut.done():
        fut.set_result(res)
    return JSONResponse({"ok": True})


async def ext_capture(req: Request):
    cap = await req.json()
    cap["t"] = time.time()
    captures.append(cap)
    # ook als jouw eigen klikken op Superbuy de limiet raken: pauze aanhouden
    if "/crawler" in cap.get("url", "") and f'"state":{RATE_LIMITED}' in cap.get("body", ""):
        cooldown["until"] = max(cooldown["until"], time.time() + 120)
    learn_risk(cap)
    with CAPTURES_FILE.open("a") as f:
        f.write(json.dumps(cap, ensure_ascii=False) + "\n")
    return JSONResponse({"ok": True})


# --- API voor MCP-server ---

def connected(wid: str = LOCAL) -> bool:
    w = workers.get(wid)
    return bool(w) and time.time() - w["last_poll"] < 35


def pick_worker(prefer: str | None) -> str | None:
    """Liefst de Firefox van wie de zoekopdracht geeft (captcha komt dan bij jou), anders deze pc."""
    for wid in (prefer, LOCAL):
        if wid and connected(wid):
            return wid
    return next((wid for wid in workers if connected(wid)), None)


_closed = {"v": set(), "next": 0.0}


async def closed_platforms() -> set[str]:
    """Platforms die Superbuy zelf heeft uitgezet (zoeken geeft dan 'Success' met 0 resultaten)."""
    if time.time() > _closed["next"] and pick_worker(None):
        _closed["next"] = time.time() + 60  # bij een fout: oude stand houden, over een minuut opnieuw
        try:
            _closed["v"] = parse_closed(await ext_fetch({"url": CONFIG_URL, "headers": {"captchaSupport": "hcaptcha"}},
                                                        timeout=15))
            _closed["next"] = time.time() + 3600
        except SearchError as e:
            print(f"platformstatus ophalen mislukt: {e}", flush=True)
    return _closed["v"]


async def api_status(req: Request):
    _closed["task"] = asyncio.create_task(closed_platforms())  # niet op wachten: status moet snel zijn
    me = req.headers.get("x-superbuy-worker") or worker_id(req)
    wid = pick_worker(me) or LOCAL
    w = worker(wid)
    return JSONResponse({
        "extension_connected": connected(wid),
        "worker": wid if wid != LOCAL else socket.gethostname(),
        "worker_is_you": wid == me,
        "seconds_since_poll": round(time.time() - w["last_poll"], 1) if w["last_poll"] else None,
        "superbuy_tabs": w["tabs"],
        "extension_version": w["version"],
        "queued": sum(x["queue"].qsize() for x in workers.values()),
        "rate_limit_pause": max(0, int(cooldown["until"] - time.time())),
        "can_launch": bool(FIREFOX),
        "closed_platforms": sorted(_closed["v"]),
    })


FIREFOX = shutil.which("firefox")
_launched = {"t": 0.0}


async def ensure_extension() -> bool:
    """Firefox starten als de extensie niet verbonden is (bijv. zoeken vanaf je telefoon)."""
    for _ in range(8):  # extensie pollt elke 5s opnieuw na een bridge-herstart
        if connected():
            return True
        await asyncio.sleep(1)
    if not FIREFOX:
        return False
    if time.time() - _launched["t"] > 90:
        _launched["t"] = time.time()
        # via systemd-run: anders sneuvelt Firefox mee bij een herstart van de bridge-service
        cmd = [FIREFOX, "--new-tab", "https://www.superbuy.com/en/"]
        if shutil.which("systemd-run") and os.environ.get("INVOCATION_ID"):
            cmd = ["systemd-run", "--user", "--collect", "--quiet", *cmd]
        await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    for _ in range(45):
        await asyncio.sleep(1)
        if connected():
            return True
    return False


async def ext_fetch(job: dict, timeout: float = 60, prefer: str | None = None) -> dict:
    res = await _ext_fetch(job, timeout, prefer)
    if "NetworkError" in str(res.get("error")):
        await asyncio.sleep(3)
        res = await _ext_fetch(job, timeout, prefer)
    return res


async def _ext_fetch(job: dict, timeout: float, prefer: str | None) -> dict:
    """Laat de extensie een fetch doen in de Superbuy-tab -> {ok, status, body | error}."""
    global last_fetch
    if not SUPERBUY_URL.match(job.get("url", "")):
        return {"ok": False, "error": "alleen https://*.superbuy.com"}
    wid = pick_worker(prefer)
    if wid is None:
        if not await ensure_extension():
            return {"ok": False, "error": "Firefox-extensie niet verbonden"}
        wid = LOCAL
    crawler = "/crawler" in job["url"]
    if crawler and time.time() < cooldown["until"]:
        return {"ok": False, "rate_limited": True,
                "error": f"Superbuy rate-limit: pauze nog {int(cooldown['until'] - time.time())}s"}
    job = {**job, "id": uuid.uuid4().hex, "type": "fetch"}
    async with fetch_lock:
        interval = random.uniform(*CRAWLER_INTERVAL) if crawler else MIN_INTERVAL
        wait = interval - (time.time() - last_fetch)
        if wait > 0:
            await asyncio.sleep(wait)
        fut = asyncio.get_running_loop().create_future()
        pending[job["id"]] = fut
        await worker(wid)["queue"].put(job)
        try:
            res = await asyncio.wait_for(fut, timeout=timeout)
            if crawler and f'"state":{RATE_LIMITED}' in (res.get("body") or ""):
                cooldown["strikes"] += 1
                cooldown["until"] = time.time() + min(120 * 2 ** (cooldown["strikes"] - 1), 1800)
                res = {**res, "ok": False, "rate_limited": True,
                       "error": f"Superbuy rate-limit (Request too often); pauze {int(cooldown['until'] - time.time())}s"}
            elif crawler and res.get("ok"):
                # gelukt (bijv. na herinloggen door de extensie): pauze uit de capture vervalt
                cooldown.update(strikes=0, until=0.0)
            if not res.get("ok"):
                print(f"fetch via {wid} mislukt: {res.get('error') or res.get('status')}", flush=True)
            return res
        except TimeoutError:
            pending.pop(job["id"], None)
            print(f"fetch via {wid}: timeout", flush=True)
            return {"ok": False, "error": f"timeout: geen antwoord van Firefox op {wid}"}
        finally:
            last_fetch = time.time()


async def api_fetch(req: Request):
    """Body: {url, method?, body?, headers?, timeout?}."""
    job = await req.json()
    prefer = req.headers.get("x-superbuy-worker") or worker_id(req)
    return JSONResponse(await ext_fetch(job, float(job.pop("timeout", 60)), prefer))


_rate = {"v": None, "t": 0.0}


async def eur_per_cny() -> float | None:
    if time.time() - _rate["t"] > 6 * 3600:
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                r = await c.get("https://api.frankfurter.app/latest", params={"from": "CNY", "to": "EUR"})
                _rate.update(v=r.json()["rates"]["EUR"], t=time.time())
        except Exception:
            pass
    return _rate["v"]


async def api_risk(req: Request):
    """Verzendcategorie van één item ophalen (detail-call). Body: {id, url}."""
    q = await req.json()
    if q.get("id") in (c := risk_cache()):
        risk = c[q["id"]]
    else:
        try:
            risk = detail_risk(detail_data(await ext_fetch(detail_job(q["url"]), prefer=worker_id(req))))
        except SearchError as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        remember_risk(q["id"], risk)
    return JSONResponse({"risk": risk, "limited": is_limited(risk)})


async def api_search(req: Request):
    """Direct zoeken vanaf de webpagina. Body: {keyword, platforms: [...], page?}."""
    q = await req.json()
    out = {}
    closed = await closed_platforms()
    for platform in q.get("platforms") or ["1688"]:
        if platform in closed:
            out[platform] = {"error": CLOSED_MSG, "items": []}
            continue
        try:
            res = await ext_fetch(search_job(q["keyword"], platform, int(q.get("page", 1))), prefer=worker_id(req))
            items, meta = parse_search(res, platform)
            risks = risk_cache()
            for it in items:
                if it["id"] in risks:
                    it["risk"] = risks[it["id"]]
            out[platform] = {"items": items, **meta}
        except SearchError as e:
            out[platform] = {"error": str(e), "items": []}
    out["_eur_per_cny"] = await eur_per_cny()
    return JSONResponse(out)


# --- "Vraag Claude": headless claude -p met alleen de superbuy-tools ---

CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
CLAUDE_MODEL = os.environ.get("SUPERBUY_CLAUDE_MODEL")
PROJECT = Path(__file__).resolve().parents[2]
asks: dict[str, dict] = {}
ask_lock = asyncio.Lock()

ASK_PROMPT = """Je bent een zoekhulp voor Superbuy (Chinese webshops via een agent). Wens van de gebruiker:

«{wish}»
{refine}
Werkwijze:
1. Bedenk 3-6 Chinese zoektermen zoals een Chinese verkoper ze in een titel zet (vakjargon,
   synoniemen, modelnummers, materiaal). Merknamen/modelnummers mogen in het Engels.
2. Zoek ALLEEN op deze platforms (keuze van de gebruiker): {platforms}.
   '1688' (groothandel) en 'xianyu' (tweedehands) hebben de beste relevantie;
   'tb' (Taobao) is een affiliate-zoekmachine met veel ruis maar breed aanbod.
   Doe in totaal hooguit {max_searches} zoekopdrachten; elke zoekopdracht telt mee voor Superbuy's
   rate-limit, dus kies ze met zorg. Meldt search een rate-limit: stop met zoeken en publiceer
   met wat je hebt (vermeld het in de summary).
3. Beoordeel op de Chinese titel, niet de Google-vertaling. Let op lokprijzen (prijs van de
   goedkoopste variant of een accessoire), minimumafname bij 1688, en dat Xianyu tweedehands is.
   Gebruik details(id) voor hooguit {max_details} kandidaten waar varianten/prijs of verzending
   onduidelijk zijn; ook dat telt voor de rate-limit.
{no_sensitive}4. Roep aan het eind precies één keer publish aan met session_id="{sid}": 8-25 items met
   verdict top/goed/misschien/nee ('nee' alleen als het iets leert), score 0-10, title_nl (korte
   Nederlandse titel), notes (1-2 zinnen Nederlands: waarom, aandachtspunten). title: korte titel.
   Noem bedragen in euro's (de gebruiker denkt in €), eventueel met ¥ erachter.
   summary: conclusie plus tips om verder te zoeken. queries: de gebruikte zoektermen.
   request: de wens van de gebruiker.
Antwoord daarna met één zin."""

NO_SENSITIVE = """   De gebruiker wil GEEN items met verzendbeperking: Superbuy-verzendcategorie 'Batteried Items',
   'Sensitive Items', 'Irregular shape' of 'Not supported' beperkt de verzendlijnen en maakt
   verzending duurder (Fragile/Valuable/Unable to Professional Inspect zijn geen probleem). Dat
   zie je alleen via details() (regel "Verzendcategorie"; search toont het als het al bekend is).
   Controleer daarom met details() de items die je top of goed wilt geven, en geef geflagde items
   verdict 'nee'. Let op: de vlag hangt aan de categorie die de verkoper koos, dus hetzelfde product
   staat bij een andere verkoper vaak zonder vlag. Zoek bij een geflagd product naar zo'n
   alternatief. Ongecontroleerde items: vermeld in notes dat de verzendcategorie onbekend is.
"""

REFINE = """
Dit is een verfijning van een eerdere zoektocht (zelfde sessie, werk die bij; houd goede items
die nog passen). Eerdere wens: «{request}». Eerdere conclusie: {summary}
Eerdere zoektermen: {queries}
Eerdere items: {items}
"""


def mcp_config(platforms: list[str], wid: str) -> str:
    return json.dumps({"mcpServers": {"superbuy": {
        "env": {"SUPERBUY_PLATFORMS": ",".join(platforms), "SUPERBUY_WORKER": wid},
        "command": shutil.which("uv") or str(Path.home() / ".local/bin/uv"),
        "args": ["run", "--project", str(PROJECT), "superbuy-mcp"]}}})


def describe(ev: dict) -> list[str]:
    """stream-json-event -> regels voor het voortgangslog."""
    out = []
    if ev.get("type") == "assistant":
        for c in ev["message"].get("content", []):
            if c.get("type") == "tool_use":
                i = c.get("input", {})
                name = c["name"].removeprefix("mcp__superbuy__")
                if name == "search":
                    out.append(f"🔍 {i.get('platform', 'tb')}: {i.get('keyword')}")
                elif name == "details":
                    out.append(f"🔎 details {i.get('id')}")
                elif name == "publish":
                    out.append(f"📋 publiceren: {len(i.get('items', []))} items")
                else:
                    out.append(f"⚙ {name}")
            elif c.get("type") == "text" and c["text"].strip():
                out.append("💬 " + c["text"].strip())
    elif ev.get("type") == "user":
        for c in ev["message"].get("content", []):
            if isinstance(c, dict) and c.get("type") == "tool_result":
                body = c.get("content")
                if isinstance(body, list):
                    body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                first = str(body or "").strip().splitlines()[:1]
                if first and not first[0].startswith("Gepubliceerd"):
                    out.append("   → " + first[0][:200])
    elif ev.get("type") == "result" and ev.get("is_error"):
        out.append("❌ " + str(ev.get("result"))[:500])
    return out


async def run_ask(aid: str):
    a = asks[aid]
    async with ask_lock:  # één tegelijk; de extensie doet toch alles na elkaar
        if a["status"] == "gestopt":
            return
        a["status"] = "bezig"
        a["log"].append("Claude gestart…")
        cmd = [CLAUDE, "-p", a["prompt"], "--output-format", "stream-json", "--verbose",
               "--strict-mcp-config", "--mcp-config", mcp_config(a["platforms"], a["worker"]), "--tools", "",
               "--allowedTools", "mcp__superbuy__search", "mcp__superbuy__details", "mcp__superbuy__publish",
               "mcp__superbuy__status",
               "--no-session-persistence"]
        if CLAUDE_MODEL:
            cmd += ["--model", CLAUDE_MODEL]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=DATA_DIR, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024)
            a["proc"] = proc
            async for line in proc.stdout:
                try:
                    a["log"] += describe(json.loads(line))
                except json.JSONDecodeError:
                    pass
            err = (await proc.stderr.read()).decode()[-500:]
            await proc.wait()
        except OSError as e:
            a["log"].append(f"❌ kon claude niet starten: {e}")
            err = ""
        a.pop("proc", None)
        if session_path(a["sid"]).exists() and session_path(a["sid"]).stat().st_mtime > a["started"]:
            a["status"] = "klaar"
        else:
            a["status"] = "fout"
            if err:
                a["log"].append("❌ " + err)


async def api_ask(req: Request):
    """Body: {wish, refine?: session_id, platforms?, max_searches?, no_sensitive?}."""
    q = await req.json()
    wish = (q.get("wish") or "").strip()
    if not wish:
        return JSONResponse({"error": "lege vraag"}, status_code=400)
    refine = ""
    sid = q.get("refine")
    if sid:
        prev = json.loads(session_path(sid).read_text())
        refine = REFINE.format(
            request=prev.get("request"), summary=prev.get("summary"), queries=", ".join(prev.get("queries", [])),
            items="; ".join(f"{i['id']} [{i.get('verdict')}] {i.get('title_nl')}" for i in prev.get("items", [])))
    else:
        sid = time.strftime("%Y%m%d-%H%M%S")
    platforms = [p for p in q.get("platforms") or list(PLATFORMS) if p in PLATFORMS]
    if not platforms:
        return JSONResponse({"error": "geen geldig platform"}, status_code=400)
    closed = await closed_platforms()
    if not (platforms := [p for p in platforms if p not in closed]):
        return JSONResponse({"error": f"Gekozen platform is {CLOSED_MSG}; vink een ander aan"}, status_code=400)
    aid = uuid.uuid4().hex[:12]
    asks[aid] = {"id": aid, "sid": sid, "wish": wish, "status": "wachtrij", "log": [], "started": time.time(),
                 "platforms": platforms, "worker": worker_id(req),
                 "prompt": ASK_PROMPT.format(
                     wish=wish, refine=refine, sid=sid, platforms=", ".join(platforms),
                     # verzendcheck kost detail-calls: dan iets minder zoeken (rate-limit)
                     max_searches=int(q.get("max_searches", 6 if q.get("no_sensitive") else 8)),
                     max_details=8 if q.get("no_sensitive") else 3,
                     no_sensitive=NO_SENSITIVE if q.get("no_sensitive") else "")}
    asyncio.create_task(run_ask(aid))
    return JSONResponse({"id": aid, "sid": sid})


async def api_ask_status(req: Request):
    a = asks.get(req.path_params["aid"])
    if not a:
        return JSONResponse({"error": "onbekend"}, status_code=404)
    if req.method == "DELETE" and a.get("proc"):
        a["proc"].terminate()
        a["log"].append("⏹ gestopt")
    elif req.method == "DELETE" and a["status"] == "wachtrij":
        a["status"] = "gestopt"
    return JSONResponse({k: a[k] for k in ("id", "sid", "wish", "status", "log", "started")})


async def api_asks(req: Request):
    return JSONResponse([{k: a[k] for k in ("id", "sid", "wish", "status", "started")}
                         for a in sorted(asks.values(), key=lambda a: -a["started"])][:10])


async def api_captures(req: Request):
    grep = req.query_params.get("grep")
    limit = int(req.query_params.get("limit", 20))
    rx = re.compile(grep, re.I) if grep else None
    out = [c for c in captures if not rx or rx.search(c.get("url", ""))]
    return JSONResponse(out[-limit:])


# --- sessies (resultaten die ik cureer) ---

SAFE_ID = re.compile(r"^[a-z0-9-]{1,64}$")


def session_path(sid: str) -> Path:
    if not SAFE_ID.match(sid):
        raise ValueError("ongeldige sessie-id")
    return SESSIONS / f"{sid}.json"


async def api_sessions(req: Request):
    if req.method == "POST":
        s = await req.json()
        sid = s.get("id") or time.strftime("%Y%m%d-%H%M%S")
        s["id"] = sid
        s["updated"] = time.time()
        session_path(sid).write_text(json.dumps(s, ensure_ascii=False, indent=1))
        return JSONResponse({"id": sid, "url": f"http://{HOST}:{PORT}/#/s/{sid}"})
    out = []
    for p in sorted(SESSIONS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        s = json.loads(p.read_text())
        out.append({"id": s["id"], "title": s.get("title"), "updated": s.get("updated"),
                    "count": len(s.get("items", []))})
    return JSONResponse(out)


async def api_session(req: Request):
    try:
        p = session_path(req.path_params["sid"])
    except ValueError:
        return JSONResponse({"error": "ongeldig"}, status_code=400)
    if not p.exists():
        return JSONResponse({"error": "niet gevonden"}, status_code=404)
    if req.method == "DELETE":
        p.unlink()
        return JSONResponse({"ok": True})
    s = json.loads(p.read_text())
    risks = risk_cache()  # ook verzendchecks van na het publiceren tonen
    for it in s.get("items", []):
        if it.get("id") in risks:
            it["risk"] = risks[it["id"]]
    return JSONResponse(s)


COOKIE = "superbuy_token"
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
LOGIN_PAGE = """<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Superbuy Zoeker</title><body style="font:16px system-ui;padding:24px">
<p>Open eenmalig <code>/login?token=…</code> met het token uit de bridge-config.</p>"""


def remote_denied(req: Request) -> Response | None:
    """Verzoeken van buiten localhost: alleen privé-IP's (LAN/VPN), alleen met token (cookie of header)."""
    host = req.client.host if req.client else ""
    if host in ("127.0.0.1", "::1"):
        return None
    try:
        ip = ipaddress.ip_address(host)
        # 100.64/10 = Tailscale (CGNAT-range telt in Python niet als privé)
        private = ip.is_private or ip in TAILSCALE_NET
    except ValueError:
        private = False
    if not REMOTE_TOKEN or not private:
        return Response(status_code=403)
    if hmac.compare_digest(req.headers.get("x-superbuy-token", ""), REMOTE_TOKEN):
        return None
    if req.url.path == "/login":
        if not hmac.compare_digest(req.query_params.get("token", ""), REMOTE_TOKEN):
            return HTMLResponse(LOGIN_PAGE, status_code=403)
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(COOKIE, REMOTE_TOKEN, max_age=400 * 86400, httponly=True, samesite="lax")
        return r
    if not hmac.compare_digest(req.cookies.get(COOKIE, ""), REMOTE_TOKEN):
        return HTMLResponse(LOGIN_PAGE, status_code=401)
    return None


async def require_header(req: Request, call_next):
    if denied := remote_denied(req):
        return denied
    # custom header dwingt een CORS-preflight af: willekeurige websites kunnen
    # zo geen opdrachten in je Superbuy-sessie laten uitvoeren
    if req.url.path.startswith(("/api/", "/ext/")) and req.method != "OPTIONS" \
            and req.headers.get("x-superbuy-bridge") != "1":
        return JSONResponse({"error": "header ontbreekt"}, status_code=403)
    return await call_next(req)


async def index(req: Request):
    return FileResponse(STATIC / "index.html")


async def icon(req: Request):
    return FileResponse(STATIC / "icon.svg", media_type="image/svg+xml")


async def manifest(req: Request):
    return JSONResponse({
        "name": "Superbuy Zoeker", "short_name": "Superbuy", "start_url": "/", "display": "standalone",
        "background_color": "#f6f5f2", "theme_color": "#c2410c",
        "icons": [{"src": f"/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"} for n in (192, 512)]
        + [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
    }, media_type="application/manifest+json")


async def icon_png(req: Request):
    n = req.path_params["n"]
    if n not in ("192", "512"):
        return Response(status_code=404)
    return FileResponse(STATIC / f"icon-{n}.png", media_type="image/png")


app = Starlette(
    routes=[
        Route("/", index),
        Route("/login", index),
        Route("/icon.svg", icon),
        Route("/icon-{n}.png", icon_png),
        Route("/manifest.webmanifest", manifest),
        Route("/ext/poll", ext_poll),
        Route("/ext/result", ext_result, methods=["POST"]),
        Route("/ext/capture", ext_capture, methods=["POST"]),
        Route("/api/status", api_status),
        Route("/api/fetch", api_fetch, methods=["POST"]),
        Route("/api/search", api_search, methods=["POST"]),
        Route("/api/risk", api_risk, methods=["POST"]),
        Route("/api/ask", api_ask, methods=["POST"]),
        Route("/api/asks", api_asks),
        Route("/api/ask/{aid}", api_ask_status, methods=["GET", "DELETE"]),
        Route("/api/captures", api_captures),
        Route("/api/sessions", api_sessions, methods=["GET", "POST"]),
        Route("/api/sessions/{sid}", api_session, methods=["GET", "DELETE"]),
    ],
    # alleen de extensie (moz-extension://) mag cross-origin praten
    middleware=[Middleware(CORSMiddleware, allow_origin_regex=r"moz-extension://.*",
                           allow_methods=["GET", "POST", "DELETE"], allow_headers=["content-type", "x-superbuy-bridge", "x-superbuy-token"]),
                Middleware(BaseHTTPMiddleware, dispatch=require_header)],
)


def main():
    SESSIONS.mkdir(parents=True, exist_ok=True)
    if CAPTURES_FILE.exists():
        for line in CAPTURES_FILE.read_text().splitlines()[-300:]:
            try:
                captures.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    # alleen IPv4: Yggdrasil e.d. (publieke IPv6-mesh) blijft buiten
    uvicorn.run(app, host="0.0.0.0" if REMOTE_TOKEN else HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()

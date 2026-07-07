#!/usr/bin/env python3
"""
Dashcam dashboard: (1) Incidents tab = YOLO-flagged parking clips;
(2) Library tab = browse ALL raw clips from the SD card, filter by camera/date,
sort, play, mark in/out points, and export a trimmed clip via ffmpeg.
Run: ./venv/bin/uvicorn server:app --host 0.0.0.0 --port 8900
"""
import os, sqlite3, json, datetime, glob, subprocess, re, threading
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response, StreamingResponse
import imageio_ffmpeg
import gps as gpsmod

BASE = Path.home() / "dashcam"
DB = BASE / "data" / "events.db"
THUMBS = BASE / "thumbs"
STATUS = BASE / "data" / "status.json"
EXPORTS = BASE / "exports"
RAWTHUMBS = BASE / "rawthumbs"
CONFIG = BASE / "data" / "config.json"
(BASE / "data").mkdir(parents=True, exist_ok=True)
EXPORTS.mkdir(parents=True, exist_ok=True)
RAWTHUMBS.mkdir(parents=True, exist_ok=True)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
TAGS = ["person_at", "person_near", "vehicle_near", "animal", "cyclist", "motorcycle"]

app = FastAPI()
_thumb_sem = threading.Semaphore(3)   # cap concurrent ffmpeg thumbnail jobs


@app.on_event("startup")
async def _startup():
    # bigger threadpool so bursts of blocking reads/thumbnails don't starve the UI
    try:
        from anyio import to_thread
        to_thread.current_default_thread_limiter().total_tokens = 120
    except Exception:
        pass


def ensure_schema():
    if DB.exists():
        try:
            con = sqlite3.connect(DB)
            cols = [r[1] for r in con.execute("PRAGMA table_info(events)")]
            if cols and "reviewed" not in cols:
                con.execute("ALTER TABLE events ADD COLUMN reviewed INTEGER DEFAULT 0")
                con.commit()
            con.close()
        except Exception:
            pass


ensure_schema()


def get_config():
    try:
        return json.loads(CONFIG.read_text())
    except Exception:
        return {}


GPSCACHE = BASE / "data" / "gpscache.json"
_geotag = {"running": False, "done": 0, "total": 0, "found": 0}


def load_gpscache():
    try:
        return json.loads(GPSCACHE.read_text())
    except Exception:
        return {}


def save_gpscache(c):
    try:
        GPSCACHE.write_text(json.dumps(c))
    except Exception:
        pass


def _geotag_worker():
    cache = load_gpscache()
    root = card_root()
    files = glob.glob(f"{root}/**/*.MP4", recursive=True) + glob.glob(f"{root}/**/*.mp4", recursive=True)
    todo = [f for f in files if os.path.basename(f) not in cache]
    _geotag.update(running=True, done=0, total=len(todo), found=0)
    for f in todo:
        name = os.path.basename(f)
        try:
            loc = gpsmod.clip_location(f)
        except Exception:
            loc = None
        cache[name] = list(loc) if loc else None
        if loc:
            _geotag["found"] += 1
        _geotag["done"] += 1
        if _geotag["done"] % 10 == 0:
            save_gpscache(cache)
    save_gpscache(cache)
    _geotag["running"] = False


@app.post("/api/geotag")
async def api_geotag():
    if not _geotag["running"]:
        threading.Thread(target=_geotag_worker, daemon=True).start()
    return {"started": True}


@app.get("/api/geotag")
def api_geotag_status():
    return _geotag


def card_root():
    p = get_config().get("media_root")
    if p and os.path.isdir(p):
        return p
    for m in sorted(glob.glob("/Volumes/*/DCIM/Movie")):
        return m
    return p or "/Volumes/Untitled/DCIM/Movie"


def safe_under_card(path):
    root = os.path.realpath(card_root())
    rp = os.path.realpath(path)
    return rp if rp.startswith(root) else None


def parse_ts(name):
    m = re.match(r"(\d{4})_(\d{4})_(\d{6})", name)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(0), "%Y_%m%d_%H%M%S")
    except Exception:
        return None


def clip_meta(path, root=None):
    root = root or card_root()
    name = os.path.basename(path)
    up = name.upper()
    cam = "front" if ("_PF." in up or up.endswith("_F.MP4")) else \
          ("rear" if ("_PR." in up or up.endswith("_R.MP4")) else "?")
    if "/Parking/" in path:
        kind = "parking"
    elif "/RO/" in path:
        kind = "event"
    else:
        kind = "driving"
    ts = parse_ts(name)
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return {"name": name, "rel": os.path.relpath(path, root), "cam": cam,
            "kind": kind, "ts": ts.isoformat() if ts else "", "size_mb": round(size / 1e6, 1)}


# ---------- Incidents (existing) ----------
def rows():
    if not DB.exists():
        return []
    con = sqlite3.connect(DB); con.row_factory = sqlite3.Row
    r = con.execute("select * from events order by ts desc").fetchall(); con.close()
    root = card_root()
    out = []
    for x in r:
        d = dict(x)
        try: d["tags"] = json.loads(d.get("tags") or "[]")
        except Exception: d["tags"] = []
        d["reviewed"] = d.get("reviewed") or 0
        src = d.get("src") or ""
        try: d["rel"] = os.path.relpath(src, root) if src else ""
        except Exception: d["rel"] = ""
        out.append(d)
    return out


@app.get("/api/events")
def api_events(tag: str = "all"):
    data = rows()
    if tag != "all":
        data = [d for d in data if tag in d["tags"]]
    return JSONResponse(data)


@app.post("/api/review")
async def api_review(request: Request):
    body = await request.json()
    val = 1 if body.get("reviewed") else 0
    clips = body.get("clips", [])
    try:
        con = sqlite3.connect(DB)
        con.executemany("update events set reviewed=? where clip=?", [(val, c) for c in clips])
        con.commit(); con.close()
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    return {"ok": True, "count": len(clips)}


@app.get("/api/stats")
def api_stats():
    data = rows()
    processed = 0
    if DB.exists():
        con = sqlite3.connect(DB)
        try: processed = con.execute("select count(*) from processed").fetchone()[0]
        except Exception: pass
        con.close()
    counts = {t: sum(t in d["tags"] for d in data) for t in TAGS}
    scan, running = {}, False
    if STATUS.exists():
        try:
            scan = json.loads(STATUS.read_text())
            running = bool(scan.get("running"))
            if running and (datetime.datetime.now() - datetime.datetime.fromisoformat(scan["updated_at"])).total_seconds() > 90:
                running = False
        except Exception:
            pass
    return {"total": len(data), "processed": processed, "tags": counts, "running": running,
            "scan_total": scan.get("total"), "scan_processed": scan.get("processed"), "eta_min": scan.get("eta_min")}


@app.get("/thumb/{clip}")
def thumb(clip: str):
    p = THUMBS / (clip + ".jpg")
    return FileResponse(str(p)) if p.exists() else Response(status_code=404)


def range_response(path, request):
    size = os.path.getsize(path)
    rng = request.headers.get("range")
    if rng and rng.startswith("bytes="):
        s, _, e = rng[6:].partition("-")
        start = int(s) if s else 0
        end = min(int(e) if e else size - 1, size - 1)
        length = end - start + 1

        def stream():
            with open(path, "rb") as f:
                f.seek(start); left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk: break
                    left -= len(chunk); yield chunk
        return StreamingResponse(stream(), status_code=206, headers={
            "Content-Range": f"bytes {start}-{end}/{size}", "Accept-Ranges": "bytes",
            "Content-Length": str(length), "Content-Type": "video/mp4"})
    return FileResponse(path, media_type="video/mp4")


@app.get("/clip/{clip}")
def clip(clip: str, request: Request):
    con = sqlite3.connect(DB)
    row = con.execute("select src from events where clip=?", (clip,)).fetchone(); con.close()
    if not row or not os.path.exists(row[0]):
        return Response(status_code=404, content="clip not found (card unplugged?)")
    return range_response(row[0], request)


# ---------- Library (raw clips) ----------
@app.get("/api/clips")
def api_clips(cam: str = "all", kind: str = "all", frm: str = "", to: str = "", sort: str = "ts_desc", loc: str = "all"):
    root = card_root()
    if not os.path.isdir(root):
        return JSONResponse({"error": "card not mounted", "clips": []})
    files = glob.glob(f"{root}/**/*.MP4", recursive=True) + glob.glob(f"{root}/**/*.mp4", recursive=True)
    cache = load_gpscache()
    locations = get_config().get("locations", [])
    out = []
    for p in files:
        m = clip_meta(p, root)
        if cam != "all" and m["cam"] != cam: continue
        if kind != "all" and m["kind"] != kind: continue
        if frm and m["ts"] and m["ts"][:10] < frm: continue
        if to and m["ts"] and m["ts"][:10] > to: continue
        coord = cache.get(m["name"])
        m["located"] = coord is not None
        m["location"] = gpsmod.match_location(tuple(coord) if coord else None, locations)
        if loc == "__none__":
            if m["location"]: continue
        elif loc != "all" and m["location"] != loc:
            continue
        out.append(m)
    rev = sort.endswith("_desc")
    key = "size_mb" if sort.startswith("size") else "ts"
    out.sort(key=lambda d: d[key] or "", reverse=rev)
    return JSONResponse({"count": len(out), "clips": out[:2000]})


@app.get("/api/raw")
def api_raw(path: str, request: Request):
    full = safe_under_card(os.path.join(card_root(), path))
    if not full or not os.path.exists(full):
        return Response(status_code=404, content="not found")
    return range_response(full, request)


@app.get("/api/rawthumb")
def api_rawthumb(path: str):
    full = safe_under_card(os.path.join(card_root(), path))
    if not full or not os.path.exists(full):
        return Response(status_code=404)
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", path) + ".jpg"
    cache = RAWTHUMBS / key
    if not cache.exists():
        with _thumb_sem:
            if not cache.exists():
                cmd = [FFMPEG, "-y", "-ss", "1", "-i", full, "-frames:v", "1",
                       "-vf", "scale=240:-1", "-q:v", "6", str(cache)]
                try:
                    subprocess.run(cmd, capture_output=True, timeout=30)
                except Exception:
                    pass
    return FileResponse(str(cache)) if cache.exists() else Response(status_code=404)


@app.post("/api/export")
async def api_export(request: Request):
    body = await request.json()
    full = safe_under_card(os.path.join(card_root(), body.get("path", "")))
    if not full or not os.path.exists(full):
        return JSONResponse({"error": "clip not found"}, status_code=404)
    try:
        start = max(0.0, float(body["start"])); end = float(body["end"])
    except Exception:
        return JSONResponse({"error": "bad start/end"}, status_code=400)
    dur = end - start
    if dur <= 0 or dur > 600:
        return JSONResponse({"error": "selection must be 0-600s"}, status_code=400)
    base = Path(full).stem
    outname = f"{base}_{start:.1f}-{end:.1f}.mp4".replace(" ", "_")
    outpath = EXPORTS / outname
    cmd = [FFMPEG, "-y", "-ss", f"{start:.3f}", "-i", full, "-t", f"{dur:.3f}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-c:a", "aac", "-movflags", "+faststart", str(outpath)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        return JSONResponse({"error": "export timed out"}, status_code=500)
    if r.returncode != 0 or not outpath.exists():
        return JSONResponse({"error": "ffmpeg failed", "detail": r.stderr.decode()[-400:]}, status_code=500)
    return {"url": f"/exports/{outname}", "name": outname, "size_mb": round(outpath.stat().st_size / 1e6, 1)}


@app.get("/exports/{name}")
def download(name: str):
    p = EXPORTS / name
    if not p.exists() or "/" in name or ".." in name:
        return Response(status_code=404)
    return FileResponse(str(p), media_type="video/mp4",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/delete")
async def api_delete(request: Request):
    body = await request.json()
    deleted, failed = [], []
    for rel in body.get("paths", []):
        full = safe_under_card(os.path.join(card_root(), rel))
        if not full or not os.path.exists(full):
            failed.append({"path": rel, "error": "not found"}); continue
        try:
            # dashcam "locked"/protected clips carry a read-only / immutable flag — clear it first
            try: os.chflags(full, 0)          # clear macOS uchg/immutable
            except Exception: pass
            try: os.chmod(full, 0o666)        # clear read-only (exFAT/FAT DOS attr)
            except Exception: pass
            os.remove(full)
            deleted.append(rel)
            name = os.path.basename(full)
            for c in (RAWTHUMBS / (re.sub(r"[^A-Za-z0-9_.-]", "_", rel) + ".jpg"), THUMBS / (name + ".jpg")):
                try: c.unlink()
                except Exception: pass
            try:
                con = sqlite3.connect(DB)
                con.execute("delete from events where clip=?", (name,))
                con.execute("delete from processed where clip=?", (name,))
                con.commit(); con.close()
            except Exception: pass
        except Exception as e:
            failed.append({"path": rel, "error": str(e)})
    return {"deleted": deleted, "failed": failed}


@app.get("/api/config")
def api_config():
    cfg = get_config()
    active = card_root()
    return {"media_root": cfg.get("media_root", ""), "active": active,
            "exists": os.path.isdir(active), "detected": sorted(glob.glob("/Volumes/*/DCIM/Movie")),
            "locations": cfg.get("locations", [])}


@app.post("/api/config")
async def api_setconfig(request: Request):
    body = await request.json()
    cfg = get_config()
    if "media_root" in body:
        p = (body.get("media_root") or "").strip()
        if p:
            cfg["media_root"] = p
        else:
            cfg.pop("media_root", None)
    if "locations" in body:
        locs = []
        for L in (body.get("locations") or []):
            try:
                locs.append({"name": (str(L.get("name", "")).strip() or "Location"),
                             "lat": float(L["lat"]), "lon": float(L["lon"]),
                             "radius": float(L.get("radius") or 150)})
            except Exception:
                continue
        cfg["locations"] = locs
    try:
        CONFIG.write_text(json.dumps(cfg))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    active = card_root()
    return {"ok": True, "active": active, "exists": os.path.isdir(active), "locations": cfg.get("locations", [])}


@app.post("/api/clean")
async def api_clean():
    n, freed = 0, 0
    for f in RAWTHUMBS.glob("*"):
        try:
            freed += f.stat().st_size; f.unlink(); n += 1
        except Exception: pass
    return {"removed": n, "freed_mb": round(freed / 1e6, 1)}


@app.post("/api/reprocess")
async def api_reprocess():
    subprocess.run(["pkill", "-f", "process.py"], capture_output=True)
    try: DB.unlink()
    except Exception: pass
    src = os.path.join(card_root(), "Parking")
    logf = open(BASE / "process_run.log", "ab")
    subprocess.Popen([str(BASE / "venv/bin/python"), str(BASE / "process.py"), "--src", src, "--sample-fps", "2"],
                     cwd=str(BASE), stdout=logf, stderr=logf, start_new_session=True)
    return {"started": True}


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


PAGE = r"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Dashcam Review</title>
<style>
:root{--bg:#0d0f13;--card:#171a21;--line:#262b36;--txt:#e6e9ef;--dim:#8a92a3;--acc:#3b82f6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.4 -apple-system,system-ui,sans-serif}
header{position:sticky;top:0;background:#0d0f13ee;backdrop-filter:blur(8px);padding:12px 16px;border-bottom:1px solid var(--line);z-index:5}
h1{margin:0;font-size:17px;display:inline}
.tabs{display:inline-flex;gap:6px;margin-left:14px}
.tabs button{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:18px;padding:5px 14px;font-size:13px;cursor:pointer}
.tabs button.on{background:var(--acc);border-color:var(--acc)}
.stats{color:var(--dim);font-size:13px;margin-top:8px}
.controls{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;align-items:center}
.controls select,.controls input{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:13px}
.chip,.pill{font-size:11px;font-weight:600;padding:2px 8px;border-radius:10px;background:#232a36;border:1px solid var(--line)}
.filters{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
.filters button{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:20px;padding:6px 13px;font-size:13px;cursor:pointer;white-space:nowrap}
.filters button.on{background:#2a3242;border-color:#4a5568}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.card img,.card video{width:100%;display:block;background:#000;aspect-ratio:16/9;object-fit:cover;cursor:pointer}
.meta{padding:10px 12px}.chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px}
.time{font-size:13px;color:var(--dim)}
.card.reviewed{opacity:.42}
.thumbwrap{position:relative}
.thumbwrap .selbox{position:absolute;top:8px;left:8px;width:20px;height:20px;z-index:2;cursor:pointer}
.rev{margin-top:8px;font-size:12px;padding:4px 10px}
.rev.on{background:#166534;border-color:#166534;color:#fff}
.revchip{background:#166534;color:#fff;border-color:#166534}
.empty{padding:40px;text-align:center;color:var(--dim)}
.live{display:inline-flex;align-items:center;gap:6px;color:#f0a020;font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;background:#f0a020;animation:pulse 1.1s infinite}
@keyframes pulse{0%{opacity:.3;transform:scale(.8)}50%{opacity:1;transform:scale(1.2)}100%{opacity:.3;transform:scale(.8)}}
.done{color:#4ade80;font-weight:600}
.bar{height:4px;background:#232a36;border-radius:2px;margin-top:8px;overflow:hidden}.bar>i{display:block;height:100%;background:#f0a020;transition:width .6s}
/* library list */
table{width:100%;border-collapse:collapse}td,th{padding:9px 12px;border-bottom:1px solid var(--line);text-align:left;font-size:14px}
th{color:var(--dim);font-weight:600;font-size:12px;position:sticky;top:0;background:var(--bg)}
tr.clip{cursor:pointer}tr.clip:hover{background:#1b2029}
.thumb{width:120px;height:68px;object-fit:cover;border-radius:6px;background:#0e1116;display:block}
.hprog{position:absolute;left:0;right:0;bottom:0;height:3px;background:#0007;z-index:3;border-radius:0 0 6px 6px}
.hprog>i{display:block;height:100%;width:0;background:#3b82f6}
.hctl{position:absolute;left:0;right:0;bottom:0;display:flex;align-items:center;gap:5px;padding:3px 5px;background:linear-gradient(transparent,#000c);z-index:3}
.hctl button{background:none;border:none;color:#fff;cursor:pointer;font-size:13px;padding:0;line-height:1}
.htime{color:#dbe4f0;font-size:10px;font-variant-numeric:tabular-nums;white-space:nowrap}
.hprog2{flex:1;height:5px;min-width:20px;background:#ffffff33;border-radius:3px;cursor:pointer}
.hprog2>i{display:block;height:100%;width:0;background:#3b82f6;border-radius:3px;pointer-events:none}
.badge-f{color:#60a5fa}.badge-r{color:#f0a020}
/* modal */
.modal{position:fixed;inset:0;background:#000a;display:none;align-items:center;justify-content:center;z-index:20;padding:16px}
.modal.on{display:flex}
.sheet{background:var(--card);border:1px solid var(--line);border-radius:14px;max-width:900px;width:100%;max-height:94vh;overflow:auto}
.sheet video{width:100%;display:block;background:#000;border-radius:14px 14px 0 0}
.trim{padding:14px 16px}
.track{position:relative;height:34px;background:#0e1116;border:1px solid var(--line);border-radius:8px;margin:12px 0;cursor:pointer}
.sel{position:absolute;top:0;bottom:0;background:#3b82f655;border-left:2px solid #4ade80;border-right:2px solid #ff4d4f}
.handle{position:absolute;top:-3px;width:14px;height:40px;border-radius:4px;cursor:ew-resize;transform:translateX(-7px)}
.h-start{background:#4ade80}.h-end{background:#ff4d4f}
.playhead{position:absolute;top:0;bottom:0;width:2px;background:#fff}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0}
.row label{font-size:12px;color:var(--dim)}
.row input{background:#0e1116;color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:6px 8px;font-size:13px;width:120px;font-variant-numeric:tabular-nums}
.btn{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font-size:13px;cursor:pointer}
.btn.p{background:var(--acc);border-color:var(--acc)}
.close{float:right;cursor:pointer;color:var(--dim);font-size:22px;padding:4px 8px}
#msg{font-size:13px;color:var(--dim);margin-left:6px}
</style></head><body>
<header>
<h1>🅿️ Dashcam Review</h1>
<span class=tabs><button data-tab=incidents class=on>Incidents</button><button data-tab=library>Library</button></span>
<button id=cfgToggle title="Media folder" style="float:right;background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:8px;padding:5px 11px;cursor:pointer">⚙</button>
<div class=stats id=stats></div>
<div class=bar id=bar style="display:none"><i id=barfill></i></div>
<div id=incFilters class=filters></div>
<div id=incActions class=controls>
 <label style="display:flex;align-items:center;gap:6px"><input type=checkbox id=selallInc> Select all</label>
 <span id=selcountInc style="color:var(--dim);font-size:13px">0 selected</span>
 <button class=btn onclick=reviewSelected()>✓ Mark reviewed</button>
 <button class=btn onclick=delSelectedInc()>🗑 Delete selected</button>
 <label style="display:flex;align-items:center;gap:6px;color:var(--dim);font-size:13px"><input type=checkbox id=hidereviewed> Hide reviewed</label>
</div>
<div id=libControls class=controls style="display:none">
 <select id=fcam><option value=all>Both cameras</option><option value=front>Front</option><option value=rear>Rear</option></select>
 <select id=fkind><option value=all>All types</option><option value=parking>Parking</option><option value=driving>Driving</option><option value=event>Event/locked</option></select>
 <label>from <input type=date id=ffrom></label>
 <label>to <input type=date id=fto></label>
 <select id=fsort><option value=ts_desc>Newest first</option><option value=ts_asc>Oldest first</option><option value=size_desc>Largest</option><option value=size_asc>Smallest</option></select>
 <select id=floc><option value=all>📍 All locations</option><option value=__none__>Unmatched</option></select>
 <button class=btn onclick=geotag()>📍 Tag locations</button>
 <span id=geostatus style="font-size:12px;color:var(--dim)"></span>
</div>
<div id=libActions class=controls style="display:none">
 <label style="display:flex;align-items:center;gap:6px"><input type=checkbox id=selall> Select all</label>
 <span id=selcount style="color:var(--dim);font-size:13px">0 selected</span>
 <button class=btn onclick=delSelected()>🗑 Delete selected</button>
 <button class=btn onclick=cleanCache()>🧹 Clean cache</button>
 <button class=btn onclick=reprocess()>🔄 Reprocess incidents</button>
</div>
</header>
<div id=incView><div class=grid id=grid></div></div>
<div id=libView style="display:none"><div id=libwrap></div></div>

<div class=modal id=modal><div class=sheet>
 <span class=close onclick="closeModal()">✕</span>
 <video id=player controls playsinline></video>
 <div class=trim>
  <div id=cliptitle style="font-size:14px;margin-bottom:4px"></div>
  <div class=row style="justify-content:center">
   <button class=btn onclick="skip(-5)">⏪ 5s</button>
   <button class=btn onclick="player.paused?player.play():player.pause()">⏯</button>
   <button class=btn onclick="skip(5)">5s ⏩</button>
   <span id=timedisp style="margin-left:8px;font-variant-numeric:tabular-nums;color:var(--dim)">0:00.0 / 0:00.0</span>
  </div>
  <div class=track id=track><div class=sel id=sel></div><div class="handle h-start" id=hstart></div><div class="handle h-end" id=hend></div><div class=playhead id=phead></div></div>
  <div class=row>
   <button class=btn onclick="setMark('start')">⇤ Set start = now</button>
   <label>Start</label><input id=instart value="0:00.0">
   <label>End</label><input id=inend value="0:00.0">
   <button class=btn onclick="setMark('end')">Set end = now ⇥</button>
   <button class=btn onclick="playSel()">▶ Play selection</button>
  </div>
  <div class=row>
   <button class="btn p" id=exportBtn onclick="doExport()">⬇ Export & download clip</button>
   <button class=btn onclick="delCurrent()" style="background:#7f1d1d;border-color:#7f1d1d">🗑 Delete clip</button>
   <span id=msg></span>
  </div>
  <div style="font-size:11px;color:var(--dim);margin-top:8px">⌨ &nbsp;←/→ skip 5s &nbsp;·&nbsp; , . nudge 1s &nbsp;·&nbsp; space play/pause &nbsp;·&nbsp; p play selection &nbsp;·&nbsp; [ ] set in/out &nbsp;·&nbsp; e export &nbsp;·&nbsp; r reviewed &nbsp;·&nbsp; del delete &nbsp;·&nbsp; esc close</div>
 </div>
</div></div>

<div class=modal id=cfgModal><div class=sheet style="max-width:660px">
 <span class=close onclick="document.getElementById('cfgModal').classList.remove('on')">✕</span>
 <div class=trim>
  <h3 style="margin:2px 0 12px">Settings</h3>
  <div style="font-size:13px;color:var(--dim);margin-bottom:5px">📁 Media folder</div>
  <div class=row>
   <input id=cfgpath style="flex:1;min-width:180px" placeholder="/Volumes/YourCard/DCIM/Movie">
   <select id=cfgdetect onchange="if(this.value)document.getElementById('cfgpath').value=this.value"><option value="">detected…</option></select>
   <button class=btn onclick=saveCfg()>Save</button>
  </div>
  <div id=cfgstatus style="font-size:12px;color:var(--dim);margin:4px 0 18px"></div>

  <div style="font-size:13px;color:var(--dim);margin-bottom:5px">📍 Tagged locations</div>
  <table style="width:100%"><thead><tr><th>Name</th><th>Latitude</th><th>Longitude</th><th>Radius&nbsp;m</th><th></th></tr></thead><tbody id=loctbody></tbody></table>
  <div class=row style="margin-top:8px">
   <button class=btn onclick=addLocRow()>+ Add location</button>
   <button class="btn p" onclick=saveLocs()>Save locations</button>
   <span id=locstatus style="font-size:12px;color:var(--dim)"></span>
  </div>
  <div style="font-size:11px;color:var(--dim);margin-top:10px">Clips whose recorded GPS falls within a location's radius get tagged with its name (Home, Work, …). Requires GPS metadata embedded in the clips — status is shown after a scan.</div>
 </div>
</div></div>
<script>
const TAGDEF={person_at:'🔴 Person at car',person_near:'🟠 Person near',vehicle_near:'🚗 Vehicle',animal:'🐾 Animal',cyclist:'🚲 Cyclist',motorcycle:'🏍 Motorcycle'};
let tab='incidents', tag='all';
document.getElementById('cfgToggle').addEventListener('click',()=>{document.getElementById('cfgModal').classList.add('on');loadCfg();});
async function loadCfg(){const c=await (await fetch('/api/config')).json();
 document.getElementById('cfgpath').value=c.media_root||'';
 document.getElementById('cfgdetect').innerHTML='<option value="">detected…</option>'+(c.detected||[]).map(d=>`<option value="${d}">${d}</option>`).join('');
 document.getElementById('cfgstatus').innerHTML=(c.exists?'✓ active: ':'⚠ not found: ')+c.active;
 renderLocs(c.locations||[]);}
function locRow(L){L=L||{name:'',lat:'',lon:'',radius:150};
 return `<tr>
  <td><input class=lname value="${L.name||''}" placeholder="Home" style="width:100%"></td>
  <td><input class=llat value="${(L.lat??'')}" placeholder="42.6977" style="width:100px"></td>
  <td><input class=llon value="${(L.lon??'')}" placeholder="23.3219" style="width:100px"></td>
  <td><input class=lrad value="${(L.radius??150)}" style="width:64px"></td>
  <td><button class=btn onclick="this.closest('tr').remove()">✕</button></td></tr>`;}
function renderLocs(locs){document.getElementById('loctbody').innerHTML=(locs||[]).map(locRow).join('');}
function addLocRow(){document.getElementById('loctbody').insertAdjacentHTML('beforeend',locRow(null));}
async function saveLocs(){
 const locs=[...document.querySelectorAll('#loctbody tr')].map(tr=>({
  name:tr.querySelector('.lname').value, lat:tr.querySelector('.llat').value,
  lon:tr.querySelector('.llon').value, radius:tr.querySelector('.lrad').value
 })).filter(L=>L.lat!==''&&L.lon!=='');
 const r=await (await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({locations:locs})})).json();
 document.getElementById('locstatus').textContent='✓ saved '+((r.locations||[]).length)+' location(s)';
 renderLocs(r.locations||[]);fillLocFilter();if(tab==='library')loadLib();}
async function saveCfg(){const p=document.getElementById('cfgpath').value.trim();
 const r=await (await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({media_root:p})})).json();
 document.getElementById('cfgstatus').innerHTML=(r.exists?'✓ saved · active: ':'⚠ saved but folder not found: ')+r.active;
 tab==='incidents'?loadInc(true):loadLib();}
function fmt(iso){if(!iso)return'';const d=new Date(iso);return d.toLocaleString(undefined,{weekday:'short',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});}
function tc(s){s=Math.max(0,s||0);const m=Math.floor(s/60),ss=(s-m*60);return m+':'+ss.toFixed(1).padStart(4,'0');}
function ptc(v){if(v==null)return 0;v=(''+v).trim();if(v.includes(':')){const p=v.split(':');return parseInt(p[0]||0)*60+parseFloat(p[1]||0);}return parseFloat(v)||0;}

/* ---- tabs ---- */
document.querySelector('.tabs').addEventListener('click',e=>{
 if(!e.target.dataset.tab)return;tab=e.target.dataset.tab;
 document.querySelectorAll('.tabs button').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
 const inc=tab==='incidents';
 incView.style.display=inc?'':'none';libView.style.display=inc?'none':'';
 incFilters.style.display=inc?'':'none';incActions.style.display=inc?'flex':'none';
 libControls.style.display=inc?'none':'flex';libActions.style.display=inc?'none':'flex';
 bar.style.display='none';
 if(inc){loadInc();}else{fillLocFilter();pollGeo();loadLib();}
});

/* ---- incidents ---- */
function chips(t){return t.map(x=>`<span class=chip>${TAGDEF[x]||x}</span>`).join('');}
let incLoaded=false;
async function loadInc(renderGrid=true){
 const st=await (await fetch('/api/stats')).json();window.__running=st.running;
 let ind;
 if(st.running){const p=st.scan_processed||0,t=st.scan_total||0,eta=(st.eta_min!=null)?` · ~${Math.round(st.eta_min)} min left`:'';
  ind=`<span class=live><span class=dot></span>Scanning ${p}/${t}${eta}</span>`;if(tab==='incidents'){bar.style.display='block';barfill.style.width=(t?100*p/t:0)+'%';}}
 else{ind='<span class=done>✓ Scan complete</span>';if(tab==='incidents')bar.style.display='none';}
 stats.innerHTML=`${st.total} flagged · ${st.processed} scanned &nbsp;·&nbsp; ${ind}`;
 if(!incFilters.dataset.b){let h=`<button data-t=all class=on>All (${st.total})</button>`;
  for(const t of Object.keys(TAGDEF))h+=`<button data-t=${t}>${TAGDEF[t]} (${st.tags[t]||0})</button>`;
  incFilters.innerHTML=h;incFilters.dataset.b=1;}
 else{incFilters.querySelector('[data-t=all]').textContent=`All (${st.total})`;
  for(const t of Object.keys(TAGDEF)){const b=incFilters.querySelector(`[data-t=${t}]`);if(b)b.textContent=`${TAGDEF[t]} (${st.tags[t]||0})`;}}
 if(!renderGrid)return;
 const ev=await (await fetch('/api/events?tag='+tag)).json();
 const hide=document.getElementById('hidereviewed').checked;
 const list=hide?ev.filter(e=>!e.reviewed):ev;
 grid.innerHTML=list.length?list.map(e=>`<div class="card${e.reviewed?' reviewed':''}">
   <div class=thumbwrap>
    <input type=checkbox class=selbox data-rel="${e.rel}" data-clip="${e.clip}" onclick="event.stopPropagation();boxClick(event,this)">
    <img loading=lazy src="/thumb/${e.clip}" data-clip="${e.clip}" data-rel="${e.rel}" data-ts="${e.ts}" data-peak="${e.peak_sec||0}" onmouseenter="hoverInc(this)" onmouseleave="hoverStop(this)" onclick="playInc(this)">
   </div>
   <div class=meta><div class=chips>${chips(e.tags)}${e.reviewed?'<span class="chip revchip">✓ Reviewed</span>':''}</div>
    <div class=time>${fmt(e.ts)}</div>
    <button class="btn rev${e.reviewed?' on':''}" onclick="toggleReview('${e.clip}',this)">${e.reviewed?'✓ Reviewed':'Mark reviewed'}</button>
   </div></div>`).join(''):'<div class=empty>Nothing here for this filter.</div>';
 incLoaded=true;lastIdx['#incView']=null;updateSelCountInc();
}
function checkedInc(){return [...document.querySelectorAll('#incView .selbox:checked')];}
function updateSelCountInc(){const el=document.getElementById('selcountInc');if(el)el.textContent=checkedInc().length+' selected';}
document.getElementById('selallInc').addEventListener('change',function(){
 document.querySelectorAll('#incView .selbox').forEach(b=>b.checked=this.checked);lastIdx['#incView']=null;updateSelCountInc();});
document.getElementById('hidereviewed').addEventListener('change',()=>loadInc(true));
function hoverInc(img){hoverPlay(img,'/clip/'+img.dataset.clip,'',parseFloat(img.dataset.peak)||0);}
async function toggleReview(clip,btn){const on=btn.classList.contains('on');
 await fetch('/api/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clips:[clip],reviewed:on?0:1})});loadInc(true);}
async function reviewSelected(){const cs=checkedInc().map(b=>b.dataset.clip);if(!cs.length){alert('Nothing selected');return;}
 await fetch('/api/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clips:cs,reviewed:1})});loadInc(true);}
async function delSelectedInc(){const rels=checkedInc().map(b=>b.dataset.rel).filter(Boolean);if(!rels.length){alert('Nothing selected');return;}
 if(!confirm(`Permanently delete ${rels.length} clip(s) from the SD card? This cannot be undone.`))return;
 await fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:rels})});loadInc(true);}
function delRels(rels){if(!rels.length)return;
 if(!confirm(`Permanently delete ${rels.length} clip(s) from the SD card? This cannot be undone.`))return;
 fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:rels})}).then(()=>{HOVER=null;tab==='incidents'?loadInc(true):loadLib();});}
function delActiveTab(){let rels=(tab==='incidents')?checkedInc().map(b=>b.dataset.rel).filter(Boolean):[...SEL];
 if(!rels.length&&HOVER&&HOVER.rel)rels=[HOVER.rel];
 if(!rels.length){alert('Select clips (or hover one) first, then press Delete');return;}
 delRels(rels);}
function delCurrent(){if(!CUR||!CUR.rel)return;
 if(!confirm('Permanently delete this clip from the SD card? This cannot be undone.'))return;
 fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:[CUR.rel]})}).then(()=>{closeModal();tab==='incidents'?loadInc(true):loadLib();});}
function playInc(img){openClip({rel:img.dataset.rel,name:img.dataset.clip,ts:img.dataset.ts,peak:parseFloat(img.dataset.peak)||0});}
incFilters.addEventListener('click',e=>{if(e.target.dataset.t){tag=e.target.dataset.t;
 document.querySelectorAll('#incFilters button').forEach(b=>b.classList.toggle('on',b===e.target));loadInc();}});

/* ---- library ---- */
async function loadLib(){
 const q=new URLSearchParams({cam:fcam.value,kind:fkind.value,frm:ffrom.value,to:fto.value,sort:fsort.value,loc:floc.value});
 const r=await (await fetch('/api/clips?'+q)).json();
 if(r.error){libwrap.innerHTML=`<div class=empty>${r.error}</div>`;stats.textContent='';return;}
 stats.innerHTML=`${r.count} clips`;
 SEL.clear();lastIdx['#libView']=null;const sa=document.getElementById('selall');if(sa)sa.checked=false;updateSelCount();
 libwrap.innerHTML=`<table><thead><tr><th></th><th>Preview</th><th>When</th><th>Cam</th><th>Type</th><th>Location</th><th>Size</th><th>File</th></tr></thead><tbody>`+
  r.clips.map(c=>`<tr class=clip onclick='openClip(${JSON.stringify(c)})'>
   <td><input type=checkbox class=selbox data-rel="${c.rel}" onclick="event.stopPropagation();boxClick(event,this)"></td>
   <td><img class=thumb loading=lazy src="/api/rawthumb?path=${encodeURIComponent(c.rel)}" data-rel="${c.rel}" onmouseenter="hoverPreview(this)" onmouseleave="hoverStop(this)"></td>
   <td>${fmt(c.ts)||c.name}</td>
   <td class="${c.cam==='front'?'badge-f':'badge-r'}">${c.cam==='front'?'▲ Front':'▼ Rear'}</td>
   <td>${c.location?('<span class=chip revchip>📍 '+c.location+'</span>'):(c.located?'<span style="color:var(--dim)">—</span>':'')}</td>
   <td><span class=pill>${c.kind}</span></td><td>${c.size_mb} MB</td>
   <td style="color:var(--dim)">${c.name}</td></tr>`).join('')+`</tbody></table>`;
}
['fcam','fkind','ffrom','fto','fsort','floc'].forEach(id=>document.getElementById(id).addEventListener('change',loadLib));
async function fillLocFilter(){const c=await (await fetch('/api/config')).json();
 const cur=floc.value;floc.innerHTML='<option value=all>📍 All locations</option><option value=__none__>Unmatched</option>'+
  (c.locations||[]).map(L=>`<option value="${L.name}">${L.name}</option>`).join('');floc.value=cur;}
let geoTimer=null;
async function geotag(){await fetch('/api/geotag',{method:'POST'});pollGeo();}
async function pollGeo(){const s=await (await fetch('/api/geotag')).json();
 const el=document.getElementById('geostatus');
 if(s.running){el.textContent=`tagging ${s.done}/${s.total} · ${s.found} located`;
  if(!geoTimer)geoTimer=setInterval(pollGeo,1500);}
 else{if(geoTimer){clearInterval(geoTimer);geoTimer=null;el.textContent=`✓ done · ${s.found} located`;loadLib();}
  else if(s.total)el.textContent=`✓ ${s.found}/${s.total} located`;}}

/* ---- selection + hover preview + actions ---- */
let SEL=new Set();let lastIdx={'#libView':null,'#incView':null};
function updateSelCount(){const el=document.getElementById('selcount');if(el)el.textContent=SEL.size+' selected';}
function syncSel(scope){const boxes=[...document.querySelectorAll(scope+' .selbox')];
 if(scope==='#libView'){SEL.clear();boxes.forEach(b=>{if(b.checked)SEL.add(b.dataset.rel);});updateSelCount();}
 else updateSelCountInc();}
function boxClick(e,box){const scope=box.closest('#libView')?'#libView':'#incView';
 const boxes=[...document.querySelectorAll(scope+' .selbox')];const idx=boxes.indexOf(box);
 if(e.shiftKey&&lastIdx[scope]!=null){const a=Math.min(lastIdx[scope],idx),b=Math.max(lastIdx[scope],idx);
  for(let i=a;i<=b;i++)boxes[i].checked=box.checked;try{window.getSelection().removeAllRanges();}catch(_){}}
 lastIdx[scope]=idx;syncSel(scope);}
document.getElementById('selall').addEventListener('change',function(){
 document.querySelectorAll('#libView .selbox').forEach(b=>b.checked=this.checked);lastIdx['#libView']=null;syncSel('#libView');});
let HOVER=null, ACTIVE_HOVER=null;
function skipV(v,s){if(v)v.currentTime=Math.max(0,Math.min(v.duration||0,v.currentTime+s));}
function hoverPlay(img,src,cls,seek){
 if(ACTIVE_HOVER)hoverStop(ACTIVE_HOVER);   // only one preview streams at a time
 const wrap=document.createElement('div');wrap.style.position='relative';wrap.style.display=cls?'inline-block':'block';wrap.style.lineHeight=0;
 const v=document.createElement('video');v.className=cls;v.muted=v.loop=v.playsInline=true;v.src=src;v.style.cursor='pointer';
 const ctl=document.createElement('div');ctl.className='hctl';
 const bk=document.createElement('button');bk.textContent='⏪';bk.onclick=e=>{e.stopPropagation();skipV(v,-5);};
 const fw=document.createElement('button');fw.textContent='⏩';fw.onclick=e=>{e.stopPropagation();skipV(v,5);};
 const tm=document.createElement('span');tm.className='htime';tm.textContent='0:00 / 0:00';
 const pb=document.createElement('div');pb.className='hprog2';const pi=document.createElement('i');pb.appendChild(pi);
 pb.onclick=e=>{e.stopPropagation();const r=pb.getBoundingClientRect();v.currentTime=Math.max(0,Math.min(1,(e.clientX-r.left)/r.width))*(v.duration||0);};
 ctl.appendChild(bk);ctl.appendChild(fw);ctl.appendChild(tm);ctl.appendChild(pb);
 v.ontimeupdate=()=>{const d=v.duration||0;if(d){pi.style.width=(100*v.currentTime/d)+'%';tm.textContent=tc(v.currentTime)+' / '+tc(d);}};
 v.onloadedmetadata=()=>{try{v.currentTime=(seek!=null)?seek:Math.min(2,(v.duration||3)/3);}catch(e){}v.play().catch(()=>{});};
 v.onclick=()=>{const i=wrap._img;hoverStop(wrap);i.click();};
 wrap.appendChild(v);wrap.appendChild(ctl);wrap._img=img;
 wrap.addEventListener('mouseleave',()=>hoverStop(wrap));
 HOVER={v:v,clip:img.dataset.clip,rel:img.dataset.rel};ACTIVE_HOVER=wrap;
 img.replaceWith(wrap);
}
function hoverPreview(img){hoverPlay(img,'/api/raw?path='+encodeURIComponent(img.dataset.rel),'thumb',null);}
function hoverStop(w){if(w&&w._img){const v=w.querySelector('video');if(v){try{v.pause();v.removeAttribute('src');v.load();}catch(e){}}w.replaceWith(w._img);}HOVER=null;if(ACTIVE_HOVER===w)ACTIVE_HOVER=null;}
function hoverReview(clip){if(!clip)return;HOVER=null;
 fetch('/api/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clips:[clip],reviewed:1})}).then(()=>{if(tab==='incidents')loadInc(true);});}
document.addEventListener('keydown',e=>{
 if(modal.classList.contains('on'))return;
 if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT')return;
 if(e.key==='Delete'||e.key==='Backspace'){delActiveTab();e.preventDefault();return;}
 if(!HOVER)return;const k=e.key,v=HOVER.v;
 if(k==='ArrowLeft'){skipV(v,-5);}else if(k==='ArrowRight'){skipV(v,5);}
 else if(k===','){skipV(v,-1);}else if(k==='.'){skipV(v,1);}
 else if(k===' '){v.paused?v.play():v.pause();}
 else if(k==='r'||k==='R'){hoverReview(HOVER.clip);}
 else return;
 e.preventDefault();});
async function delSelected(){if(!SEL.size){alert('Nothing selected');return;}
 if(!confirm(`Permanently delete ${SEL.size} clip(s) from the SD card? This cannot be undone.`))return;
 const r=await (await fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:[...SEL]})})).json();
 const n=(r.deleted||[]).length;SEL.clear();loadLib();
 if(r.failed&&r.failed.length)alert(`Deleted ${n}. ${r.failed.length} failed: `+r.failed.map(f=>f.error).join(', '));}
async function cleanCache(){const r=await (await fetch('/api/clean',{method:'POST'})).json();
 alert(`Cleared ${r.removed} cached thumbnails (${r.freed_mb} MB).`);}
async function reprocess(){if(!confirm('Re-scan ALL parking clips for incidents? This resets current incident results.'))return;
 await fetch('/api/reprocess',{method:'POST'});alert('Reprocessing started — open the Incidents tab to watch progress.');}

/* ---- player + trimmer ---- */
let CUR=null, START=0, END=0, DUR=0;
function openClip(c){CUR=c;
 cliptitle.textContent=(c.name)+'  ·  '+(fmt(c.ts)||'');
 player.src='/api/raw?path='+encodeURIComponent(c.rel);
 START=0;END=0;DUR=0;msg.textContent='';
 modal.classList.add('on');
 player.onloadedmetadata=()=>{DUR=player.duration||45;END=DUR;
  if(c.peak){try{player.currentTime=Math.max(0,c.peak-2);}catch(e){}}refresh();};
}
function closeModal(){modal.classList.remove('on');player.pause();player.src='';}
function refresh(){
 instart.value=tc(START);inend.value=tc(END);
 const a=DUR?100*START/DUR:0,b=DUR?100*END/DUR:100;
 sel.style.left=a+'%';sel.style.width=Math.max(0,b-a)+'%';
 hstart.style.left=a+'%';hend.style.left=b+'%';
}
function setMark(w){if(w==='start')START=player.currentTime;else END=player.currentTime;
 if(END<START){if(w==='start')END=START;else START=END;}refresh();}
instart.addEventListener('change',()=>{START=Math.min(ptc(instart.value),DUR);refresh();});
inend.addEventListener('change',()=>{END=Math.min(ptc(inend.value),DUR);refresh();});
function playSel(){player.currentTime=START;player.play();
 const iv=setInterval(()=>{if(player.currentTime>=END||player.paused){player.pause();clearInterval(iv);}},60);}
function skip(s){if(!player.src)return;player.currentTime=Math.max(0,Math.min(player.duration||0,player.currentTime+s));}
player.addEventListener('timeupdate',()=>{phead.style.left=(DUR?100*player.currentTime/DUR:0)+'%';
 const td=document.getElementById('timedisp');if(td)td.textContent=tc(player.currentTime)+' / '+tc(DUR||player.duration||0);});
document.addEventListener('keydown',e=>{if(!modal.classList.contains('on'))return;
 if(e.target.tagName==='INPUT')return; // don't hijack typing in the timecode fields
 const k=e.key;
 if(k==='ArrowLeft'){skip(-5);}
 else if(k==='ArrowRight'){skip(5);}
 else if(k===','){skip(-1);}
 else if(k==='.'){skip(1);}
 else if(k===' '){player.paused?player.play():player.pause();}
 else if(k==='['){setMark('start');}
 else if(k===']'){setMark('end');}
 else if(k==='e'||k==='E'){doExport();}
 else if(k==='p'||k==='P'){playSel();}
 else if(k==='r'||k==='R'){markReviewedCurrent();}
 else if(k==='Delete'||k==='Backspace'){delCurrent();}
 else if(k==='Escape'){closeModal();return;}
 else return;
 e.preventDefault();});
/* drag handles */
function drag(handle,which){handle.addEventListener('pointerdown',e=>{e.preventDefault();
 const move=ev=>{const rect=track.getBoundingClientRect();let f=(ev.clientX-rect.left)/rect.width;f=Math.max(0,Math.min(1,f));
  const t=f*DUR;if(which==='start')START=Math.min(t,END);else END=Math.max(t,START);player.currentTime=t;refresh();};
 const up=()=>{document.removeEventListener('pointermove',move);document.removeEventListener('pointerup',up);};
 document.addEventListener('pointermove',move);document.addEventListener('pointerup',up);});}
drag(hstart,'start');drag(hend,'end');
track.addEventListener('click',e=>{if(e.target.classList.contains('handle'))return;
 const rect=track.getBoundingClientRect();player.currentTime=Math.max(0,Math.min(1,(e.clientX-rect.left)/rect.width))*DUR;});
async function markReviewedCurrent(){if(!CUR||!CUR.name)return;
 await fetch('/api/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clips:[CUR.name],reviewed:1})});
 msg.textContent='✓ marked reviewed';if(tab==='incidents')loadInc(true);}
async function doExport(){if(!CUR)return;if(END<=START){msg.textContent='end must be after start';return;}
 exportBtn.disabled=true;msg.textContent='⏳ exporting…';
 try{const r=await (await fetch('/api/export',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({path:CUR.rel,start:START,end:END})})).json();
  if(r.url){msg.innerHTML=`✓ ${r.size_mb} MB — <a href="${r.url}" download style="color:#60a5fa">download</a>`;
   const a=document.createElement('a');a.href=r.url;a.download=r.name;a.click();}
  else msg.textContent='error: '+(r.error||'failed');
 }catch(e){msg.textContent='error: '+e;}
 exportBtn.disabled=false;}

/* boot + poll (incidents live during scan) */
(function tick(){(tab==='incidents'?loadInc(window.__running||!incLoaded):Promise.resolve()).finally(()=>setTimeout(tick,window.__running?4000:15000));})();
</script></body></html>"""

#!/usr/bin/env python3
"""
Parking incident detector (multi-category + tags).
Scans dashcam parking clips, runs YOLO, tags each clip with WHAT was near the car
(person / vehicle / animal / cyclist / motorcycle), ranks by proximity, thumbnails.
Results -> SQLite the dashboard reads. Resumable + incremental.
"""
import glob, sqlite3, json, cv2, datetime, argparse, time
from pathlib import Path
from ultralytics import YOLO

BASE = Path.home() / "dashcam"
DB = BASE / "data" / "events.db"
THUMBS = BASE / "thumbs"
STATUS = BASE / "data" / "status.json"
for d in (BASE / "data", THUMBS):
    d.mkdir(parents=True, exist_ok=True)


def write_status(**kw):
    kw["updated_at"] = datetime.datetime.now().isoformat()
    try:
        STATUS.write_text(json.dumps(kw))
    except Exception:
        pass

# YOLO(COCO) class -> our category. Birds excluded (too noisy: they fly through constantly).
CAT = {
    "person": "person",
    "car": "vehicle", "truck": "vehicle", "bus": "vehicle",
    "motorcycle": "motorcycle", "bicycle": "cyclist",
    "dog": "animal", "cat": "animal", "horse": "animal",
    "sheep": "animal", "cow": "animal", "bear": "animal",
}
CATS = ["person", "vehicle", "motorcycle", "cyclist", "animal"]
# "near enough to matter" bbox-area fraction, per category
NEAR = {"person": 0.015, "vehicle": 0.12, "motorcycle": 0.04, "cyclist": 0.02, "animal": 0.010}
# min sampled frames the thing must be *near* for (kills passing traffic / single-frame blips)
MINF = {"person": 2, "vehicle": 6, "motorcycle": 3, "cyclist": 3, "animal": 2}
PERSON_AT = 0.030  # person basically touching the car
# thumbnail: pick the frame maximizing this weighting of the closest thing
WEIGHT = {"person": 3.0, "animal": 2.5, "cyclist": 1.8, "motorcycle": 1.8, "vehicle": 1.0}

LABEL = {"person_at": "Person AT car", "person_near": "Person nearby",
         "vehicle_near": "Vehicle close", "animal": "Animal",
         "cyclist": "Cyclist", "motorcycle": "Motorcycle"}


def init_db():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS events(
        clip TEXT PRIMARY KEY, ts TEXT, cam TEXT, score REAL, level TEXT,
        tags TEXT, reason TEXT, maxima TEXT, peak_sec REAL, thumb TEXT,
        counts TEXT, src TEXT, processed_at TEXT, reviewed INTEGER DEFAULT 0)""")
    con.execute("CREATE TABLE IF NOT EXISTS processed(clip TEXT PRIMARY KEY)")
    con.commit()
    return con


def parse_ts(name):
    try:
        return datetime.datetime.strptime(name.split("_P")[0], "%Y_%m%d_%H%M%S")
    except Exception:
        return None


def scan(path, model, sample_fps):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return None
    fps = cap.get(cv2.CAP_PROP_FPS) or 60
    W = cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1
    H = cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1
    step = max(1, int(round(fps / sample_fps)))
    counts = {}
    maxarea = {c: 0.0 for c in CATS}      # biggest bbox seen per category
    nearframes = {c: 0 for c in CATS}     # sampled frames where category was "near"
    peak_val, peak_sec, peak_frame = -1.0, 0.0, None
    i = 0
    while True:
        if not cap.grab():
            break
        if i % step == 0:
            ok, frame = cap.retrieve()
            if ok:
                res = model.predict(frame, verbose=False, imgsz=640, conf=0.35)[0]
                frame_area = {c: 0.0 for c in CATS}  # max area per category THIS frame
                for b in res.boxes:
                    name = model.names[int(b.cls)]
                    cat = CAT.get(name)
                    if cat:
                        w, h = float(b.xywh[0][2]), float(b.xywh[0][3])
                        area = (w * h) / (W * H)
                        counts[name] = counts.get(name, 0) + 1
                        frame_area[cat] = max(frame_area[cat], area)
                for c in CATS:
                    if frame_area[c] > maxarea[c]:
                        maxarea[c] = frame_area[c]
                    if frame_area[c] >= NEAR[c]:
                        nearframes[c] += 1
                val = sum(frame_area[c] * WEIGHT[c] for c in CATS)
                if val > peak_val:
                    peak_val, peak_sec, peak_frame = val, i / fps, frame.copy()
        i += 1
    cap.release()
    return dict(W=W, H=H, counts=counts, maxarea=maxarea, nearframes=nearframes,
                peak_sec=peak_sec, peak_frame=peak_frame)


def classify(s):
    """Return (score, level, tags, reason) or None to discard."""
    ma, nf = s["maxarea"], s["nearframes"]
    tags = []
    if ma["person"] >= PERSON_AT:
        tags.append("person_at")
    elif nf["person"] >= MINF["person"]:
        tags.append("person_near")
    if nf["vehicle"] >= MINF["vehicle"]:
        tags.append("vehicle_near")
    if nf["animal"] >= MINF["animal"]:
        tags.append("animal")
    if nf["cyclist"] >= MINF["cyclist"]:
        tags.append("cyclist")
    if nf["motorcycle"] >= MINF["motorcycle"]:
        tags.append("motorcycle")
    if not tags:
        return None
    # score = weighted proximity of the closest thing; level for the summary badge
    score = round(sum(ma[c] * WEIGHT[c] for c in CATS), 4)
    level = "high" if ("person_at" in tags or "animal" in tags) else "medium"
    reason = "; ".join(LABEL[t] for t in tags)
    return score, level, tags, reason


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="/Volumes/Untitled/DCIM/Movie/Parking")
    ap.add_argument("--cam", default="PF")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sample-fps", type=float, default=2.0)
    ap.add_argument("--device", default="mps")
    args = ap.parse_args()

    con = init_db()
    model = YOLO("yolo11n.pt")
    try:
        model.to(args.device)
    except Exception as e:
        print("MPS unavailable, CPU:", e)

    done = {r[0] for r in con.execute("select clip from processed")}
    clips = sorted(glob.glob(f"{args.src}/*_{args.cam}.MP4"))
    if args.limit:
        clips = clips[:args.limit]
    todo = [c for c in clips if Path(c).name not in done]
    total = len(clips)
    base_done = len(done)
    print(f"{total} {args.cam} clips, {len(todo)} to process", flush=True)
    started = datetime.datetime.now().isoformat()
    write_status(running=True, total=total, processed=base_done, flagged=0,
                 eta_min=None, started_at=started)

    t0, flagged = time.time(), 0
    try:
      for n, path in enumerate(todo, 1):
        name = Path(path).name
        s = scan(path, model, args.sample_fps)
        if s is not None:
            cls = classify(s)
            if cls:
                score, level, tags, reason = cls
                thumb = ""
                if s["peak_frame"] is not None:
                    fr = s["peak_frame"]; h, w = fr.shape[:2]
                    tp = THUMBS / (name + ".jpg")
                    cv2.imwrite(str(tp), cv2.resize(fr, (640, int(h * 640 / w))),
                                [cv2.IMWRITE_JPEG_QUALITY, 82])
                    thumb = tp.name
                ts = parse_ts(name)
                con.execute("insert or replace into events (clip,ts,cam,score,level,tags,reason,maxima,peak_sec,thumb,counts,src,processed_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (name, ts.isoformat() if ts else "", args.cam, score, level,
                     json.dumps(tags), reason, json.dumps({k: round(v, 4) for k, v in s["maxarea"].items()}),
                     s["peak_sec"], thumb, json.dumps(s["counts"]), str(path),
                     datetime.datetime.now().isoformat()))
                flagged += 1
                print(f"[{n}/{len(todo)}] FLAG {level} [{','.join(tags)}]: {name}", flush=True)
        con.execute("insert or ignore into processed values(?)", (name,))
        con.commit()
        if n % 10 == 0:
            rate = n / (time.time() - t0)
            eta = (len(todo) - n) / rate / 60 if rate else 0
            write_status(running=True, total=total, processed=base_done + n,
                         flagged=flagged, eta_min=round(eta, 1), started_at=started)
            if n % 25 == 0:
                print(f"  ...{n}/{len(todo)} {rate:.1f}/s ETA {eta:.0f}min flagged={flagged}", flush=True)

      tot = con.execute("select count(*) from events").fetchone()[0]
      print(f"DONE. flagged {flagged} this run, {tot} total", flush=True)
    finally:
      final_flagged = con.execute("select count(*) from events").fetchone()[0]
      write_status(running=False, total=total, processed=base_done + len(todo),
                   flagged=final_flagged, eta_min=0, started_at=started)


if __name__ == "__main__":
    main()

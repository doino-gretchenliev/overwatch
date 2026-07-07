# Overwatch

Local, private dashcam review for **parked-car incidents**. Point it at your dashcam SD card and it uses on-device object detection (YOLO) to sift thousands of motion-triggered parking clips down to the handful that actually matter — where a **person approached your car, another vehicle parked tight against it, or an animal wandered up** — then gives you a web dashboard to review, tag, trim, and export clips.

No cloud, no accounts, no uploads. Everything runs on your own machine.

## Why

Dashcams in parking mode trigger on *any* motion — wind, shadows, passing traffic — so a single card can hold **thousands** of 45-second clips. Nobody watches those. Overwatch runs each clip through YOLO, measures how close people/vehicles get (bounding-box area ≈ proximity), and keeps only the genuinely interesting ones, ranked worst-first.

## Features

**Incidents tab**
- YOLO scan of parking-mode clips; keeps person/vehicle/animal-near-car events, discards wind/shadows/distant traffic
- Per-clip tags: person at car / person near / vehicle / animal / cyclist / motorcycle — filterable with live counts
- Live scan progress + ETA
- Hover to preview (with scrub bar, ±5s, time), click for the full player
- One-click **Mark reviewed** (+ bulk), **Hide reviewed** filter, delete

**Library tab**
- Browse **all** raw clips; filter by camera (front/rear), type (parking/driving/event), date; sort
- Lazy thumbnails; hover-to-preview
- Full player with **in/out markers** (drag or type timecodes) and **ffmpeg export** — download a trimmed clip

**Throughout**
- Keyboard-driven: `←/→` ±5s, `,/.` ±1s, `space` play, `[ ]` set in/out, `p` play selection, `e` export, `r` mark reviewed, `del` delete, `esc` close
- Multi-select with shift-click ranges + select-all
- Deletes clips straight from the card (clears read-only/locked flags on protected clips first)

## Requirements

- Python 3.9+
- Apple Silicon Mac recommended (YOLO runs on the GPU via MPS); CPU works too
- A dashcam that records to an SD card under `DCIM/Movie/` with `_F`/`_R` (front/rear) and `_PF`/`_PR` (parking-mode) filename suffixes and `YYYY_MMDD_HHMMSS` timestamps

## Install

```sh
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

ffmpeg is bundled via `imageio-ffmpeg` — no separate install needed.

## Run

1. Insert the dashcam SD card (it mounts under `/Volumes/…`).
2. Start the dashboard:
   ```sh
   ./venv/bin/uvicorn server:app --host 0.0.0.0 --port 8900
   ```
3. Open `http://<host>:8900`. Click **⚙** to set the **Media folder** if it isn't auto-detected (defaults to `/Volumes/<card>/DCIM/Movie`).
4. Scan for incidents — hit **🔄 Reprocess** in the UI, or from the CLI:
   ```sh
   ./venv/bin/python process.py --src "/Volumes/<card>/DCIM/Movie/Parking"
   ```

## Tuning detection

The sensitivity thresholds live in `process.py` as the `NEAR`, `MINF`, and `PERSON_AT` dicts (bounding-box area fractions and minimum frame counts). Loosen to catch more, tighten to reduce noise, then reprocess. Birds are excluded from animals by default (they trigger constantly).

## Notes & caveats

- **No authentication.** The dashboard is open to anyone on the network and can delete files. Run it only on a trusted LAN; add auth before exposing it to the internet.
- **Deletes are permanent** (there is no Trash on the card) and bulk delete acts on your whole selection — be deliberate with *Select all*.
- Camera coverage is whatever the dashcam sees: a front unit catches approaches from the front, a rear unit from behind. Someone at a side door may be at the frame edge.

## How it works (short version)

`process.py` samples each clip at ~2 fps, runs YOLOv11n, and for each frame records the largest person/vehicle/animal bounding box. A box that fills a big fraction of the frame = something close to the car; a tiny box = a distant passer-by. Clips crossing the proximity + persistence thresholds are flagged, tagged, thumbnailed, and written to a small SQLite DB. `server.py` serves the dashboard and streams/trims clips with ffmpeg.

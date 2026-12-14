# Ambilight Server — Project Guide

> A Raspberry Pi-based "Ambilight" (TV bias lighting) system. It captures the TV screen
> with a pan/tilt camera, processes each frame, and broadcasts the resulting LED colors
> over UDP to LED-strip clients (e.g. an ESP32 Ambilight client and an "Audiobox").
> It also automates TV/PS5 power via WebOS + Wake-on-LAN.

## 1. Project Overview

**Purpose:** Mirror the colors of a TV onto LED strips around it for "ambient" lighting,
and automate TV/PS5 power state.

**Target hardware (server side):**
- Raspberry Pi 4 (64-bit Raspberry Pi OS)
- Pimoroni Pan-Tilt Hat + Camera Module V2
- LG WebOS TV (controlled over the network)
- A PS5 (for power-state automation)

**Key technologies:**
- Python 3 (in a venv created with `--system-site-packages` so it can use `picamera2`/`libcamera`).
- `picamera2` / `libcamera` — camera capture.
- `opencv` (OpenCV, installed via `apt`, NOT pip) — image processing.
- `numpy` — array math (pinned `<2.0`).
- `pantilthat` — Pan-Tilt motor control.
- `protobuf` — on-the-wire message serialization.
- `pywebostv` — LG WebOS TV control.
- `matplotlib` — interactive ROI calibration preview.
- systemd — service management / auto-start.
- NTP — message timestamping for client sync.

**High-level architecture:**
- `ambilight.py` is the main entry point. It runs a multi-process pipeline:
  a camera-capture process, a TV-status process, and a main process that does the
  image processing + serves LED data.
- `AmbilightServer.py` is a UDP broadcast server that discovers LED clients, keeps a
  heartbeat-tracked client table, and sends serialized LED data + NTP timestamps.
- `TV.py` controls the LG WebOS TV (power via WOL, source switching).
- `ps5_status.py` is a separate service that polls PS5 power and drives TV on/off.

## 2. Getting Started

### Prerequisites
- Raspberry Pi 4 with 64-bit Raspberry Pi OS.
- Pimoroni Pan-Tilt Hat + Camera Module V2 wired up.
- I2C enabled (required by the Pan-Tilt Hat).
- An LG WebOS TV and a PS5 on the network.
- An LED client implementing the protobuf Ambilight protocol.

### Installation (on the Pi)
```
# 1. Update OS
sudo apt update && sudo apt upgrade

# 2. Install OpenCV via apt (do NOT use pip — causes Qt conflicts)
sudo apt install -y python3-opencv

# 3. Clone the repo to /home/pi/repos/ambilight-server
# 4. Create + activate a venv WITH system site packages
python3 -m venv --system-site-packages env
source activate env/bin/activate

# 5. Install requirements
python3 -m pip install -r src/requirements.txt

# 6. Enable I2C for the pan-tilt hat
sudo raspi-config nonint do_i2c 0
```

### Calibration (one-time, requires X-forwarding)
```
ssh -X raspberrypi.local
python3 src/setup_camera.py
```
This opens a Qt preview, lets you pan/tilt the head, select the TV region of interest
(ROI), and writes the values to `src/setup.json`.

### Running the services
The project ships two systemd unit files in `services/`:
```
sudo cp services/ambilight.service    /etc/systemd/system/
sudo cp services/ps5-status.service   /etc/systemd/system/
sudo chmod +x /etc/systemd/system/ambilight.service
sudo chmod +x /etc/systemd/system/ps5-status.service
sudo systemctl enable ambilight.service ps5-status.service
sudo reboot
```

### Running manually / testing
```
python3 src/ps5_status.py     # PS5/TV automation loop
python3 src/ambilight.py      # main ambient-lighting pipeline
python3 src/main.py           # minimal test: constant LED pattern to clients
python3 src/audiobox_server.py  # dev/test: serve a video file to a 16x16 LED grid (no camera)
```

### Running tests
There is no automated test suite. `src/test_camera_fps.py` is a manual benchmark
that prints frame-timing stats (avg/stdev/min/max ms vs. the target FPS).
`src/main.py` and `src/audiobox_server.py` act as manual smoke tests for the
server/protocol path without needing the camera.

## 3. Project Structure

```
ambilight-server/
├── README.md            # Human-facing setup + debug guide
├── .gitignore           # Ignores __pycache__ and env/
├── .pid/                # Runtime PID files for single-instance locking
│   └── camera.pid
├── services/            # systemd unit files
│   ├── ambilight.service
│   └── ps5-status.service
├── src/
│   ├── ambilight.py         # MAIN entry point: camera->process->serve pipeline
│   ├── AmbilightServer.py   # UDP discovery/broadcast server + client table + NTP
│   ├── TV.py                # LG WebOS TV control (power, sources, calibration)
│   ├── ps5_status.py        # PS5 power polling -> TV on/off automation
│   ├── NTP.py               # NTP client (returns ms since epoch)
│   ├── pid_utils.py         # Single-instance PID locking helpers
│   ├── setup_camera.py      # Interactive calibration (writes setup.json)
│   ├── setup.json           # Camera calibration: pan, tilt, roi
│   ├── tv_creds.json        # (generated) WebOS TV ip/mac creds
│   ├── requirements.txt     # pip dependencies
│   ├── test_camera_fps.py   # Manual camera FPS benchmark
│   ├── set_gains.py         # Legacy picamera analog/digital gain helpers
│   ├── audiobox_server.py   # Dev/test server: video -> 16x16 LED grid
│   ├── main.py              # Trivial constant-pattern test harness
│   └── proto/
│       └── ambilight_pb2.py # Generated protobuf (from ambilight.proto)
└── tools/
    └── ps5-wake             # Prebuilt C binary for PS5 power-state polling
```

### Key files
- `src/ambilight.py` — the core pipeline (camera, TV status, image processing, serving).
- `src/AmbilightServer.py` — the network protocol server (discovery, heartbeat, data send).
- `src/TV.py` — TV control via `pywebostv` + Wake-on-LAN.
- `src/ps5_status.py` — PS5-driven TV automation (separate service).
- `src/proto/ambilight_pb2.py` — the wire format (do not edit; it is generated).
- `src/setup.json` — calibration values consumed by `ambilight.py`.

### Important configuration
- `src/requirements.txt` — pip deps: `matplotlib`, `numpy<2.0`, `pantilthat`, `protobuf`, `pywebostv`.
- `src/setup.json` — `{"pan", "tilt", "roi"}` produced by `setup_camera.py`.
- `src/tv_creds.json` — generated on first `TV.connect()`; holds the TV's ip + mac.
- `services/*.service` — systemd units; paths are hardcoded to `/home/pi/repos/ambilight-server/`.

## 4. Development Workflow

### Coding conventions
- Plain Python 3 modules; the main program (`ambilight.py`) uses snake_case functions
  and module-level `UPPER_CASE` constants for tunables (FPS, resolutions, gamma, etc.).
- Heavy use of descriptive docstrings and inline step comments (often with timing notes
  like `# 1.8ms`).
- Empirically-tuned magic numbers are documented in comments with their source (e.g.
  gain/exposure/color-gain values, gamma curves, LED-zone layout).

### Testing approach
- No unit tests. Validation is manual/benchmark-driven:
  - `test_camera_fps.py` — timing benchmark.
  - `main.py` — constant LED pattern.
  - `audiobox_server.py` — feed a video file into the 16×16 grid path.
- `DEBUG = True` in `ambilight.py` pops up per-frame matplotlib windows for visual inspection.

### Build & deployment
- No build step for Python. Deploy by copying `services/*.service` to
  `/etc/systemd/system/` and enabling them (see README).
- `tools/ps5-wake` is a prebuilt binary (from https://github.com/iharosi/ps5-wake);
  no in-repo build.
- The protobuf module is generated from a `.proto` file (the source `.proto` is not in
  this repo — only the generated `ambilight_pb2.py` is committed). If you change the
  protocol, you must regenerate `ambilight_pb2.py` with `protoc` — NEEDS VERIFICATION.

### Contribution guidelines
- Keep OpenCV installed via `apt` (never pip) to avoid Qt conflicts.
- Respect the `numpy<2.0` pin.
- Update hardcoded `/home/pi/repos/ambilight-server/...` paths if you relocate the repo.
- Re-run `setup_camera.py` after moving the camera or TV.

## 5. Key Concepts

- **Ambilight / bias lighting** — ambient LEDs around a TV that mirror on-screen colors.
- **ROI (region of interest)** — a 4-point polygon in the camera image bounding the TV
  screen; stored in `setup.json`, used for the perspective transform.
- **Perspective transform** — `cv2.getPerspectiveTransform` + `cv2.warpPerspective`
  correct the camera angle and de-keystone the TV into a clean rectangle.
- **Zone averaging** — the resized frame's perimeter blocks are averaged (ZONE_SIZE=6)
  into the 114 perimeter LED values.
- **LED layout** — `NUM_ROWS=22`, `NUM_COLS=36` processing grid; the final 114-LED
  perimeter array maps corners+edges of a rectangular strip. Two client layouts are
  supported: `RECTANGULAR_PERIMETER` (TV strip) and `SERPENTINE_GRID` (16×16 Audiobox).
- **Gamma correction** — per-channel LUTs (`GAMMA_R=3.0, GAMMA_G=3.3, GAMMA_B=4.0`)
  applied via `cv2.LUT` to match perceived brightness.
- **UDP discovery protocol** — server broadcasts `DISCOVERY`; clients reply with
  `CONFIG` (ip/port/num_leds/led_format); server replies `ACK_DISCOVERY`. Ongoing
  `HEARTBEAT`/`ACK_HEARTBEAT` keep the client table fresh; stale clients are dropped.
- **NTP timestamping** — every message carries an NTP-based ms timestamp so distributed
  LED clients stay synchronized.
- **Multiprocessing pipeline** — separate OS processes for camera, TV status, and
  processing, communicating via `multiprocessing.Queue` (`q_camera`, `q_tv`).
- **Single-instance locking** — `pid_utils.py` writes `.pid/` files and kills a stale
  instance so only one camera/loop runs at a time.
- **Wake-on-LAN** — `TV.turn_on()` sends a magic WOL packet to the TV's MAC.

## 6. Common Tasks

### Re-run camera calibration
```
ssh -X raspberrypi.local
python3 src/setup_camera.py   # pan/tilt with a/d/w/s, enter to select ROI, x to exit
```
Writes new values to `src/setup.json`.

### Tune image processing
Edit the module-level constants in `src/ambilight.py`:
- `NUM_ROWS`, `NUM_COLS`, `ZONE_SIZE` — grid + averaging.
- `GAMMA_R/G/B` — brightness curves.
- `RESOLUTION`, `FPS` — capture settings.
- `TV_STATUS_INTERVAL_S`, `FADE_TIME_S` — TV on/off + fade timing.
Re-run `setup_camera.py` if geometry changes.

### Debug the camera
```
sudo systemctl stop ambilight.service
python3 src/ambilight.py        # with DEBUG=True to show frames
sudo systemctl start ambilight.service
```
For VNC access: `sudo raspi-config` → "Interface Options" → "VNC".

### Test the protocol without a camera
```
python3 src/audiobox_server.py   # serves a video to a 16x16 grid
python3 src/main.py              # constant LED pattern
```

### Inspect PS5/TV automation
```
sudo journalctl -u ps5-status.service -f
```
Note: `ps5_status.py` shells out to `tools/ps5-wake -jP -B` (JSON output).

### Add a new LED client
1. Implement the protobuf protocol (`proto/ambilight_pb2.py`) on the client.
2. Send a `CONFIG` message in response to `DISCOVERY` (include ipv4, port, num_leds, led_format).
3. Send `HEARTBEAT` periodically; expect `DATA` messages (LED arrays).

## 7. Troubleshooting

- **Black / stuck lights:** the server sends a blank frame on camera-queue timeout
  (`TV_STATUS_INTERVAL_S`). Check that the TV is detected ON (ping works) and that
  `camera_loop` is producing frames (enable `DEBUG=True`).
- **`setup.json` missing / wrong:** re-run `setup_camera.py`; `ambilight.py` exits
  early if `CAMERA_SETUP_PATH` can't be opened.
- **Qt / OpenCV import errors:** reinstall OpenCV with `apt` (`python3-opencv`), not pip.
- **TV not detected:** ensure the TV is on (or use `TV.turn_on()` WOL), and that
  `tv_creds.json` exists / is reachable; re-register if credentials are stale.
- **Camera resolution changed:** a log line warns when `picamera2` adjusts
  `RESOLUTION`; verify `RESOLUTION` vs. the configured size.
- **Known bug:** `src/ps5_status.py` references `sstatus` (typo for `status`) in the
  status-comparison branch — this can raise `NameError`. Fix to `status` — NEEDS VERIFICATION.
- **Single-instance issues:** a stale `.pid/` file can block startup; `pid_utils`
  attempts to kill the stale PID, but clear `.pid/*.pid` manually if needed.
- **Timestamps off:** ensure outbound NTP (port 123 to `us.pool.ntp.org`) is reachable.

## 8. References
- PS5 wake utility: https://github.com/iharosi/ps5-wake
- Pan-Tilt Hat: https://github.com/pimoroni/pantilt-hat
- WebOS TV control: https://github.com/supersaiyanmode/PyWebOSTV
- Raspberry Pi 4: https://www.raspberrypi.com/products/raspberry-pi-4-model-b/
- LED zone layout + gamma curve notes are linked from comments in `src/ambilight.py`
  (Google Docs/Drive — NEEDS VERIFICATION for external access).
- `README.md` — full setup and debug walkthrough.

---
### Notes / assumptions
- Items marked **NEEDS VERIFICATION** could not be confirmed from the repo alone
  (e.g. the original `ambilight.proto` source is not in-repo, and `ps5_status.py`
  contains a suspected `sstatus` typo bug).
- All `/home/pi/repos/ambilight-server/...` paths are hardcoded in the code and
  systemd units; adjust if the repo lives elsewhere.
- Some comments in the codebase reference older `picamera`/`MMAL` APIs that are
  largely superseded by the current `picamera2`/`libcamera` implementation.

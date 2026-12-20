#!/usr/bin/env python3
"""
Web-based, headless camera / ROI calibration for the Ambilight server.

This is a remote-friendly replacement for `setup_camera.py`. Instead of a local
Qt preview + matplotlib `ginput` (which require an X11 display / `ssh -X`), it
serves a small web page from the Pi. Open it on your phone (or any browser) at:

    http://raspberrypi.local:8000/

There is no pan-tilt head any more, so you physically move the camera until the
frame looks right, then:
  - watch the live camera preview (MJPEG stream)
  - when the TV fills the frame nicely, tap its 4 corners to set the ROI
    (region of interest)
  - save the new calibration to setup.json

It uses only the Python standard library for the HTTP server (no extra deps),
plus the picamera2 / cv2 / numpy stack the original uses.

Usage:
    python3 src/setup_camera_web.py
    python3 src/setup_camera_web.py --port 9000 --fps 15

Run this on the Pi. No local display is required.

NOTE: ambilight.py now embeds this same UI (see start_setup_ui / _SetupHandler
in that file), so you usually do not need this standalone script.
"""

import argparse
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np
from picamera2 import Picamera2

from libcamera import Transform

# ---- Defaults (mirrors setup_camera.py) ----
RESOLUTION = (160, 128)   # (W, H) of the processed camera frame
FPS = 90                  # capture fps
PORT = 8000

# Where the calibration gets written. Keep the absolute path so it matches what
# ambilight.py reads (CAMERA_SETUP_PATH).
SETUP_JSON_PATH = '/home/pi/repos/ambilight-server/src/setup.json'

# A single global holds everything the request handlers need.
class AppState:
    def __init__(self):
        self.camera = None
        self.res_w = RESOLUTION[0]
        self.res_h = RESOLUTION[1]

state = AppState()


# --------------------------------------------------------------------------- #
# Camera helper
# --------------------------------------------------------------------------- #
def make_transform(rotation=0):
    """Rotation Transform, tolerant of the libcamera binding rename
    (`rotate=` in older versions, `rotation=` in newer ones). Must match
    CAMERA_TRANSFORM_ROTATION in ambilight.py so saved ROIs line up."""
    try:
        return Transform(rotation=rotation)
    except TypeError:
        return Transform(rotate=rotation)


def setup_camera(resolution, fps):
    """Initialize the picamera2 camera the same way the original
    setup_camera.py does, but WITHOUT the Qt preview (headless). There is no
    pan-tilt head; the user physically repositions the camera instead."""
    camera = Picamera2()
    time.sleep(2.0)  # let the camera settle before setting params
    camera.preview_configuration.main.size = resolution
    camera.preview_configuration.main.format = "BGR888"
    camera.preview_configuration.queue = False
    camera.preview_configuration.controls.FrameRate = fps
    camera.preview_configuration.controls.AeEnable = False
    camera.preview_configuration.controls.ExposureTime = 10000
    camera.preview_configuration.controls.AnalogueGain = 30.0
    camera.preview_configuration.controls.ColourGains = (1.95, 1.25)
    # Must match CAMERA_TRANSFORM_ROTATION in ambilight.py (0 after remount).
    camera.preview_configuration.transform = make_transform(0)
    camera.preview_configuration.align()
    if camera.preview_configuration.main.size != resolution:
        print(f"picamera2 changed the configured resolution from {resolution} "
              f"to {camera.preview_configuration.main.size}!")

    camera.start()
    return camera


def grab_jpeg():
    """Capture the next frame and return JPEG bytes. Returns None on error."""
    camera = state.camera
    if camera is None:
        return None
    try:
        frame = camera.capture_array()       # BGR (H, W, 3)
        # The preview is shown to a browser, so convert BGR -> RGB for JPEG.
        frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        ok, buf = cv2.imencode('.jpg', frame)
        if ok:
            return buf.tobytes()
    except Exception as e:
        print(f"capture error: {e}")
    return None


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
INDEX_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
  <title>Ambilight Camera Setup</title>
  <style>
    body { font-family: sans-serif; margin: 0; background:#111; color:#eee; }
    h1 { font-size: 16px; padding: 8px; margin: 0; }
    #stage { position: relative; width: 100%; max-width: 640px; margin: 0 auto; }
    #feed { width: 100%; display: block; image-rendering: pixelated; }
    #overlay { position: absolute; left: 0; top: 0; width: 100%; height: 100%;
               touch-action: none; cursor: crosshair; }
    button { font-size: 16px; padding: 10px 14px; }
    .actions { text-align: center; margin: 12px 0; }
    .actions button { font-size: 16px; padding: 10px 14px; margin: 4px; }
    #status { text-align:center; font-size: 13px; color:#9f9; }
    #info { text-align:center; font-size: 12px; color:#888; padding: 8px; }
    .hint { text-align:center; color:#aaa; font-size:12px; padding: 4px 8px 12px; }
  </style>
</head>
<body>
  <h1>Ambilight &mdash; Camera / ROI Setup</h1>
  <div class="hint">Adjust the camera physically until the TV fills the frame, then tap its 4 corners (in any order). Then Save.</div>
  <div id="stage">
    <img id="feed" src="/mjpeg" alt="camera feed">
    <canvas id="overlay"></canvas>
  </div>

  <div class="actions">
    <button id="clear">Clear ROI</button>
    <button id="save">Save</button>
  </div>

  <div id="status"></div>
  <div id="info"></div>

  <script>
    const overlay = document.getElementById('overlay');
    const ctx = overlay.getContext('2d');
    const feed = document.getElementById('feed');
    let corners = [];   // 4 x [x, y] in canvas pixels

    function resizeCanvas() {
      const r = feed.getBoundingClientRect();
      overlay.width = feed.naturalWidth;   // match image pixels
      overlay.height = feed.naturalHeight;
      draw();
    }
    feed.addEventListener('load', resizeCanvas);

    function draw() {
      ctx.clearRect(0, 0, overlay.width, overlay.height);
      if (corners.length > 1) {
        ctx.strokeStyle = '#0f0';
        ctx.lineWidth = Math.max(2, overlay.width / 160);
        ctx.beginPath();
        ctx.moveTo(corners[0][0], corners[0][1]);
        for (let i = 1; i < corners.length; i++) ctx.lineTo(corners[i][0], corners[i][1]);
        ctx.stroke();
      }
      for (let i = 0; i < corners.length; i++) {
        ctx.fillStyle = '#ff0';
        ctx.beginPath();
        ctx.arc(corners[i][0], corners[i][1], Math.max(4, overlay.width/40), 0, 2*Math.PI);
        ctx.fill();
      }
    }

    function tap(e) {
      e.preventDefault();
      const rect = overlay.getBoundingClientRect();
      const t = (e.touches && e.touches[0]) || e;
      const x = (t.clientX - rect.left) / rect.width  * overlay.width;
      const y = (t.clientY - rect.top)  / rect.height * overlay.height;
      if (corners.length >= 4) corners = [];   // start a new set
      corners.push([Math.round(x), Math.round(y)]);
      draw();
      updateStatus();
    }
    overlay.addEventListener('touchstart', tap, {passive:false});
    overlay.addEventListener('click', tap);

    function updateStatus() {
      document.getElementById('status').textContent =
        'Corners: ' + corners.length + ' / 4';
    }

    document.getElementById('clear').onclick = () => { corners = []; draw(); updateStatus(); };

    document.getElementById('save').onclick = () => {
      if (corners.length !== 4) { alert('Select exactly 4 corners first.'); return; }
      fetch('/save', { method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify(corners) })
        .then(r => r.json())
        .then(d => {
          document.getElementById('status').textContent =
            'Saved ROI: ' + JSON.stringify(d.roi);
        }).catch(e => alert('Save failed: ' + e));
    };

    updateStatus();
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    # Quiet default logging; keep it simple.
    def log_message(self, fmt, *args):
        pass

    # ---- helpers ----
    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send(self, body, content_type, code=200):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- routes ----
    def do_GET(self):
        if self.path == '/' or self.path == '/index.html':
            html = INDEX_HTML.encode('utf-8')
            self._send(html, 'text/html; charset=utf-8')
        elif self.path == '/mjpeg':
            self._serve_mjpeg()
        else:
            self._send(b'not found', 'text/plain', 404)

    def do_POST(self):
        if self.path == '/save':
            self._serve_save()
        else:
            self._send(b'not found', 'text/plain', 404)

    def _serve_save(self):
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length)
        try:
            corners = json.loads(raw.decode('utf-8'))
            roi = self._normalize_roi(corners)
        except Exception as e:
            self._send_json({'error': f'bad roi: {e}'}, 400)
            return

        # Corners came in canvas pixel space; the image is RESOLUTION (W x H) and
        # the canvas matches the natural image size, so they are already in the
        # same (x, y) frame-pixel space. The result is rounded to ints so it
        # matches the format cv2.getPerspectiveTransform() expects in ambilight.py.
        out = {'roi': roi}
        with open(SETUP_JSON_PATH, 'w') as f:
            json.dump(out, f)
        print(f"Saved setup.json: roi={roi}")
        self._send_json(out)

    def _normalize_roi(self, corners):
        """Validate + coerce tap points into a 4x2 list of int [x, y].

        Accepts either [[x, y], ...] (4 points) or a flat [x, y, x, y, ...]
        list of 8 numbers. Raises ValueError on anything else so a malformed
        body can't crash the request thread or write a bad setup.json.
        """
        if isinstance(corners, (list, tuple)) and len(corners) == 4 \
                and all(isinstance(c, (list, tuple)) and len(c) == 2 for c in corners):
            pts = corners
        elif isinstance(corners, (list, tuple)) and len(corners) == 8:
            pts = [corners[i:i + 2] for i in range(0, 8, 2)]
        else:
            raise ValueError("expected 4 [x,y] points or 8 numbers")
        roi = np.array(pts, dtype=np.int32).reshape(4, 2)
        return roi.tolist()

    def _serve_mjpeg(self):
        """Stream the camera as an MJPEG multipart body."""
        self.send_response(200)
        self.send_header('Content-Type',
                         'multipart/x-mixed-replace; boundary=frame')
        self.end_headers()
        try:
            while True:
                jpeg = grab_jpeg()
                if jpeg is None:
                    time.sleep(0.1)
                    continue
                frame = (b'--frame\r\n'
                         b'Content-Type: image/jpeg\r\n'
                         b'Content-Length: ' + str(len(jpeg)).encode('ascii') + b'\r\n\r\n'
                         + jpeg + b'\r\n')
                self.wfile.write(frame)
                time.sleep(1.0 / FPS)
        except BrokenPipeError:
            pass  # client went away


def main():
    parser = argparse.ArgumentParser(description='Web-based camera/ROI setup')
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--fps', type=int, default=FPS,
                        help='capture fps (also drives the MJPEG rate)')
    args = parser.parse_args()

    state.camera = setup_camera(RESOLUTION, args.fps)

    server = ThreadingHTTPServer(('0.0.0.0', args.port), Handler)
    print(f'Serving setup UI on http://0.0.0.0:{args.port}/  '
          f'(try http://raspberrypi.local:{args.port}/)')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nShutting down...')
    finally:
        state.camera.stop()
        server.server_close()


if __name__ == '__main__':
    main()

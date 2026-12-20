#!/usr/bin/env python3

## Imports ###
# picamera2/libcamera are only needed on the Pi (camera + preview path). Import
# them optionally so the module can be imported anywhere for testing; the camera
# loop raises a clear error if it is actually started without the hardware.
try:
    from picamera2 import Picamera2, Preview
    from libcamera import Transform
except ImportError:
    Picamera2 = Preview = Transform = None
import time
import json
import os
import sys
from multiprocessing import Process, Queue, Event
import queue   # for the Empty exception
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from enum import Enum

# Heavy image / TV / server deps are needed on the Pi. Import them optionally so
# this module can be imported anywhere for testing (they are real on the Pi);
# the camera / serve paths raise a clear error if actually used without them.
# IMPORTANT: each import gets its OWN try/except -- a single combined block would
# set everything to None if just one dep (e.g. pywebostv) is missing, which is
# what killed the camera/TV/serve processes on a healthy Pi.
_IMPORT_ERRORS = {}
try:
    import cv2
    import numpy as np
except ImportError as _e:
    cv2 = np = None
    _IMPORT_ERRORS['cv2/numpy'] = _e
try:
    import pid_utils
except ImportError as _e:
    pid_utils = None
    _IMPORT_ERRORS['pid_utils'] = _e
try:
    import AmbilightServer
except ImportError as _e:
    AmbilightServer = None
    _IMPORT_ERRORS['AmbilightServer'] = _e
try:
    from proto import ambilight_pb2
except ImportError as _e:
    ambilight_pb2 = None
    _IMPORT_ERRORS['proto.ambilight_pb2'] = _e
try:
    import TV
except ImportError as _e:
    TV = None
    _IMPORT_ERRORS['TV (pywebostv)'] = _e


def _require(name):
    """Raise a clear error if an optional dep failed to import at module load."""
    if name in _IMPORT_ERRORS:
        raise RuntimeError(
            f"required dependency failed to import at startup: {name}: "
            f"{_IMPORT_ERRORS[name]} -- install it in the venv "
            f"(python3 -m pip install -r src/requirements.txt)") from _IMPORT_ERRORS[name]

### Defines ###
DEBUG = False               # set to True to display each frame

NUM_ROWS = 22               # layout of LEDs defines a rectangular grid
NUM_COLS = 36
ZONE_SIZE = 6               # how many grid elements to average (see: https://docs.google.com/spreadsheets/d/1SJUuVqygsfONSyFsHIomGW3i-9cAV04BaVC1PwiqIyY/edit#gid=0)

GAMMA_R = 3.0               # gamma to use for color channels (see: https://drive.google.com/file/d/1v7AEu2hqfFiiNiP1ngT0oPzDP944fT0s/view?usp=sharing)
GAMMA_G = 3.3
GAMMA_B = 4.0

# Built lazily in apply_gamma() so the module can import without numpy.
LUT_R = None
LUT_G = None
LUT_B = None

RESOLUTION = (160,128)          # downscale to this resolution for all other processing
FPS = 90
DEFAULT_ASPECT = 16/9
WIDE_ASPECT = 2.39/1

# Current aspect handling of the LED pipeline, read by process_and_serve() on
# every frame. '' = standard 16:9 (no extra crop), 'wide' = 2.39:1 (top/bottom
# crop). Toggled at runtime by the web setup UI (POST /aspect); runtime-only,
# resets to the default on restart.
ASPECT_RATIO = ''

# Rotation (degrees clockwise: 0/90/180/270) applied to the captured image so it
# is presented upright. The camera was originally mounted upside-down (180);
# after remounting it is now mounted right-side-up, so 0. NOTE: changing this
# invalidates the ROI in setup.json -- re-calibrate via the web UI afterwards.
CAMERA_TRANSFORM_ROTATION = 0

SCRIPT_NAME = os.path.splitext(__file__)[0]

CAMERA_SETUP_PATH = os.environ.get(
    'AMBILIGHT_SETUP_PATH',
    '/home/pi/repos/ambilight-server/src/setup.json')

# Embedded, always-available calibration UI (web). The web endpoint runs in the
# main process, which does NOT hold the camera, so it can be reached without
# stopping the service.
SETUP_WEB_HOST = '0.0.0.0'
SETUP_WEB_PORT = 8000

TV_STATUS_INTERVAL_S = 5   # how often to check the TV status
FADE_TIME_S = 1.5   # how quickly to fade in after tv turns on

# While a calibration preview is active, capture at this FPS (independent of
# the TV status) so the WebUI always has a live image, even when the TV is off.
SETUP_PREVIEW_FPS = 15

class QMsgCamera:
    def __init__(self, frame, roi):
        self.frame = frame
        self.roi = roi

class QMsgTV:
    class TVStatus(Enum):
        ON = 0
        OFF = 1

    def __init__(self, status):
        self.status = status

# Sent on the TV queue (by the embedded web UI) to tell the camera process to
# reload setup.json so a newly-saved ROI takes effect. Receipt also re-arms a
# short calibration-preview window. While a browser is watching the MJPEG feed,
# the preview stays active regardless of TV status (see camera_loop).
class QMsgSetup:
    __slots__ = ('live',)
    def __init__(self, live=False):
        self.live = live
    def __eq__(self, other):
        return isinstance(other, QMsgSetup) and self.live == other.live
    def __hash__(self):
        return hash(('QMsgSetup', self.live))

# --- Shared live-frame buffer (Option A) ----------------------------------- #
# The WebUI previews the frames the camera_loop already captured instead of
# opening a second camera, so the LED stream is never interrupted. The shared
# state is a multiprocessing.Manager dict (LIVE_STATE) guarded by LIVE_LOCK;
# both are picklable, so the same handles are passed into the camera Process and
# used by the main process's WebUI. They are created lazily in start_setup_ui()
# (never at import time) so importing the module can't deadlock a Manager spawn.
LIVE_STATE = None   # Manager dict: {'frame','roi','live','viewers'}  (set in start_setup_ui)
LIVE_LOCK = None    # multiprocessing.Lock guarding LIVE_STATE (set in start_setup_ui)

# The rectified (perspective-corrected + aspect-cropped) TV crop that
# process_and_serve() is feeding to the LED pipeline. The pipeline loop and the
# WebUI thread both run in the MAIN process, so a plain in-process reference is
# enough: each iteration's crop is a fresh array, so a reference swap needs no
# lock. The WebUI shows this very array -- no second transform is generated.
_LAST_RECTIFIED = None


_last_publish = 0.0   # throttle timestamp for preview publishes (camera process)


def _publish_frame(frame, roi):
    """camera_loop -> shared buffer: store the latest captured frame + ROI.

    Throttled to SETUP_PREVIEW_FPS: the LED pipeline already gets every frame
    via q_camera, but each publish is a Manager round-trip, so the preview does
    not need (or want) 90 fps.
    """
    global _last_publish
    now = time.perf_counter()
    if now - _last_publish < 1.0 / SETUP_PREVIEW_FPS:
        return
    _last_publish = now
    if LIVE_STATE is None or LIVE_LOCK is None:
        return
    with LIVE_LOCK:
        LIVE_STATE['frame'] = frame
        LIVE_STATE['roi'] = roi


def _set_live(flag):
    """camera_loop -> shared buffer: flag whether a calibration preview is active."""
    if LIVE_STATE is None or LIVE_LOCK is None:
        return
    with LIVE_LOCK:
        LIVE_STATE['live'] = bool(flag)


def _snapshot_frame():
    """WebUI -> shared buffer: return (frame, roi, live)."""
    if LIVE_STATE is None or LIVE_LOCK is None:
        return (None, None, False)
    with LIVE_LOCK:
        return (LIVE_STATE.get('frame'),
                LIVE_STATE.get('roi'),
                bool(LIVE_STATE.get('live', False)))


def _bump_viewers(delta):
    """WebUI handler -> shared buffer: track how many MJPEG clients are watching."""
    if LIVE_STATE is None or LIVE_LOCK is None:
        return
    with LIVE_LOCK:
        LIVE_STATE['viewers'] = max(0, int(LIVE_STATE.get('viewers', 0)) + delta)


def _viewer_count():
    """camera_loop -> shared buffer: number of WebUI clients currently watching."""
    if LIVE_STATE is None or LIVE_LOCK is None:
        return 0
    with LIVE_LOCK:
        return int(LIVE_STATE.get('viewers', 0))


def read_setup_json():
    """
    Reads the calibration values stored in the setup.json file and returns the
    ROI polygon. (pan/tilt are no longer used; there is no pan-tilt head.)
    """
    ### Read JSON settings file ###
    setup_filename = CAMERA_SETUP_PATH   # this file defines the camera ROI
    try:
        open(setup_filename)
    except OSError:
        print('Could not open setup file: ' + setup_filename)
        print('Make sure to run setup_camera.py first.')
        sys.exit(1)

    with open(setup_filename) as json_file:
        data = json.load(json_file)

    # The calibration no longer tracks pan/tilt (there is no pan-tilt head);
    # only the ROI matters. Back-compat: ignore any pan/tilt keys if present.
    roi = data['roi']
    print('ROI: ' + str(roi))

    return roi


def _make_transform(rotation):
    """Build a rotation Transform, tolerant of the libcamera binding rename:
    older versions take `rotate=`, newer ones take `rotation=`."""
    try:
        return Transform(rotation=rotation)
    except TypeError:
        return Transform(rotate=rotation)

def setup_camera():
    """
    Initializes the camera and applies the proper settings.
    Returns the camera object and the ROI (region of interest).
    """

    if Picamera2 is None or Transform is None:
        raise RuntimeError(
            "picamera2/libcamera is not available in this Python environment. "
            "The camera (and thus the live preview) only works on the Raspberry "
            "Pi inside the venv created with --system-site-packages.")

    _require('pid_utils')

    # Lock camera usage via pid
    pid_utils.update_pid_file("camera.pid")

    ### Setup PiCamera ###
    camera = Picamera2()
    time.sleep(2.0) # sleep just after setting up camera to ensure the following param sets work properly

    camera.preview_configuration.main.size = RESOLUTION
    camera.preview_configuration.main.format = "BGR888"
    camera.preview_configuration.queue = False
    camera.preview_configuration.controls.FrameRate = FPS
    camera.preview_configuration.controls.AeEnable = False
    camera.preview_configuration.controls.ExposureTime = 10000
    camera.preview_configuration.controls.AnalogueGain = 6.0          # 6x gain + 10ms exposure empirically seems ok
    camera.preview_configuration.controls.ColourGains = (1.95, 1.25)  # empirically found to match "gray" on TV
    # Present the image in the correct orientation (see CAMERA_TRANSFORM_ROTATION).
    camera.preview_configuration.transform = _make_transform(CAMERA_TRANSFORM_ROTATION)
    camera.preview_configuration.align()  # adjust resolution if needed
    if camera.preview_configuration.main.size != RESOLUTION:
        print(f"picamera2 changed the configured resolution from {RESOLUTION} to {camera.preview_configuration.main.size}!")

    ### Get the calibrated ROI ###
    roi = read_setup_json()

    return camera, roi

def apply_gamma(led_data):
    """
    Applies the gamma LUT to the given array of led data. Returns the
    gamma-applied array.
    """
    global LUT_R, LUT_G, LUT_B
    # Build the gamma LUTs on first use (keeps import cheap / numpy-optional).
    if LUT_R is None:
        LUT_R = (((np.arange(256)/255) ** GAMMA_R) * 255).astype('uint8')
        LUT_G = (((np.arange(256)/255) ** GAMMA_G) * 255).astype('uint8')
        LUT_B = (((np.arange(256)/255) ** GAMMA_B) * 255).astype('uint8')
    led_data[:,0] = np.transpose(cv2.LUT(led_data[:,0].astype('uint8'),LUT_R))
    led_data[:,1] = np.transpose(cv2.LUT(led_data[:,1].astype('uint8'),LUT_G))
    led_data[:,2] = np.transpose(cv2.LUT(led_data[:,2].astype('uint8'),LUT_B))

    return led_data

def camera_loop(q_camera, q_tv, setup_event=None, stop_event=None,
                live_state=None, live_lock=None):
    """
    Sets up the camera and kicks off the image capture loop.

    If setup_event is provided, a QMsgSetup posted on q_tv (by the web setup
    UI) causes the camera to reload setup.json so a newly saved ROI takes
    effect. live=True on that message also starts a short calibration preview
    (capture at SETUP_PREVIEW_FPS regardless of TV status) so the WebUI has a
    live image to calibrate against even when the TV is off.

    Captured frames (and the currently-loaded ROI) are published into the shared
    LIVE_STATE so the embedded WebUI can preview the SAME frame the main pipeline
    uses -- no second camera, no interruption to the LEDs.

    live_state / live_lock are the shared-buffer handles created by
    start_setup_ui(). They are passed explicitly (rather than relying on the
    module-level globals) so this works under BOTH the fork and spawn process
    start methods; under spawn the globals are None in the child and the
    preview would never receive a frame.
    """

    # Re-bind the shared-buffer handles in THIS process. Forked children inherit
    # them as globals anyway; spawned children need them passed in args.
    global LIVE_STATE, LIVE_LOCK
    if live_state is not None:
        LIVE_STATE = live_state
    if live_lock is not None:
        LIVE_LOCK = live_lock

    ### Start camera ###
    camera, roi = setup_camera()
    camera.start()

    ### Main loop ###
    should_capture = False
    need_reload = setup_event is not None  # reload setup.json on first frame
    preview_until = 0.0                # until-time (perf) for a calibration preview
    viewer_count = 0                   # cached _viewer_count() result
    last_viewer_poll = 0.0             # last time the viewer count was polled
    live_flag = False                  # last value pushed to the shared buffer

    while True:
        # Allow clean shutdown / test termination.
        if stop_event is not None and stop_event.is_set():
            break

        # Check if there is a new message from the TV queue
        now = time.perf_counter()
        try:
            qmsg = q_tv.get(block=False)  # non-blocking

            if isinstance(qmsg, QMsgSetup):
                need_reload = True
                # Re-arm a short preview window so the user can confirm the
                # saved ROI even if they close the page.
                preview_until = now + 30.0
            elif qmsg == QMsgTV.TVStatus.ON:
                should_capture = True
            else:
                should_capture = False
        except (queue.Empty, OSError):
            # queue.Empty: nothing to read yet.
            # OSError: the shared queue's pipe can be momentarily closed (e.g.
            # before the TV-status loop has written anything); treat as "no message".
            pass

        # Reload the calibration if the web setup UI saved a new ROI
        if need_reload:
            roi = read_setup_json()
            need_reload = False

        # Poll the WebUI viewer count at most 10x/s: each call is a Manager
        # round-trip, and this loop can spin very fast when idle.
        if now - last_viewer_poll >= 0.1:
            viewer_count = _viewer_count()
            last_viewer_poll = now

        # A calibration preview is active while a browser is watching, or
        # within the 30s window armed by a setup save.
        preview_active = (now < preview_until) or (viewer_count > 0)
        if preview_active != live_flag:
            _set_live(preview_active)
            live_flag = preview_active

        # Capture when the TV is on OR while a calibration preview is active.
        if should_capture or preview_active:
            frame = camera.capture_array()
            # Publish for the WebUI preview (Option A: no second camera).
            _publish_frame(frame, roi)
            # Send to the LED pipeline only when the TV is actually on.
            if should_capture:
                q_camera.put(QMsgCamera(frame, roi))
            elif preview_active:
                # Throttle preview-only captures to SETUP_PREVIEW_FPS so we do
                # not hammer the camera or flood the shared buffer when the TV
                # is off.
                time.sleep(1.0 / SETUP_PREVIEW_FPS)
        else:
            # Nothing to do (TV off, no viewers, no preview window): avoid
            # spinning hot and hammering the Manager while idle.
            time.sleep(0.1)

def tv_status_loop(q_tv, stop_event=None):
    """
    Checks the status of the TV and provides it to the camera process.
    """

    _require('TV (pywebostv)')
    tv = TV.TV()
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if tv.is_on():
            q_tv.put(QMsgTV.TVStatus.ON)
            print("TV is ON!")
        else:
            q_tv.put(QMsgTV.TVStatus.OFF)
            print("TV is OFF!")
        time.sleep(TV_STATUS_INTERVAL_S)
    

def process_and_serve(q_camera, stop_event=None):
    """
    Kicks off the ambilight servers, then waits for frames to arrive from the 
    camera process. Processes each frame and sends it via the server.

    The aspect handling (16:9 vs 2.39:1 wide) comes from the module-level
    ASPECT_RATIO global, so the web setup UI can toggle it at runtime (same
    process -- no message passing needed).
    """
    global _LAST_RECTIFIED

    _require('AmbilightServer')
    _require('proto.ambilight_pb2')
    _require('cv2/numpy')

    server = AmbilightServer.AmbilightServer()
    server.run()

    # Create the data array to write results to
    led_array = np.zeros((114, 3),dtype='uint8')

    last_time_ms = time.perf_counter() * 1000
    
    gain = 0
    while True:
        # Allow clean shutdown.
        if stop_event is not None and stop_event.is_set():
            return

        # Get an image and roi from the camera process
        try:
            msg = q_camera.get(block=True, timeout=TV_STATUS_INTERVAL_S)
            gain += (FADE_TIME_S / FPS) # fade in from zero
        except queue.Empty:
            # Send a blank frame if we time out, to prevent stuck lighting
            gain = 0
            led_array = np.zeros((114, 3),dtype='uint8')
            server.send(type=ambilight_pb2.MessageType.DATA, payload=led_array.tobytes())
            continue

        # print(f"KLG,process1,{time.perf_counter()}")

        gain = np.clip(gain, 0, 1)
        frame = msg.frame * gain
        roi = msg.roi

        curr_time_ms = time.perf_counter() * 1000

        if ((curr_time_ms - last_time_ms) > (2 / FPS) * 1000):
            print(f"Missed a frame! {curr_time_ms - last_time_ms} ms")
        last_time_ms = curr_time_ms

        # print(f"KLG,process2,{time.perf_counter()}")
        # Do the perspective transform        
        dst = [[0, 0], [RESOLUTION[0], 0], [RESOLUTION[0], RESOLUTION[1]], [0, RESOLUTION[1]]] # define corners of rectangle (UL, UR, LR, LL)
        M = cv2.getPerspectiveTransform(np.float32(roi), np.float32(dst))     # 0.1ms
        crop = cv2.warpPerspective(frame, M, RESOLUTION)                      # 1.8ms
        # print(f"KLG,process3,{time.perf_counter()}")

        if ASPECT_RATIO == 'wide':
            crop_portion = int((1 - DEFAULT_ASPECT / WIDE_ASPECT)/2 * crop.shape[0])  # amount to crop from top/bottom
            crop = crop[crop_portion:crop.shape[0]-crop_portion,:]


        # Publish the exact crop the LED pipeline consumes so the WebUI can show
        # the rectified TV view (same process: share the reference, no new
        # transform). The pipeline math runs in float64 (frame * gain), so cast
        # to uint8 -- the same values the LED path uses after apply_gamma() --
        # because the JPEG encoder in the WebUI only accepts 8-bit images.
        _LAST_RECTIFIED = crop.astype('uint8')


        # Resize to the LED grid size
        led_array_resize = cv2.resize(crop,(NUM_COLS,NUM_ROWS))
        # print(f"KLG,process4,{time.perf_counter()}")

        
        # Average across 6 rows/cols into the frame
        led_array_resize2 = np.zeros(led_array_resize.shape, dtype='uint8')
        led_array_resize2[:,0] = np.mean(led_array_resize[:,:ZONE_SIZE],axis=1)   # left side
        led_array_resize2[:,-1] = np.mean(led_array_resize[:,-ZONE_SIZE:],axis=1)   # right side
        led_array_resize2[0,1:-1] = np.mean(led_array_resize[:ZONE_SIZE,1:-1],axis=0)   # top side
        led_array_resize2[-1,1:-1] = np.mean(led_array_resize[-ZONE_SIZE:,1:-1],axis=0)   # bottom side
        
        # print(f"KLG,process5,{time.perf_counter()}")

        
        # Need to make this frame size agnostic
        led_array[0:17] = led_array_resize2[-1,16::-1]          # bottom left (center to corner)
        led_array[17:39] = led_array_resize2[::-1,0]             # left (bottom to top)
        led_array[39:75] = led_array_resize2[0,:]                # top (left to right)
        led_array[75:97] = led_array_resize2[:,-1]               # right (top to bottom)
        led_array[97:114] = led_array_resize2[-1,35:18:-1]       # bottom right (corner to center)
        
        # print(f"KLG,process6,{time.perf_counter()}")

        # Apply gamma luts
        led_array = apply_gamma(led_array)

        # print(f"KLG,process7,{time.perf_counter()}")

        server.send(type=ambilight_pb2.MessageType.DATA, payload=led_array.tobytes())
        # print(f"KLG,process8,{time.perf_counter()}")


# --------------------------------------------------------------------------- #
# Embedded web setup UI
#
# A small, always-available calibration page served by the main process. The
# main process never touches the camera, so this can be reached (and used to
# re-calibrate the ROI) WITHOUT stopping the ambilight service. The preview
# reuses frames the camera_loop publishes into LIVE_STATE; saving a new ROI
# writes setup.json and posts a QMsgSetup on the TV queue so the camera
# process reloads it.
# --------------------------------------------------------------------------- #

# NOTE (Option A): the WebUI no longer opens its own camera. It previews the
# frames the main camera_loop already captured, shared via LIVE_STATE, so the
# LED stream is never interrupted by a second libcamera pipeline.


class _SetupHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/' or self.path == '/index.html':
            body = SETUP_HTML.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == '/mjpeg':
            self._serve_mjpeg(lambda: _snapshot_frame()[0])
        elif self.path == '/mjpeg_rectified':
            self._serve_mjpeg(lambda: _LAST_RECTIFIED)
        elif self.path == '/aspect':
            self._send_json({'aspect': ASPECT_RATIO})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == '/save':
            self._serve_save()
        elif self.path == '/aspect':
            self._serve_aspect()
        else:
            self.send_response(404)
            self.end_headers()

    def _serve_aspect(self):
        """Toggle the LED pipeline's aspect handling at runtime."""
        global ASPECT_RATIO
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length)
        try:
            val = json.loads(raw.decode('utf-8'))['aspect']
        except Exception as e:
            self._send_json({'error': f'bad aspect: {e}'}, 400)
            return
        if val in ('wide', '2.39', '2.39:1'):
            ASPECT_RATIO = 'wide'
        elif val in ('', 'default', '16:9', '16x9'):
            ASPECT_RATIO = ''
        else:
            self._send_json({'error': "aspect must be 'wide' or 'default'"}, 400)
            return
        print(f"setup UI: aspect ratio -> {ASPECT_RATIO!r}")
        self._send_json({'aspect': ASPECT_RATIO})

    def _serve_mjpeg(self, get_frame):
        """Stream frames as MJPEG, pulling each one from get_frame().

        get_frame() returns the latest numpy BGR frame (or None). This never
        opens a second camera and never generates new images, so the live LED
        stream is undisturbed. When no frame is available yet (camera warming
        up, TV off, ...) we send a labeled placeholder frame.
        """
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
        self.end_headers()
        # Register as a viewer so camera_loop captures even with the TV off.
        _bump_viewers(+1)
        try:
            while True:
                frame = get_frame()
                if frame is None:
                    if _BLANK_PREVIEW_FRAME is not None and cv2 is not None:
                        # The placeholder is rendered at a fixed 640x320 canvas
                        # with readable text; scale it to the real camera frame
                        # size so the <img> and ROI overlay canvas keep a
                        # constant geometry with or without a real frame.
                        if _BLANK_PREVIEW_FRAME.shape[:2] != RESOLUTION[::-1]:
                            frame = cv2.resize(_BLANK_PREVIEW_FRAME, RESOLUTION)
                        else:
                            frame = _BLANK_PREVIEW_FRAME
                    else:
                        frame = None   # no cv2 / no placeholder: skip this tick
                if frame is not None:
                    try:
                        # The published frame is BGR (from the camera); JPEG wants RGB.
                        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                        ok, buf = cv2.imencode('.jpg', rgb)
                        if ok:
                            jpeg = buf.tobytes()
                            self.wfile.write(b'--frame\r\n'
                                             b'Content-Type: image/jpeg\r\n'
                                             b'Content-Length: ' + str(len(jpeg)).encode('ascii')
                                             + b'\r\n\r\n' + jpeg + b'\r\n')
                    except Exception as e:
                        # A bad frame should skip one tick, not kill the stream.
                        print(f'setup UI: skipping frame: {e}')
                time.sleep(1.0 / SETUP_PREVIEW_FPS)
        except (BrokenPipeError, ConnectionError):
            pass
        finally:
            _bump_viewers(-1)

    def _serve_save(self):
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length)
        try:
            corners = json.loads(raw.decode('utf-8'))
            roi = _normalize_roi(corners)
        except Exception as e:
            self._send_json({'error': f'bad roi: {e}'}, 400)
            return
        with open(CAMERA_SETUP_PATH, 'w') as f:
            json.dump({'roi': roi}, f)
        print(f"setup UI: saved setup.json roi={roi}")
        # Tell the camera process to reload setup.json so the new ROI is used, and
        # (re)start a short calibration preview so the user can confirm the change.
        try:
            SETUP_Q_TV.put(QMsgSetup(live=True))
        except Exception as e:
            print(f"setup UI: could not signal camera process: {e}")
        self._send_json({'roi': roi})


_BLANK_PREVIEW_FRAME = None   # built lazily in start_setup_ui()


def _make_blank_frame():
    """A visible placeholder shown while no real frame is available (e.g. the
    TV is off and no preview window/viewer is active)."""
    import numpy as _np
    # Render the placeholder on a fixed 640x320 canvas with readable text and
    # let the MJPEG handler scale it up to the camera frame size. (The camera
    # frame is only RESOLUTION (W x H) pixels; at the old small font sizes the
    # 48-char hint line was wider than the 160px frame and got clipped.)
    PH_W, PH_H = 640, 320
    frame = _np.full((PH_H, PH_W, 3), 60, dtype='uint8')   # mid grey, not black
    if cv2 is not None:
        try:
            # Measure with cv2.getTextSize and shrink until the text fits the
            # canvas, so it stays centered and is never truncated.
            def _put_fit(text, color, scale0, y, shrink=0.8, max_shrink=10):
                s = scale0
                for _ in range(max_shrink):
                    tw, _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, s, 2)[0]
                    if tw <= PH_W or s < 0.1:
                        break
                    s *= shrink
                cv2.putText(frame, text, (PH_W // 2 - tw // 2, y),
                            cv2.FONT_HERSHEY_SIMPLEX, s, color, 2, cv2.LINE_AA)

            _put_fit('NO SIGNAL', (230, 230, 230), 1.4, PH_H // 2 - 50)
            _put_fit('TV off - open page to preview, Save to calibrate',
                     (180, 180, 180), 1.0, PH_H // 2 + 20)
        except Exception:
            pass   # text is cosmetic; the grey fill is the important part
    return frame


def _normalize_roi(corners):
    """Validate + coerce tap points into a 4x2 list of int [x, y]."""
    if isinstance(corners, (list, tuple)) and len(corners) == 4 \
            and all(isinstance(c, (list, tuple)) and len(c) == 2 for c in corners):
        pts = corners
    elif isinstance(corners, (list, tuple)) and len(corners) == 8:
        pts = [corners[i:i + 2] for i in range(0, 8, 2)]
    else:
        raise ValueError("expected 4 [x,y] points or 8 numbers")
    return np.array(pts, dtype=np.int32).reshape(4, 2).tolist()


SETUP_Q_TV = None   # assigned in start_setup_ui()


SETUP_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
  <title>Ambilight Camera Setup</title>
  <style>
    body { font-family: sans-serif; margin: 0; background:#111; color:#eee; }
    h1 { font-size: 16px; padding: 8px; margin: 0; }
    #stage { position: relative; width: 100%; max-width: 640px; margin: 0 auto; }
    #feed, #feed2 { width: 100%; display: block; image-rendering: pixelated; }
    .stage-label { text-align: center; font-size: 13px; color: #ccc; margin-top: 14px; }
    #overlay { position: absolute; left: 0; top: 0; width: 100%; height: 100%;
               touch-action: none; cursor: crosshair; }
    button { font-size: 16px; padding: 10px 14px; }
    .actions { text-align: center; margin: 12px 0; }
    .aspect { text-align: center; font-size: 15px; margin: 4px 0 12px; color: #ddd; }
    .aspect label { margin: 0 8px; cursor: pointer; }
    #status { text-align:center; font-size: 13px; color:#9f9; }
    #info { text-align:center; font-size: 12px; color:#888; padding: 8px; }
    .hint { text-align:center; color:#aaa; font-size:12px; padding: 4px 8px 12px; }
  </style>
</head>
<body>
  <h1>Ambilight &mdash; Camera / ROI Setup</h1>
  <div class="hint">Adjust the camera physically until the TV fills the frame, then tap its 4 corners (in any order). Then Save.</div>
  <div class="stage-label">Camera (set the ROI here)</div>
  <div id="stage">
    <img id="feed" src="/mjpeg" alt="camera feed">
    <canvas id="overlay"></canvas>
  </div>
  <div class="stage-label">TV view &mdash; rectified, what the LED pipeline is consuming</div>
  <div id="stage">
    <img id="feed2" src="/mjpeg_rectified" alt="rectified TV view">
  </div>
  <div class="actions">
    <button id="clear">Clear ROI</button>
    <button id="save">Save</button>
  </div>
  <div class="aspect">Aspect:
    <label><input type="radio" name="aspect" value="default"> 16:9</label>
    <label><input type="radio" name="aspect" value="wide"> Wide 2.39:1</label>
  </div>
  <div id="status"></div>
  <div id="info"></div>
  <script>
    const overlay = document.getElementById('overlay');
    const ctx = overlay.getContext('2d');
    const feed = document.getElementById('feed');
    let corners = [];
    function resizeCanvas() {
      overlay.width = feed.naturalWidth;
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
      if (corners.length >= 4) corners = [];
      corners.push([Math.round(x), Math.round(y)]);
      draw();
      updateStatus();
    }
    overlay.addEventListener('touchstart', tap, {passive:false});
    overlay.addEventListener('click', tap);
    function updateStatus() {
      document.getElementById('status').textContent = 'Corners: ' + corners.length + ' / 4';
    }
    document.getElementById('clear').onclick = () => { corners = []; draw(); updateStatus(); };
    document.getElementById('save').onclick = () => {
      if (corners.length !== 4) { alert('Select exactly 4 corners first.'); return; }
      fetch('/save', { method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify(corners) })
        .then(r => r.json())
        .then(d => { document.getElementById('status').textContent = 'Saved ROI: ' + JSON.stringify(d.roi); })
        .catch(e => alert('Save failed: ' + e));
    };
    // Aspect ratio: show the current server-side setting, toggle on tap.
    function setAspect(a) {
      const r = document.querySelector('input[name=aspect][value="' + a + '"]');
      if (r) r.checked = true;
    }
    fetch('/aspect')
      .then(r => r.json())
      .then(d => setAspect(d.aspect === 'wide' ? 'wide' : 'default'))
      .catch(() => setAspect('default'));
    document.querySelectorAll('input[name=aspect]').forEach(r => {
      r.addEventListener('change', () => {
        fetch('/aspect', { method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({aspect: r.value}) })
          .then(x => x.json())
          .then(d => { document.getElementById('status').textContent = 'Aspect: ' + (d.aspect === 'wide' ? 'Wide 2.39:1' : '16:9'); })
          .catch(e => alert('Aspect change failed: ' + e));
      });
    });
    updateStatus();
  </script>
</body>
</html>
"""


def start_setup_ui(q_tv):
    """Start the embedded web setup UI and build the shared live-frame state.

    Returns the HTTP server. The shared live-frame state (LIVE_STATE dict +
    LIVE_LOCK, created here, never at import time) lets the camera process
    publish captured frames and this process's WebUI read them -- so the preview
    never opens a second camera and never disturbs the LED stream. The UI shares
    this process's TV queue so that, when an ROI is saved, it can post a QMsgSetup
    for the camera process to pick up.
    """
    global SETUP_Q_TV, LIVE_STATE, LIVE_LOCK, _BLANK_PREVIEW_FRAME
    from multiprocessing import Manager, Lock
    SETUP_Q_TV = q_tv
    LIVE_STATE = Manager().dict()   # shared across the camera Process
    LIVE_LOCK = Lock()
    _BLANK_PREVIEW_FRAME = _make_blank_frame()

    try:
        server = ThreadingHTTPServer((SETUP_WEB_HOST, SETUP_WEB_PORT), _SetupHandler)
    except OSError as e:
        print(f"setup UI: could not bind {SETUP_WEB_HOST}:{SETUP_WEB_PORT}: {e}")
        print("Another ambilight instance is likely already running (e.g. the")
        print("systemd service). Stop it first:  sudo systemctl stop ambilight.service")
        sys.exit(1)
    t = threading.Thread(target=server.serve_forever, daemon=True, name="setup-ui")
    t.start()
    print(f"setup UI: http://{SETUP_WEB_HOST}:{SETUP_WEB_PORT}/ "
          f"(try http://raspberrypi.local:{SETUP_WEB_PORT}/)")
    return server


def ambilight():
    """
    Runs the ambilight program by kicking off a child camera process that sends
    frames over a queue to the process_and_serve function, which processes each
    frame and sends the resulting color data to the AmbilightServer object.
    """

    q_camera = Queue()
    q_tv = Queue()

    # Start the embedded web setup UI first so it shares q_tv and creates the
    # shared live-frame state (LIVE_STATE/LIVE_LOCK); the camera process then
    # publishes captured frames into that same state, and the WebUI previews
    # them without a second camera.
    server = start_setup_ui(q_tv)

    # A shared stop event lets process_and_serve cleanly terminate the child
    # loops (and the embedded HTTP server) on shutdown / on a fatal error.
    from multiprocessing import Event as _Event
    stop_event = _Event()

    # When an ROI is saved via the WebUI, the camera process picks up the
    # QMsgSetup the UI posts on q_tv and reloads setup.json.
    # Pass the shared-buffer handles explicitly so the camera process can
    # publish frames even under the 'spawn' start method (where the module
    # globals above would be None in the child).
    camera_process = Process(target=camera_loop,
                             args=(q_camera, q_tv, True, stop_event,
                                   LIVE_STATE, LIVE_LOCK))
    camera_process.start()

    tv_status_process = Process(target=tv_status_loop, args=(q_tv, stop_event))
    tv_status_process.start()

    process_and_serve(q_camera, stop_event)

    # Cleanly stop the child loops and the embedded web server.
    stop_event.set()
    camera_process.join(timeout=5)
    tv_status_process.join(timeout=5)
    try:
        server.shutdown()
    except Exception:
        pass

if __name__ == '__main__':
    ambilight()
    print('Exiting')

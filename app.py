import os
import time
import threading
import urllib.request
import cv2
import numpy as np
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision
from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)
app.json.compact = True

state_lock = threading.Lock()
frame_lock = threading.Lock()
work_event = threading.Event()
worker_lock = threading.Lock()
worker_thread = None

latest_jpeg = None
pending_frame = None
last_frame_time = 0.0

last_boxes = []
last_boxes_time = 0.0
last_reason = "starting"

flash_on = False
alerts_enabled = True
thief_alert = False
last_alert_time = 0.0

POSE_MODEL_PATH = "/tmp/pose_landmarker_lite.task"
POSE_MODEL_URL = (
    "https://googleapis.com"
    "pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task"
)

FACE_MODEL_PATH = "/tmp/blaze_face_short_range.tflite"
FACE_MODEL_URL = (
    "https://googleapis.com"
    "face_detector/blaze_face_short_range/float16/1/blaze_face_short_range.tflite"
)

def download_file_atomic(url, dest_path, min_bytes):
    if os.path.exists(dest_path) and os.path.getsize(dest_path) >= min_bytes:
        return
    tmp_path = f"{dest_path}.part.{os.getpid()}"
    urllib.request.urlretrieve(url, tmp_path)
    if os.path.getsize(tmp_path) < min_bytes:
        raise RuntimeError(f"Downloaded file too small: {dest_path}")
    os.replace(tmp_path, dest_path)

def create_detectors():
    download_file_atomic(POSE_MODEL_URL, POSE_MODEL_PATH, 100000)
    download_file_atomic(FACE_MODEL_URL, FACE_MODEL_PATH, 50000)

    pose_options = vision.PoseLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_path=POSE_MODEL_PATH),
        running_mode=vision.RunningMode.IMAGE,
        num_poses=3,
        min_pose_detection_confidence=0.55,
        min_pose_presence_confidence=0.55,
    )
    face_options = vision.FaceDetectorOptions(
        base_options=mp_python.BaseOptions(model_asset_path=FACE_MODEL_PATH),
        running_mode=vision.RunningMode.IMAGE,
        min_detection_confidence=0.55,
    )
    return (
        vision.PoseLandmarker.create_from_options(pose_options),
        vision.FaceDetector.create_from_options(face_options),
    )

SW_JS = """
self.addEventListener('notificationclick', function(event) {
  event.notification.close();
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(list) {
      for (const c of list) {
        if ('focus' in c) return c.focus();
      }
      if (clients.openWindow) return clients.openWindow('/');
    })
  );
});
"""

HTML_PAGE = """
<!doctype html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ESP32-CAM Remote View</title>
  <style>
    body { font-family: sans-serif; background: #111; color: #eee; text-align: center; margin: 0; padding: 16px; }
    img { width: 100%; max-width: 480px; min-height: 240px; border: 2px solid #444; border-radius: 8px; background: #000; object-fit: contain; }
    .alert { color: #ff4d4d; font-weight: bold; font-size: 1.2rem; margin: 8px 0; min-height: 1.4rem; }
    button { padding: 12px 16px; margin: 6px; font-size: 0.95rem; font-weight: 600; color: #fff; background: #18a34a; border: none; border-radius: 8px; cursor: pointer; }
    #notifyBtn { background: #2563eb; }
  </style>
</head>
<body>
  <h2>ESP32-CAM Remote View</h2>
  <div id="alert" class="alert"></div>
  <img id="cam" alt="Live camera">
  <div>
    <button id="flashBtn" onclick="toggle('flash')">Flash: OFF</button>
    <button id="alertsBtn" onclick="toggle('alerts')">Alerts: ON</button>
    <button id="notifyBtn" onclick="enableNotifyAndBeep()">Enable Beep + Notify</button>
  </div>
  <p id="status">Checking camera...</p>
  <script>
    const img = document.getElementById('cam');
    let busy = false;
    let soundEnabled = false;
    let lastBeepAt = 0;
    let swReg = null;

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').then((reg) => {
        swReg = reg;
      }).catch(() => {});
    }

    function buildBeepWavUrl() {
      const sampleRate = 8000;
      const durationSec = 0.7;
      const numSamples = Math.floor(sampleRate * durationSec);
      const buffer = new ArrayBuffer(44 + numSamples);
      const view = new DataView(buffer);

      const writeStr = (offset, str) => {
        for (let i = 0; i < str.length; i++) {
          view.setUint8(offset + i, str.charCodeAt(i));
        }
      };

      writeStr(0, 'RIFF');
      view.setUint32(4, 36 + numSamples, true);
      writeStr(8, 'WAVE');
      writeStr(12, 'fmt ');
      view.setUint32(16, 16, true);
      view.setUint16(20, 1, true);
      view.setUint16(22, 1, true);
      view.setUint32(24, sampleRate, true);
      view.setUint32(28, sampleRate, true);
      view.setUint16(32, 1, true);
      view.setUint16(34, 8, true);
      writeStr(36, 'data');
      view.setUint32(40, numSamples, true);

      for (let i = 0; i < numSamples; i++) {
        const t = i / sampleRate;
        const inBeep = (t < 0.14) || (t >= 0.22 && t < 0.36) || (t >= 0.44 && t < 0.58);
        const sample = inBeep ? (Math.sin(2 * Math.PI * 950 * t) > 0 ? 220 : 35) : 128;
        view.setUint8(44 + i, sample);
      }

      return URL.createObjectURL(new Blob([buffer], { type: 'audio/wav' }));
    }

    const alarmAudio = new Audio(buildBeepWavUrl());
    alarmAudio.preload = 'auto';
    alarmAudio.volume = 1.0;

    function playBeep() {
      try {
        alarmAudio.currentTime = 0;
        const p = alarmAudio.play();
        if (p && typeof p.catch === 'function') {
          p.catch(() => {});
        }
      } catch (e) {}
    }

    async function showPhoneNotification() {
      try {
        if (!('Notification' in window) || Notification.permission !== 'granted') return;
        const reg = swReg || (await navigator.serviceWorker.ready);
        await reg.showNotification('THIEF ALERT', {
          body: 'Human detected on ESP32-CAM',
          tag: 'esp32-thief',
          renotify: true,
          vibrate: [250, 100, 250]
        });
      } catch (e) {}
    }

    async function enableNotifyAndBeep() {
      soundEnabled = true;
      lastBeepAt = 0;
      playBeep();
      document.getElementById('notifyBtn').textContent = 'Beep: ON';
      if ('Notification' in window) {
        const perm = await Notification.requestPermission();
        document.getElementById('notifyBtn').textContent =
          perm === 'granted' ? 'Beep + Notify: ON' : 'Beep: ON (Notify Blocked)';
      }
    }

    function pullFrame() {
      if (busy) return;
      busy = true;
      const next = new Image();
      next.onload = () => {
        img.src = next.src;
        busy = false;
      };
      next.onerror = () => {
        busy = false;
      };
      next.src = '/latest.jpg?t=' + Date.now();
    }

    async function refresh() {
      try {
        const r = await fetch('/state?t=' + Date.now(), { cache: 'no-store' });
        const s = await r.json();
        document.getElementById('flashBtn').textContent = 'Flash: ' + (s.flash ? 'ON' : 'OFF');
        document.getElementById('alertsBtn').textContent = 'Alerts: ' + (s.alerts ? 'ON' : 'OFF');
        const age = s.last_frame_age !== null ? `${s.last_frame_age}s ago` : 'no frames yet';
        document.getElementById('status').textContent =
          `Last frame: ${age} (${s.bytes} B) | Detector: ${s.reason}`;
        document.getElementById('alert').textContent = s.thief_alert ? 'THIEF ALERT' : '';

        const nowMs = Date.now();
        if (soundEnabled && s.thief_alert && (nowMs - lastBeepAt >= 3000)) {
          lastBeepAt = nowMs;
          playBeep();
          showPhoneNotification();
        }
      } catch (e) {}
    }

    async function toggle(key) {
      const r = await fetch('/state?t=' + Date.now(), { cache: 'no-store' });
      const s = await r.json();
      const body = {};
      body[key] = !s[key];
      await fetch('/state', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      refresh();
    }

    setInterval(pullFrame, 100);
    setInterval(refresh, 500);
    pullFrame();
    refresh();
  </script>
</body>
</html>
"""

def extract_human_boxes(pose_result, face_result, w_img, h_img):
    boxes = []

    if pose_result and pose_result.pose_landmarks:
        for landmarks in pose_result.pose_landmarks:
            visible = [lm for lm in landmarks if getattr(lm, "visibility", 1.0) >= 0.50]
            if len(visible) < 5:
                continue

            xs = [lm.x * w_img for lm in visible]
            ys = [lm.y * h_img for lm in visible]

            x1 = max(0, int(min(xs) - 18))
            y1 = max(0, int(min(ys) - 34))
            x2 = min(w_img, int(max(xs) + 18))
            y2 = min(h_img, int(max(ys) + 18))

            bw = x2 - x1
            bh = y2 - y1
            if bw >= 24 and bh >= 24:
                boxes.append((x1, y1, bw, bh))

    if not boxes and face_result and face_result.detections:
        for det in face_result.detections:
            bb = det.bounding_box
            x1 = max(0, int(bb.origin_x - 12))
            y1 = max(0, int(bb.origin_y - 26))
            x2 = min(w_img, int(bb.origin_x + bb.width + 12))
            y2 = min(h_img, int(bb.origin_y + bb.height + 12))
            bw = x2 - x1
            bh = y2 - y1
            if bw >= 20 and bh >= 20:
                boxes.append((x1, y1, bw, bh))

    return boxes

def detector_worker():
    global pending_frame, last_boxes, last_boxes_time
    global thief_alert, last_alert_time, last_reason

    pose_detector = None
    face_detector = None
    try:
        pose_detector, face_detector = create_detectors()
        with state_lock:
            last_reason = "watching-humans"
    except Exception as exc:
        with state_lock:
            last_reason = f"model-err:{type(exc).__name__}"

    prev_gray = None
    prev_centers = []
    frame_count = 0

    while True:
        work_event.wait()
        work_event.clear()

        with frame_lock:
            raw = pending_frame
            pending_frame = None
        if raw is None:
            continue

        with state_lock:
            run_alerts = alerts_enabled
        if not run_alerts:
            prev_gray = None
            prev_centers = []
            with state_lock:
                last_reason = "off"
            continue

        if pose_detector is None or face_detector is None:
            continue

        arr = np.frombuffer(raw, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None:
            continue

        frame_count += 1
        h_img, w_img = bgr.shape[:2]
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

        pose_res = pose_detector.detect(mp_image)
        face_res = None if pose_res.pose_landmarks else face_detector.detect(mp_image)
        boxes = extract_human_boxes(pose_res, face_res, w_img, h_img)

        gray = cv2.GaussianBlur(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), (11, 11), 0)
        reason = ""

        if boxes:
            centers = [(x + w // 2, y + h // 2) for (x, y, w, h) in boxes]
            moved = False

            if prev_centers and len(centers) == len(prev_centers):
                for (cx1, cy1), (cx2, cy2) in zip(centers, prev_centers):
                    if abs(cx1 - cx2) + abs(cy1 - cy2) >= 8:
                        moved = True
                        break

            if not moved and prev_gray is not None and prev_gray.shape == gray.shape:
                for (x, y, w, h) in boxes:
                    roi_diff = cv2.absdiff(prev_gray[y:y+h, x:x+w], gray[y:y+h, x:x+w])
                    if float(np.mean(roi_diff)) > 7.5:
                        moved = True
                        break

            prev_centers = centers
            reason = "human-movement" if moved else "human-head-body"
        else:
            prev_centers = []

        prev_gray = gray
        now = time.time()

        with state_lock:
            if boxes:
                last_boxes = boxes
                last_boxes_time = now
                thief_alert = True
                last_alert_time = now
                last_reason = reason
            elif now - last_alert_time > 3.0:
                thief_alert = False
                last_reason = f"watching-humans(f={frame_count})"

def ensure_worker_running():
    global worker_thread
    if worker_thread is not None and worker_thread.is_alive():
        return
    with worker_lock:
        if worker_thread is None or not worker_thread.is_alive():
            worker_thread = threading.Thread(target=detector_worker, daemon=True)
            worker_thread.start()

@app.route("/sw.js")
def service_worker():
    return Response(SW_JS, mimetype="application/javascript")

@app.route("/")
def index():
    return render_template_string(HTML_PAGE)

@app.route("/upload", methods=["POST"])
def upload():
    global latest_jpeg, pending_frame, last_frame_time

    raw = request.get_data()
    if not raw:
        return "0", 400

    ensure_worker_running()
    now = time.time()

    with state_lock:
        run_alerts = alerts_enabled
        current_flash = flash_on
        boxes = list(last_boxes) if (run_alerts and (now - last_boxes_time <= 1.2)) else []

    out_bytes = raw
    if boxes:
        arr = np.frombuffer(raw, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is not None:
            for (x, y, w, h) in boxes:
                cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 0, 255), 2)
                cv2.putText(
                    frame,
                    "THIEF ALERT",
                    (x, max(20, y - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (0, 0, 255),
                    2,
                )
            ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 68])
            if ok:
                out_bytes = encoded.tobytes()

    with frame_lock:
        latest_jpeg = out_bytes
        last_frame_time = now
        if run_alerts:
            pending_frame = raw
            work_event.set()

    return ("1" if current_flash else "0"), 200

@app.route("/latest.jpg")
def latest_jpg():
    with frame_lock:
        frame = latest_jpeg
    if frame is None:
        return "No frame yet", 404
    return Response(
        frame,
        mimetype="image/jpeg",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )

@app.route("/state", methods=["GET", "POST"])
def state():
    global flash_on, alerts_enabled, thief_alert, last_boxes, last_reason
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        with state_lock:
            if "flash" in data:
                flash_on = bool(data["flash"])
            if "alerts" in data:
                alerts_enabled = bool(data["alerts"])
                if not alerts_enabled:
                    thief_alert = False
                    last_boxes = []
                    last_reason = "off"
    with frame_lock:
        size = len(latest_jpeg) if latest_jpeg is not None else 0
        age = round(time.time() - last_frame_time, 1) if last_frame_time > 0 else None
    with state_lock:
        return jsonify(
            {
                "flash": flash_on,
                "alerts": alerts_enabled,
                "thief_alert": thief_alert,
                "last_frame_age": age,
                "bytes": size,
                "reason": last_reason,
            }
        )

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)

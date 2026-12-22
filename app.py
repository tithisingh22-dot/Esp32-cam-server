import time
import threading
import cv2
import numpy as np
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
last_reason = "waiting-for-frame"

flash_on = False
alerts_enabled = True
thief_alert = False
last_alert_time = 0.0

face_default = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
)
face_alt = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml"
)
profile_cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_profileface.xml"
)
upper_cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_upperbody.xml"
)

hog = cv2.HOGDescriptor()
hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())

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


def detect_face_or_body(gray, check_hog=False):
    h, w = gray.shape[:2]
    scale = 1.0
    work = gray
    if w < 320:
        scale = 320.0 / float(w)
        work = cv2.resize(gray, (320, int(h * scale)), interpolation=cv2.INTER_LINEAR)

    eq = cv2.equalizeHist(work)
    wh, ww = eq.shape[:2]

    # 1. Frontal & profile face + upper body (upright)
    for cascade, min_sz, label in (
        (face_default, (22, 22), "face"),
        (face_alt, (22, 22), "face"),
        (profile_cascade, (22, 22), "profile"),
        (upper_cascade, (38, 38), "upper-body"),
    ):
        if cascade.empty():
            continue
        hits = cascade.detectMultiScale(eq, scaleFactor=1.08, minNeighbors=2, minSize=min_sz)
        if len(hits) > 0:
            return [
                (int(x / scale), int(y / scale), int(bw / scale), int(bh / scale))
                for (x, y, bw, bh) in hits
            ], label

    # 2. Check flipped image for left/right profile faces
    flipped = cv2.flip(eq, 1)
    if not profile_cascade.empty():
        hits = profile_cascade.detectMultiScale(
            flipped, scaleFactor=1.1, minNeighbors=2, minSize=(22, 22)
        )
        if len(hits) > 0:
            return [
                (
                    int((ww - x - bw) / scale),
                    int(y / scale),
                    int(bw / scale),
                    int(bh / scale),
                )
                for (x, y, bw, bh) in hits
            ], "profile"

    # 3. Check 90/270-degree rotated views in case ESP32-CAM is mounted sideways
    for rot_code, map_fn in (
        (cv2.ROTATE_90_CLOCKWISE, lambda x, y, bw, bh: (y, wh - x - bw, bh, bw)),
        (cv2.ROTATE_90_COUNTERCLOCKWISE, lambda x, y, bw, bh: (ww - y - bh, x, bh, bw)),
    ):
        rot = cv2.rotate(eq, rot_code)
        hits = face_default.detectMultiScale(
            rot, scaleFactor=1.12, minNeighbors=2, minSize=(24, 24)
        )
        if len(hits) > 0:
            out = []
            for (x, y, bw, bh) in hits:
                ox, oy, obw, obh = map_fn(x, y, bw, bh)
                out.append((
                    max(0, int(ox / scale)),
                    max(0, int(oy / scale)),
                    int(obw / scale),
                    int(obh / scale),
                ))
            return out, "face-rot"

    # 4. Full-body HOG check (runs periodically so CPU stays fast)
    if check_hog:
        hog_scale = 240.0 / float(w)
        small = cv2.resize(gray, (240, max(120, int(h * hog_scale))))
        rects, weights = hog.detectMultiScale(
            small, winStride=(16, 16), padding=(8, 8), scale=1.08
        )
        boxes = []
        for (x, y, bw, bh), weight in zip(rects, weights):
            if float(weight) >= 0.30:
                boxes.append((
                    int(x / hog_scale),
                    int(y / hog_scale),
                    int(bw / hog_scale),
                    int(bh / hog_scale),
                ))
        if boxes:
            return boxes, "body"

    return [], ""


def detector_worker():
    global pending_frame, last_boxes, last_boxes_time
    global thief_alert, last_alert_time, last_reason

    bg_model = None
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
            bg_model = None
            with state_lock:
                last_reason = "off"
            continue

        arr = np.frombuffer(raw, dtype=np.uint8)
        gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            continue

        frame_count += 1
        h_img, w_img = gray.shape[:2]
        boxes = []
        reason = ""

        # 1. Check face / upper-body / full-body every 2nd frame (~5-8ms)
        if frame_count % 2 == 1:
            boxes, reason = detect_face_or_body(gray, check_hog=(frame_count % 6 == 1))

        # 2. Check human movement on every frame (< 2ms)
        blurred = cv2.GaussianBlur(gray, (13, 13), 0)
        changed_ratio = 0.0

        if bg_model is None or bg_model.shape != blurred.shape:
            bg_model = blurred.astype("float32")
        else:
            bg_uint8 = cv2.convertScaleAbs(bg_model)
            diff = cv2.absdiff(blurred, bg_uint8)
            _, thresh = cv2.threshold(diff, 15, 255, cv2.THRESH_BINARY)
            changed_ratio = float(np.count_nonzero(thresh)) / float(h_img * w_img)
            brightness_jump = abs(float(np.mean(blurred)) - float(np.mean(bg_uint8)))

            if changed_ratio > 0.92 and brightness_jump > 35.0:
                bg_model = blurred.astype("float32")
            else:
                if not boxes and 0.005 <= changed_ratio <= 0.92:
                    thresh = cv2.dilate(thresh, None, iterations=3)
                    contours, _ = cv2.findContours(
                        thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
                    )
                    frame_area = float(h_img * w_img)
                    for c in contours:
                        if cv2.contourArea(c) < frame_area * 0.006:
                            continue
                        x, y, w, h = cv2.boundingRect(c)
                        boxes.append((int(x), int(y), int(w), int(h)))
                    if boxes:
                        reason = f"motion({changed_ratio*100:.1f}%)"

                if not boxes and changed_ratio < 0.015:
                    cv2.accumulateWeighted(blurred, bg_model, 0.05)

        now = time.time()
        with state_lock:
            if boxes:
                last_boxes = boxes
                last_boxes_time = now
                thief_alert = True
                last_alert_time = now
                last_reason = reason
            elif now - last_alert_time > 4.0:
                thief_alert = False
                last_reason = f"watching(f={frame_count},m={changed_ratio*100:.1f}%)"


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

import time
import threading
import cv2
import numpy as np
from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)
app.json.compact = True

state_lock = threading.Lock()
frame_lock = threading.Lock()
detect_lock = threading.Lock()

latest_jpeg = None
last_frame_time = 0.0
last_detect_time = 0.0
prev_gray = None

last_human_boxes = []
last_human_time = 0.0
last_boxes = []
last_boxes_time = 0.0

flash_on = False
alerts_enabled = True
thief_alert = False
last_alert_time = 0.0

face_cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
)
profile_cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_profileface.xml"
)
upper_cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_upperbody.xml"
)
hog = cv2.HOGDescriptor()
if hasattr(cv2, "HOGDescriptor_getDefaultPeopleDetector"):
    hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
elif hasattr(hog, "getDefaultPeopleDetector"):
    hog.setSVMDetector(hog.getDefaultPeopleDetector())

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
        document.getElementById('status').textContent = `Last frame: ${age} (${s.bytes} B)`;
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

    setInterval(pullFrame, 120);
    setInterval(refresh, 500);
    pullFrame();
    refresh();
  </script>
</body>
</html>
"""

def boxes_overlap(a, b, pad=28):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return (
        ax < bx + bw + pad
        and ax + aw + pad > bx
        and ay < by + bh + pad
        and ay + ah + pad > by
    )

def detect_humans(gray, frame):
    found = []
    h_img, w_img = gray.shape[:2]

    if not face_cascade.empty():
        faces = face_cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5, minSize=(28, 28)
        )
        for (x, y, w, h) in faces:
            found.append((int(x), int(y), int(w), int(h)))

    if not profile_cascade.empty():
        profiles = profile_cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5, minSize=(28, 28)
        )
        for (x, y, w, h) in profiles:
            found.append((int(x), int(y), int(w), int(h)))

        flipped = cv2.flip(gray, 1)
        mirrored = profile_cascade.detectMultiScale(
            flipped, scaleFactor=1.1, minNeighbors=5, minSize=(28, 28)
        )
        for (x, y, w, h) in mirrored:
            found.append((int(w_img - x - w), int(y), int(w), int(h)))

    if not upper_cascade.empty():
        uppers = upper_cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=4, minSize=(42, 42)
        )
        for (x, y, w, h) in uppers:
            found.append((int(x), int(y), int(w), int(h)))

    if w_img >= 64 and h_img >= 128:
        rects, weights = hog.detectMultiScale(
            frame, winStride=(8, 8), padding=(8, 8), scale=1.05
        )
        for (x, y, w, h), weight in zip(rects, weights):
            if float(weight) >= 0.45:
                found.append((int(x), int(y), int(w), int(h)))

    return found

@app.route("/sw.js")
def service_worker():
    return Response(SW_JS, mimetype="application/javascript")

@app.route("/")
def index():
    return render_template_string(HTML_PAGE)

@app.route("/upload", methods=["POST"])
def upload():
    global latest_jpeg, last_frame_time, last_detect_time, prev_gray
    global last_human_boxes, last_human_time, last_boxes, last_boxes_time
    global thief_alert, last_alert_time

    raw = request.get_data()
    if not raw:
        return "0", 400

    arr = np.frombuffer(raw, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        return "0", 400

    with state_lock:
        run_alerts = alerts_enabled
        current_flash = flash_on

    now = time.time()
    detected = False

    if run_alerts and (now - last_detect_time >= 0.25) and detect_lock.acquire(blocking=False):
        last_detect_time = now
        try:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            blurred = cv2.GaussianBlur(gray, (15, 15), 0)

            human_boxes = detect_humans(gray, frame)
            if human_boxes:
                last_human_boxes = human_boxes
                last_human_time = now

            motion_boxes = []
            if prev_gray is not None and prev_gray.shape == blurred.shape:
                diff = cv2.absdiff(prev_gray, blurred)
                _, thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)
                thresh = cv2.dilate(thresh, None, iterations=2)
                contours, _ = cv2.findContours(
                    thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
                )
                min_area = max(450, int(frame.shape[0] * frame.shape[1] * 0.015))
                for c in contours:
                    if cv2.contourArea(c) >= min_area:
                        x, y, w, h = cv2.boundingRect(c)
                        motion_boxes.append((int(x), int(y), int(w), int(h)))

            prev_gray = blurred

            active_boxes = list(human_boxes)
            human_recently_seen = (now - last_human_time) <= 3.0
            if human_recently_seen and last_human_boxes:
                for mbox in motion_boxes:
                    if any(boxes_overlap(mbox, hbox) for hbox in last_human_boxes):
                        active_boxes.append(mbox)
                        last_human_time = now

            if active_boxes:
                detected = True
                last_boxes = active_boxes
                last_boxes_time = now
        finally:
            detect_lock.release()

    if run_alerts and (now - last_boxes_time <= 1.2):
        for (x, y, w, h) in last_boxes:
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

    ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    if not ok:
        return "0", 500

    with frame_lock:
        latest_jpeg = encoded.tobytes()
        last_frame_time = now

    with state_lock:
        if detected:
            thief_alert = True
            last_alert_time = now
        elif now - last_alert_time > 5.0:
            thief_alert = False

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
    global flash_on, alerts_enabled, thief_alert, last_boxes, last_human_boxes, last_human_time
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
                    last_human_boxes = []
                    last_human_time = 0.0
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
            }
        )

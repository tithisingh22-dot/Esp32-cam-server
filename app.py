import os
import time
import threading
import cv2
import numpy as np
from flask import Flask, Response, request, jsonify, render_template_string

app = Flask(__name__)

UPLOAD_KEY = os.environ.get("UPLOAD_KEY", "my-upload-key-9876")
VIEW_USER = os.environ.get("VIEW_USER", "admin")
VIEW_PASS = os.environ.get("VIEW_PASS", "my-view-pass-5432")

hog = cv2.HOGDescriptor()
hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())

lock = threading.Lock()
latest_raw_jpg = None
latest_boxes = []
flash_want = 0
alert_id = 0
last_alert_ts = 0.0
ALERT_COOLDOWN_SEC = 10

def auth_ok():
    auth = request.authorization
    return bool(auth and auth.username == VIEW_USER and auth.password == VIEW_PASS)

def require_auth():
    return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="ESP32-CAM"'})

@app.route("/upload", methods=["POST"])
def upload():
    global latest_raw_jpg, latest_boxes, alert_id, last_alert_ts
    if request.headers.get("X-Upload-Key") != UPLOAD_KEY:
        return "Forbidden", 403

    data = request.get_data()
    if not data:
        return "Empty", 400

    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    boxes = []
    if img is not None:
        up = cv2.resize(img, (320, 240))
        rects, _ = hog.detectMultiScale(up, winStride=(8, 8), padding=(8, 8), scale=1.05)
        for (x, y, w, h) in rects:
            boxes.append([int(x / 2), int(y / 2), int(w / 2), int(h / 2)])

    now = time.time()
    with lock:
        latest_raw_jpg = data
        latest_boxes = boxes
        if boxes and (now - last_alert_ts >= ALERT_COOLDOWN_SEC):
            last_alert_ts = now
            alert_id += 1

    return f"FLASH={flash_want}", 200

@app.route("/status")
def status():
    if not auth_ok():
        return require_auth()
    with lock:
        return jsonify({"alert_id": alert_id, "thief": len(latest_boxes) > 0})

@app.route("/frame.jpg")
def frame_jpg():
    if not auth_ok():
        return require_auth()
    with lock:
        raw = latest_raw_jpg
        boxes = list(latest_boxes)
    if raw is None:
        return "Waiting for camera", 503

    arr = np.frombuffer(raw, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return "Decode error", 500

    out = cv2.resize(img, (480, 360), interpolation=cv2.INTER_NEAREST)
    sx, sy = 480.0 / img.shape[1], 360.0 / img.shape[0]
    for (x, y, w, h) in boxes:
        x1, y1 = int(x * sx), int(y * sy)
        x2, y2 = int((x + w) * sx), int((y + h) * sy)
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), 3)
        ty = max(24, y1)
        cv2.rectangle(out, (x1, ty - 22), (x1 + 78, ty), (0, 0, 255), -1)
        cv2.putText(out, "THIEF", (x1 + 6, ty - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)

    ok, enc = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    if not ok:
        return "Encode error", 500
    resp = Response(enc.tobytes(), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp

@app.route("/flash", methods=["POST"])
def toggle_flash():
    global flash_want
    if not auth_ok():
        return require_auth()
    flash_want = 0 if flash_want else 1
    return "Flash: ON" if flash_want else "Flash: OFF"

PAGE_HTML = """<!DOCTYPE html><html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ESP32-CAM Live</title>
<style>
body{font-family:sans-serif;text-align:center;background:#111;color:#fff;margin:12px}
#banner{display:none;background:#d60000;color:#fff;font-weight:bold;padding:10px;border-radius:6px;margin-bottom:10px}
img{width:100%;max-width:480px;border-radius:8px;background:#000}
button{margin:10px 6px;padding:12px 18px;font-size:15px;border:0;border-radius:6px}
</style></head><body>
<h3>Home Live Video</h3>
<div id="banner">THIEF DETECTED</div>
<img id="cam" src="/frame.jpg">
<div>
  <button id="nb" onclick="enableAlerts()">Enable Alerts</button>
  <button id="fb" onclick="toggleFlash()">Flash Toggle</button>
</div>
<script>
const img = document.getElementById('cam');
const banner = document.getElementById('banner');
let seenAlert = 0;

function enableAlerts() {
  if ('Notification' in window) {
    Notification.requestPermission().then(p => {
      document.getElementById('nb').innerText = (p === 'granted') ? 'Alerts: ON' : 'Alerts Blocked';
    });
  }
}

function beep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    osc.frequency.value = 880;
    osc.connect(ctx.destination);
    osc.start();
    setTimeout(() => { osc.stop(); ctx.close(); }, 250);
  } catch (e) {}
}

function nextFrame() {
  const l = new Image();
  l.onload = () => { img.src = l.src; setTimeout(nextFrame, 120); };
  l.onerror = () => setTimeout(nextFrame, 500);
  l.src = '/frame.jpg?t=' + Date.now();
}
nextFrame();

setInterval(() => {
  fetch('/status').then(r => r.json()).then(s => {
    banner.style.display = s.thief ? 'block' : 'none';
    if (s.alert_id > seenAlert) {
      if (seenAlert !== 0) {
        beep();
        if ('Notification' in window && Notification.permission === 'granted') {
          new Notification('THIEF', { body: 'Human detected on your home ESP32-CAM.' });
        }
      }
      seenAlert = s.alert_id;
    }
  }).catch(() => {});
}, 1000);

function toggleFlash() {
  fetch('/flash', { method: 'POST' })
    .then(r => r.text())
    .then(t => { document.getElementById('fb').innerText = t; });
}
</script></body></html>"""

@app.route("/")
def index():
    if not auth_ok():
        return require_auth()
    return render_template_string(PAGE_HTML)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), threaded=True)

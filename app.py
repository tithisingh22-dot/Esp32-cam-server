import os
import threading
import time
from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)

lock = threading.Lock()
latest_frame = None
last_upload_ts = 0.0
last_alert_ts = 0.0
alert_active = False

state = {
    "flash": False,
    "alerts": True,
}

# Initialize OpenCV HOG person detector safely so startup never crashes
cv2 = None
np = None
hog = None
detector_status = "disabled"

try:
    import cv2 as _cv2
    import numpy as _np

    cv2 = _cv2
    np = _np
    if hasattr(cv2, "HOGDescriptor") and hasattr(
        cv2, "HOGDescriptor_getDefaultPeopleDetector"
    ):
        _hog = cv2.HOGDescriptor()
        _hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        hog = _hog
        detector_status = "hog"
    else:
        detector_status = "missing_hog"
except Exception as exc:
    detector_status = f"error: {exc}"

PAGE_HTML = """
<!doctype html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ESP32-CAM Live</title>
  <style>
    body { font-family: sans-serif; background: #111; color: #eee; text-align: center; margin: 0; padding: 16px; }
    img { width: 100%; max-width: 480px; border-radius: 8px; background: #000; border: 2px solid #333; }
    .row { margin: 12px 0; display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; }
    button { padding: 12px 18px; font-size: 16px; border: 0; border-radius: 8px; cursor: pointer; }
    .on { background: #16a34a; color: #fff; }
    .off { background: #374151; color: #fff; }
    .alert { color: #f87171; font-weight: bold; min-height: 24px; }
    .meta { color: #9ca3af; font-size: 13px; }
  </style>
</head>
<body>
  <h2>ESP32-CAM Remote View</h2>
  <p id="alertBanner" class="alert"></p>
  <img src="/stream" alt="Waiting for camera stream...">
  <div class="row">
    <button id="flashBtn" class="off" onclick="toggleKey('flash')">Flash: OFF</button>
    <button id="alertsBtn" class="on" onclick="toggleKey('alerts')">Alerts: ON</button>
  </div>
  <p id="status" class="meta">Checking camera...</p>
  <script>
    let current = { flash: false, alerts: true };
    function paint() {
      const f = document.getElementById('flashBtn');
      const a = document.getElementById('alertsBtn');
      f.textContent = 'Flash: ' + (current.flash ? 'ON' : 'OFF');
      f.className = current.flash ? 'on' : 'off';
      a.textContent = 'Alerts: ' + (current.alerts ? 'ON' : 'OFF');
      a.className = current.alerts ? 'on' : 'off';
    }
    async function refresh() {
      try {
        const r = await fetch('/state');
        const d = await r.json();
        current.flash = !!d.flash;
        current.alerts = !!d.alerts;
        paint();
        document.getElementById('alertBanner').textContent =
          d.alert_active ? 'THIEF ALERT: Person detected!' : '';
        document.getElementById('status').textContent =
          'Detector: ' + d.detector + ' | Last frame: ' +
          (d.seconds_since_frame === null ? 'none yet' : d.seconds_since_frame + 's ago');
      } catch (e) {}
    }
    async function toggleKey(key) {
      const body = {};
      body[key] = !current[key];
      await fetch('/state', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      refresh();
    }
    refresh();
    setInterval(refresh, 1500);
  </script>
</body>
</html>
"""


def process_frame(raw_bytes):
    global alert_active, last_alert_ts
    if hog is None or cv2 is None or np is None:
        return raw_bytes

    try:
        arr = np.frombuffer(raw_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return raw_bytes

        rects, _ = hog.detectMultiScale(
            frame, winStride=(4, 4), padding=(8, 8), scale=1.05
        )
        detected = len(rects) > 0
        for (x, y, w, h) in rects:
            cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 0, 255), 2)

        now = time.time()
        if detected and state["alerts"]:
            alert_active = True
            last_alert_ts = now
        elif now - last_alert_ts > 5:
            alert_active = False

        ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if ok:
            return encoded.tobytes()
    except Exception:
        pass
    return raw_bytes


@app.route("/")
def index():
    return render_template_string(PAGE_HTML)


@app.route("/health")
def health():
    return jsonify({"ok": True, "detector": detector_status})


@app.route("/upload", methods=["POST"])
def upload():
    global latest_frame, last_upload_ts
    data = request.get_data()
    if not data:
        return jsonify({"ok": False, "error": "empty body"}), 400

    processed = process_frame(data)
    with lock:
        latest_frame = processed
        last_upload_ts = time.time()

    return jsonify(
        {
            "ok": True,
            "flash": state["flash"],
            "alerts": state["alerts"],
            "alert_active": alert_active,
        }
    )


@app.route("/state", methods=["GET", "POST"])
def handle_state():
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        if "flash" in payload:
            state["flash"] = bool(payload["flash"])
        if "alerts" in payload:
            state["alerts"] = bool(payload["alerts"])

    age = None if last_upload_ts == 0 else round(time.time() - last_upload_ts, 1)
    return jsonify(
        {
            "flash": state["flash"],
            "alerts": state["alerts"],
            "alert_active": alert_active,
            "detector": detector_status,
            "seconds_since_frame": age,
        }
    )


def frame_generator():
    while True:
        with lock:
            frame = latest_frame
        if frame is not None:
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
            )
        time.sleep(0.15)


@app.route("/stream")
def stream():
    return Response(
        frame_generator(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

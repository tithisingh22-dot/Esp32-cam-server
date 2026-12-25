import base64
import json
import os
import time
import threading
import cv2
import numpy as np
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask, Response, jsonify, render_template_string, request

try:
    from pywebpush import webpush, WebPushException
    HAS_WEBPUSH = True
except Exception as import_err:
    HAS_WEBPUSH = False
    WEBPUSH_IMPORT_ERR = str(import_err)
else:
    WEBPUSH_IMPORT_ERR = ""

app = Flask(__name__)
app.json.compact = True

PUSH_COOLDOWN_SEC = 10.0
SUBS_FILE = "/tmp/push_subs.json"
VAPID_PEM_FILE = "/tmp/vapid_valid.pem"

def init_vapid():
    if not HAS_WEBPUSH:
        return None, ""

    priv = None
    if os.path.exists(VAPID_PEM_FILE):
        try:
            with open(VAPID_PEM_FILE, "rb") as f:
                priv = serialization.load_pem_private_key(f.read(), password=None)
        except Exception:
            priv = None

    if priv is None:
        priv = ec.generate_private_key(ec.SECP256R1())
        pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
        tmp_pem = f"{VAPID_PEM_FILE}.tmp.{os.getpid()}"
        with open(tmp_pem, "wb") as f:
            f.write(pem)
        os.replace(tmp_pem, VAPID_PEM_FILE)

    pub_bytes = priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")
    return VAPID_PEM_FILE, pub_b64

VAPID_PEM_PATH, VAPID_PUBLIC_KEY = init_vapid()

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
last_push_time = 0.0
last_push_status = "none" if HAS_WEBPUSH else f"err:{WEBPUSH_IMPORT_ERR[:24]}"

def load_subscriptions():
    if not os.path.exists(SUBS_FILE):
        return []
    try:
        with open(SUBS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []

def save_subscriptions(subs):
    try:
        tmp_sub = f"{SUBS_FILE}.tmp.{os.getpid()}"
        with open(tmp_sub, "w", encoding="utf-8") as f:
            json.dump(subs, f)
        os.replace(tmp_sub, SUBS_FILE)
    except Exception:
        pass

push_subscriptions = load_subscriptions()

def send_web_push_all(reason_text):
    global last_push_status
    if not HAS_WEBPUSH or not VAPID_PEM_PATH:
        with state_lock:
            last_push_status = "no-pywebpush"
        return "no-pywebpush"

    with state_lock:
        subs = list(push_subscriptions)
    if not subs:
        with state_lock:
            last_push_status = "no-subs"
        return "no-subs"

    payload = json.dumps({
        "title": "THIEF ALERT",
        "body": f"Human detected ({reason_text}) on ESP32-CAM",
    })

    dead_endpoints = []
    sent_count = 0
    err_msg = ""

    for sub in subs:
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=VAPID_PEM_PATH,
                vapid_claims={"sub": "mailto:alert@esp32cam.local"},
                ttl=60,
            )
            sent_count += 1
        except WebPushException as exc:
            code = exc.response.status_code if exc.response is not None else 0
            err_msg = f"http-{code}"
            if code in (404, 410):
                dead_endpoints.append(sub.get("endpoint"))
        except Exception as exc:
            err_msg = type(exc).__name__

    if dead_endpoints:
        with state_lock:
            push_subscriptions[:] = [
                s for s in push_subscriptions if s.get("endpoint") not in dead_endpoints
            ]
            save_subscriptions(push_subscriptions)

    status = f"sent:{sent_count}" if sent_count > 0 else f"fail:{err_msg}"
    with state_lock:
        last_push_status = status
    return status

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
self.addEventListener('install', function(event) {
  self.skipWaiting();
});

self.addEventListener('activate', function(event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', function(event) {
  let data = { title: 'THIEF ALERT', body: 'Human detected on ESP32-CAM' };
  if (event.data) {
    try {
      data = event.data.json();
    } catch (e) {
      data.body = event.data.text();
    }
  }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      tag: 'esp32-thief-' + Date.now(),
      renotify: true,
      requireInteraction: true,
      vibrate: [500, 150, 500, 150, 800],
      data: { url: '/?autobeep=1' }
    })
  );
});

self.addEventListener('notificationclick', function(event) {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/?autobeep=1';
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(list) {
      for (const c of list) {
        if ('focus' in c) {
          c.postMessage({ type: 'PLAY_ALARM' });
          return c.focus();
        }
      }
      if (clients.openWindow) return clients.openWindow(targetUrl);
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
    button { padding: 12px 14px; margin: 5px; font-size: 0.9rem; font-weight: 600; color: #fff; background: #18a34a; border: none; border-radius: 8px; cursor: pointer; }
    #notifyBtn { background: #2563eb; }
    #testBtn { background: #7c3aed; }
  </style>
</head>
<body>
  <h2>ESP32-CAM Remote View</h2>
  <div id="alert" class="alert"></div>
  <img id="cam" alt="Live camera">
  <div>
    <button id="flashBtn" onclick="toggle('flash')">Flash: OFF</button>
    <button id="alertsBtn" onclick="toggle('alerts')">Alerts: ON</button>
    <button id="notifyBtn" onclick="enableBackgroundPush()">Enable Background Alert</button>
    <button id="testBtn" onclick="sendTestPush()">Test Push (4s)</button>
  </div>
  <p id="status">Checking camera...</p>
  <script>
    const VAPID_PUBLIC_KEY = {{ vapid_key | tojson }};
    const img = document.getElementById('cam');
    let busy = false;
    let soundEnabled = false;
    let lastBeepAt = 0;

    function urlBase64ToUint8Array(base64String) {
      const padding = '='.repeat((4 - base64String.length % 4) % 4);
      const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
      const rawData = window.atob(base64);
      const outputArray = new Uint8Array(rawData.length);
      for (let i = 0; i < rawData.length; ++i) {
        outputArray[i] = rawData.charCodeAt(i);
      }
      return outputArray;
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

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
      navigator.serviceWorker.addEventListener('message', (event) => {
        if (event.data && event.data.type === 'PLAY_ALARM') {
          soundEnabled = true;
          playBeep();
        }
      });
    }

    if (window.location.search.includes('autobeep=1')) {
      soundEnabled = true;
      playBeep();
    }

    async function enableBackgroundPush() {
      soundEnabled = true;
      lastBeepAt = 0;
      playBeep();
      const btn = document.getElementById('notifyBtn');

      if (!('Notification' in window) || !('serviceWorker' in navigator) || !('PushManager' in window)) {
        btn.textContent = 'Push Not Supported';
        return;
      }

      const perm = await Notification.requestPermission();
      if (perm !== 'granted') {
        btn.textContent = 'Permission Blocked';
        return;
      }

      if (!VAPID_PUBLIC_KEY) {
        btn.textContent = 'Server VAPID Missing';
        return;
      }

      try {
        btn.textContent = 'Subscribing...';
        const reg = await navigator.serviceWorker.ready;
        const oldSub = await reg.pushManager.getSubscription();
        if (oldSub) {
          await oldSub.unsubscribe();
        }
        const sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC_KEY)
        });
        const res = await fetch('/subscribe', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(sub.toJSON())
        });
        const data = await res.json();
        btn.textContent = data.ok ? 'Background Alert: ON' : 'Subscribe Failed';
        refresh();
      } catch (e) {
        btn.textContent = 'Err: ' + (e.message || 'Retry');
      }
    }

    async function sendTestPush() {
      const btn = document.getElementById('testBtn');
      btn.textContent = 'Lock phone now (4s)...';
      try {
        const res = await fetch('/test-push', { method: 'POST' });
        const data = await res.json();
        if (data.subs === 0) {
          btn.textContent = 'Tap Blue Button First!';
          setTimeout(() => { btn.textContent = 'Test Push (4s)'; }, 2500);
          return;
        }
      } catch (e) {}
      setTimeout(() => {
        btn.textContent = 'Test Push (4s)';
        refresh();
      }, 4500);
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
          `Last frame: ${age} (${s.bytes} B) | ${s.reason} | Subs:${s.subs} (${s.push_status})`;
        document.getElementById('alert').textContent = s.thief_alert ? 'THIEF ALERT' : '';

        const nowMs = Date.now();
        if (soundEnabled && s.thief_alert && (nowMs - lastBeepAt >= 3000)) {
          lastBeepAt = nowMs;
          playBeep();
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

def boxes_overlap(box_a, box_b, pad=30):
    ax1, ay1, aw, ah = box_a
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx1, by1, bw, bh = box_b
    bx1, by1 = bx1 - pad, by1 - pad
    bx2, by2 = bx1 + bw + (2 * pad), by1 + bh + (2 * pad)
    return not (ax2 < bx1 or ax1 > bx2 or ay2 < by1 or ay1 > by2)

def detect_human_only(gray, check_hog=True):
    h, w = gray.shape[:2]
    scale = 1.0
    work = gray
    if w < 320:
        scale = 320.0 / float(w)
        work = cv2.resize(gray, (320, int(h * scale)), interpolation=cv2.INTER_LINEAR)

    eq = cv2.equalizeHist(work)
    wh, ww = eq.shape[:2]

    for cascade, min_n, min_sz, label in (
        (face_default, 5, (28, 28), "human-face"),
        (face_alt, 5, (28, 28), "human-face"),
        (profile_cascade, 5, (28, 28), "human-profile"),
        (upper_cascade, 6, (52, 52), "human-upper-body"),
    ):
        if cascade.empty():
            continue
        hits = cascade.detectMultiScale(
            eq, scaleFactor=1.1, minNeighbors=min_n, minSize=min_sz
        )
        if len(hits) > 0:
            boxes = []
            for (x, y, bw, bh) in hits:
                x1 = max(0, int((x - 6) / scale))
                y1 = max(0, int((y - 16) / scale))
                w1 = min(w - x1, int((bw + 12) / scale))
                h1 = min(h - y1, int((bh + 22) / scale))
                boxes.append((x1, y1, w1, h1))
            return boxes, label

    flipped = cv2.flip(eq, 1)
    if not profile_cascade.empty():
        hits = profile_cascade.detectMultiScale(
            flipped, scaleFactor=1.1, minNeighbors=5, minSize=(28, 28)
        )
        if len(hits) > 0:
            boxes = []
            for (x, y, bw, bh) in hits:
                fx = ww - x - bw
                x1 = max(0, int((fx - 6) / scale))
                y1 = max(0, int((y - 16) / scale))
                w1 = min(w - x1, int((bw + 12) / scale))
                h1 = min(h - y1, int((bh + 22) / scale))
                boxes.append((x1, y1, w1, h1))
            return boxes, "human-profile"

    if check_hog:
        hog_scale = 240.0 / float(w)
        small = cv2.resize(gray, (240, max(120, int(h * hog_scale))))
        rects, weights = hog.detectMultiScale(
            small, winStride=(16, 16), padding=(8, 8), scale=1.08
        )
        boxes = []
        for (x, y, bw, bh), weight in zip(rects, weights):
            if float(weight) >= 0.50:
                boxes.append((
                    int(x / hog_scale),
                    int(y / hog_scale),
                    int(bw / hog_scale),
                    int(bh / hog_scale),
                ))
        if boxes:
            return boxes, "human-body"

    return [], ""

def detector_worker():
    global pending_frame, last_boxes, last_boxes_time
    global thief_alert, last_alert_time, last_reason, last_push_time

    prev_blurred = None
    frame_count = 0
    human_streak = 0
    last_human_seen = 0.0
    last_human_boxes = []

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
            prev_blurred = None
            human_streak = 0
            last_human_boxes = []
            with state_lock:
                last_reason = "off"
            continue

        arr = np.frombuffer(raw, dtype=np.uint8)
        gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            continue

        frame_count += 1
        h_img, w_img = gray.shape[:2]
        now = time.time()

        boxes, reason = detect_human_only(gray, check_hog=(frame_count % 3 == 1))

        if boxes:
            human_streak += 1
            last_human_seen = now
            last_human_boxes = boxes
        else:
            human_streak = 0

        blurred = cv2.GaussianBlur(gray, (15, 15), 0)
        if (
            not boxes
            and last_human_boxes
            and (now - last_human_seen <= 1.0)
            and prev_blurred is not None
            and prev_blurred.shape == blurred.shape
        ):
            diff = cv2.absdiff(prev_blurred, blurred)
            _, thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)
            changed_ratio = float(np.count_nonzero(thresh)) / float(h_img * w_img)
            if 0.02 <= changed_ratio <= 0.85:
                thresh = cv2.dilate(thresh, None, iterations=2)
                contours, _ = cv2.findContours(
                    thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
                )
                frame_area = float(h_img * w_img)
                for c in contours:
                    if cv2.contourArea(c) < frame_area * 0.025:
                        continue
                    x, y, w, h = cv2.boundingRect(c)
                    cand = (int(x), int(y), int(w), int(h))
                    aspect = float(h) / float(max(1, w))
                    if (0.45 <= aspect <= 3.2) and any(
                        boxes_overlap(cand, hb) for hb in last_human_boxes
                    ):
                        boxes.append(cand)
                if boxes:
                    reason = "human-movement"

        prev_blurred = blurred

        should_push = False
        with state_lock:
            if human_streak >= 2 or reason == "human-movement":
                last_boxes = boxes
                last_boxes_time = now
                thief_alert = True
                last_alert_time = now
                last_reason = reason
                if now - last_push_time >= PUSH_COOLDOWN_SEC:
                    last_push_time = now
                    should_push = True
            elif now - last_alert_time > 3.5:
                thief_alert = False
                last_reason = f"watching(f={frame_count})"

        if should_push:
            threading.Thread(
                target=send_web_push_all, args=(reason,), daemon=True
            ).start()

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
    return Response(
        SW_JS,
        mimetype="application/javascript",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )

@app.route("/")
def index():
    return render_template_string(HTML_PAGE, vapid_key=VAPID_PUBLIC_KEY)

@app.route("/subscribe", methods=["POST"])
def subscribe():
    sub = request.get_json(silent=True)
    if not sub or not sub.get("endpoint"):
        return jsonify({"ok": False}), 400
    with state_lock:
        push_subscriptions[:] = [
            s for s in push_subscriptions if s.get("endpoint") != sub["endpoint"]
        ]
        push_subscriptions.append(sub)
        save_subscriptions(push_subscriptions)
    return jsonify({"ok": True, "subs": len(push_subscriptions)})

@app.route("/test-push", methods=["POST"])
def test_push():
    with state_lock:
        count = len(push_subscriptions)
    if count == 0:
        return jsonify({"ok": False, "subs": 0})

    def delayed_send():
        time.sleep(4.0)
        send_web_push_all("test-alert")

    threading.Thread(target=delayed_send, daemon=True).start()
    return jsonify({"ok": True, "subs": count})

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
                "subs": len(push_subscriptions),
                "push_status": last_push_status,
            }
        )

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)

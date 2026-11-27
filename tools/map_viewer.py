#!/usr/bin/env python3
"""Принимает UDP-датаграммы geo-tracker и показывает точки на карте в браузере.

Нужны пакет protobuf и модуль points_pb2, как для tools/udp_receiver.py:

    protoc -Iproto --python_out=tools proto/points.proto
    python3 tools/map_viewer.py --port 6767 --http-port 8080

Дальше открыть http://localhost:8080. Карта обновляется каждые 500 мс,
цвет точки — камера, за точкой тянется след трека.
"""

import argparse
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import points_pb2  # noqa: E402

LOCK = threading.Lock()
TRACKS = {}      # (camera_id, object_id) -> {"cam","id","name","conf","seen","trail":[[ts,lat,lng],...]}
CAMERAS = {}     # camera_id -> время последнего кадра
STATS = {"seq": None, "lost": 0, "datagrams": 0}
TRAIL_SEC = 30.0
TTL_SEC = 10.0


def receive(host, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, port))
    print(f"listening UDP on {host}:{port}", file=sys.stderr)
    while True:
        data, addr = sock.recvfrom(65535)
        batch = points_pb2.Batch()
        try:
            batch.ParseFromString(data)
        except Exception as e:  # noqa: BLE001
            print(f"{addr[0]}: cannot parse {len(data)} bytes: {e}", file=sys.stderr)
            continue
        now = time.time()
        with LOCK:
            if STATS["seq"] is not None and batch.sequence > STATS["seq"] + 1:
                STATS["lost"] += batch.sequence - STATS["seq"] - 1
            STATS["seq"] = batch.sequence
            STATS["datagrams"] += 1
            for frame in batch.frames:
                CAMERAS[frame.camera_id] = now
                for d in frame.detections:
                    t = TRACKS.setdefault((frame.camera_id, d.object_id), {
                        "cam": frame.camera_id, "id": d.object_id, "trail": []})
                    t.update(name=d.name, conf=d.confidence, seen=now)
                    t["trail"].append([frame.timestamp, d.lat, d.lng])
                    t["trail"] = [p for p in t["trail"] if p[0] >= frame.timestamp - TRAIL_SEC]
            for key in [k for k, t in TRACKS.items() if now - t["seen"] > TTL_SEC]:
                del TRACKS[key]


def snapshot():
    now = time.time()
    with LOCK:
        return {
            "tracks": list(TRACKS.values()),
            "cameras": {str(c): round(now - t, 1) for c, t in CAMERAS.items()},
            "stats": STATS,
        }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/points":
            body, ctype = json.dumps(snapshot()).encode(), "application/json"
        elif self.path == "/":
            body, ctype = PAGE.encode(), "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # не засорять консоль запросами /points
        pass


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Geotracker points</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
 html,body,#map{height:100%;margin:0}
 #panel{position:absolute;top:10px;right:10px;z-index:1000;background:#fff;padding:8px 12px;
        font:13px monospace;border-radius:4px;box-shadow:0 1px 4px rgba(0,0,0,.4);white-space:pre}
</style></head><body>
<div id="map"></div><div id="panel">ждём данные…</div>
<script>
const map = L.map('map').setView([55.972, 37.414], 14);
L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
            {maxZoom: 19, attribution: '© OpenStreetMap'}).addTo(map);
const colors = ['#e6194b','#3cb44b','#4363d8','#f58231','#911eb4','#42d4f4','#f032e6','#9a6324'];
const layer = L.layerGroup().addTo(map);
let fitted = false;

async function refresh() {
  const r = await fetch('/points');
  const d = await r.json();
  layer.clearLayers();
  const pts = [];
  for (const t of d.tracks) {
    const color = colors[t.cam % colors.length];
    const trail = t.trail.map(p => [p[1], p[2]]);
    const last = trail[trail.length - 1];
    pts.push(last);
    L.polyline(trail, {color, weight: 2, opacity: 0.6}).addTo(layer);
    L.circleMarker(last, {radius: 6, color, fillColor: color, fillOpacity: 0.9})
      .bindTooltip(`cam ${t.cam} id ${t.id} ${t.name} ${t.conf.toFixed(2)}`, {permanent: true, direction: 'top'})
      .addTo(layer);
  }
  if (!fitted && pts.length) { map.fitBounds(L.latLngBounds(pts).pad(0.5)); fitted = true; }
  const cams = Object.entries(d.cameras).map(([c, age]) => `cam ${c}: ${age}s назад`).join('\\n');
  document.getElementById('panel').textContent =
    `датаграмм: ${d.stats.datagrams}  потеряно: ${d.stats.lost}\\nтреков: ${d.tracks.length}\\n${cams}`;
}
setInterval(() => refresh().catch(console.error), 500);
</script></body></html>
"""


def main():
    global TRAIL_SEC, TTL_SEC
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="0.0.0.0", help="адрес для приёма UDP")
    parser.add_argument("--port", type=int, default=6767, help="UDP-порт, как receiver-port в [udp]")
    parser.add_argument("--http-port", type=int, default=8080, help="порт веб-страницы с картой")
    parser.add_argument("--trail", type=float, default=TRAIL_SEC, help="длина следа трека, секунд")
    parser.add_argument("--ttl", type=float, default=TTL_SEC,
                        help="через сколько секунд без обновлений убирать трек с карты")
    args = parser.parse_args()
    TRAIL_SEC, TTL_SEC = args.trail, args.ttl

    threading.Thread(target=receive, args=(args.host, args.port), daemon=True).start()
    print(f"map: http://localhost:{args.http_port}", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", args.http_port), Handler).serve_forever()


if __name__ == "__main__":
    main()


# Raspberry Pi Camera Station

Web camera station for Raspberry Pi 4B + Raspberry Pi OS Lite 64-bit + CSI OV5647.

## What is included

- CSI camera capture with Picamera2; optional USB/UVC capture.
- Local TCP frame transport (`127.0.0.1:5555`): 4-byte big-endian JPEG length + JPEG bytes.
- Separate local control socket (`127.0.0.1:5556`) for runtime profile and camera-control commands.
- Flask + Waitress web application, MJPEG stream, snapshot and JSON API.
- Camera profiles: Performance (640x480/60), Balanced (1280x720/30), Full HD (1920x1080/30), Quality (2592x1944/15). Actual supported modes depend on sensor/driver; OV5647 mode table should be checked with `rpicam-hello --list-cameras`.
- JPEG quality, exposure time, analogue gain, brightness, contrast, saturation and AWB controls (driver-dependent).
- Crash-safe segmented recording (MKV, MJPEG stream copy via ffmpeg, 60 s segments), snapshot download, archive management and periodic JPEG timelapse (start/stop).
- System metrics: CPU temperature, load average, RAM, uptime, disk and network interface counters, undervoltage/throttle flags when `vcgencmd` is available.
- OpenCV motion detection and QR decode; ArUco (DICT_4X4_250, includes IDs through 101) when `cv2.aruco` is present; optional YOLO tracking when Ultralytics and a local model are installed.
- Responsive browser UI with five sections, glassmorphism styling, graphite/burgundy palette, bottom navigation and optional light theme.
- systemd services for capture and web server.
- Optional MediaMTX + FFmpeg relay recipe for RTSP and WebRTC.

## Install on Raspberry Pi OS Lite 64-bit

Copy this directory to the Pi, then:

```bash
cd camera_station
sudo bash install.sh
```

The installer uses Debian packages for Picamera2/OpenCV/NumPy and a virtual environment with `--system-site-packages` so the venv can see the Raspberry Pi OS camera stack. Flask and Waitress are installed into that venv.

Open `http://<PI-IP>:8000` from a device on the same trusted LAN.

Check services:

```bash
sudo systemctl status camera-capture camera-server
journalctl -u camera-capture -f
journalctl -u camera-server -f
```

Restart after changes:

```bash
sudo systemctl restart camera-capture camera-server
```

## Authentication, IP binding and roles

Two roles:

- **Viewer** (not signed in): sees the live video and snapshot only (`/`, `/stream`, `/snapshot.jpg`, public part of `/api/status`).
- **Administrator** (signed in): camera settings, recording, archive, computer vision, timelapse, system status and administrator directory.

Administrator login requires **both** a valid username/password and the exact client IP assigned to that account. One account can have only one configured IP. The server reads the address from `request.remote_addr`; do not put the application behind a reverse proxy unless it is configured to pass the real client address safely.

For the legacy single-account installation, edit `/etc/camera-station.env`:

```ini
CAM_USER=admin
CAM_PASS_HASH=<hash>
CAM_ALLOWED_IP=192.168.1.25  # IP of the computer/tablet used to sign in
CAM_PUBLIC_VIEW=1
CAM_SESSION_HOURS=12
CAM_COOKIE_SECURE=0
```

For multiple administrators, use `CAM_ADMINS` instead of `CAM_USER`/`CAM_PASS_HASH`. It is a JSON object; each entry must contain a password hash and exactly one IP address:

```ini
CAM_ADMINS={"admin":{"password_hash":"scrypt:...","ip":"192.168.1.25"},"operator":{"password_hash":"scrypt:...","ip":"192.168.1.26"}}
```

Generate each hash with:

```bash
/opt/camera-station/.venv/bin/python /opt/camera-station/server.py --hash-password
```

Put the resulting hash in the JSON value. Protect `/etc/camera-station.env` (`sudo chmod 600 /etc/camera-station.env`) and restart with `sudo systemctl restart camera-server`. The System tab displays administrator count and login/IP pairs; password material is never sent to the browser. The `/api/admins` endpoint is administrator-only.

The installer creates the legacy `admin` account but leaves `CAM_ALLOWED_IP` blank. Set it to the client device's LAN IP before attempting to sign in. A blank or incorrect IP denies login. Reserve that client IP in the router's DHCP settings or configure a static address; otherwise a changing address will lock the account out. To see the address on Windows, run `ipconfig` and use the IPv4 address of the active Wi-Fi/Ethernet adapter.

Browser login creates a server-side session (random token in an HttpOnly, SameSite=Lax cookie, bound to the same IP and revoked on logout or server restart). Every state-changing request needs the `X-CSRF-Token` header returned by `/api/me` and must come from the same origin. Five failed logins from one address block it for five minutes. Scripts can use HTTP Basic (`curl -u admin:password`), which also enforces the account's IP binding.

HTTP is not encrypted: on plain HTTP the password and session cookie can be intercepted by anyone on the same network. Keep it on a trusted LAN or put it behind HTTPS (Caddy/nginx) or a VPN, and set `CAM_COOKIE_SECURE=1` when using HTTPS. Do not expose port 8000 directly to the Internet. Sessions are cleared when the server restarts.

## Camera controls / API

```bash
curl -u camera:password -X POST http://PI-IP:8000/api/camera \
  -H 'Content-Type: application/json' -d '{"profile":"fullhd"}'

curl -u camera:password -X POST http://PI-IP:8000/api/camera \
  -H 'Content-Type: application/json' -d '{"width":1280,"height":720,"fps":30,"quality":88,"awb_mode":"daylight"}'
```

Supported profiles: `performance`, `balanced`, `fullhd`, `quality`.

Other endpoints:

- `GET /api/status` — camera, stream, recording and system status.
- `GET /stream?fps=20` — MJPEG stream; `fps=0` means no server-side frame-rate cap.
- `GET /snapshot.jpg` — newest frame.
- `POST /api/record/start` and `POST /api/record/stop` — segmented MKV recording (`CAM_SEGMENT_SECONDS`, `CAM_MIN_FREE_MB`).
- `GET /api/files` — archive listing; `GET /files/<name>` — download; `DELETE /api/files/<name>` — delete.
- `POST /api/vision` — JSON booleans `motion`, `qr`, `aruco`, `yolo`.
- `GET /api/vision` — current CV results and recent events.
- `POST /api/timelapse` — JSON `{"interval":10,"count":100}`; `DELETE /api/timelapse` stops it; `GET /api/timelapse` shows progress.

Camera controls are applied by the capture process. Some controls are not supported by every sensor/driver and may be ignored or rejected. Changing resolution/FPS reconfigures the sensor and briefly interrupts the stream.

## Computer vision notes

- Motion and QR decoding use the installed OpenCV package.
- ArUco requires OpenCV with the `aruco` module. Check with `python3 -c 'import cv2; print(hasattr(cv2, "aruco"))'`.
- YOLO is optional and intentionally not installed automatically on Pi 4B. Install a compatible `ultralytics`/PyTorch stack separately, put a model file on the Pi, then set `CAM_YOLO_MODEL=/absolute/path/to/model.pt` in `/etc/camera-station.env`. The model runs on CPU unless you have configured an accelerator; expect low inference FPS on Pi 4B.
- Marker pose (metric X/Y/Z) is not computed yet: that requires calibrated camera intrinsics and the physical marker side length. Current ArUco output gives marker ID and image-space corners only.
- Object detection/tracking via YOLO requires the optional model; it is not active by default.

## Optional RTSP and WebRTC through MediaMTX

The core server is MJPEG. RTSP/WebRTC are provided as an optional gateway, not as native Flask endpoints. Install MediaMTX for your Pi architecture, configure it with `config/mediamtx.yml`, and run it as a `mediamtx.service`. Then install FFmpeg and enable `camera-relay.service`:

```bash
sudo cp systemd/camera-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now camera-relay
```

The relay reads the local MJPEG endpoint and encodes H.264 with software `libx264`; this adds significant CPU load. Test at 640x480 or 1280x720 first. MediaMTX exposes RTSP at `rtsp://PI-IP:8554/cam`; WebRTC playback is available through MediaMTX's WebRTC page/API on port 8889 (exact browser URL depends on the MediaMTX version/configuration). Secure MediaMTX separately before exposing it outside a trusted LAN.

## Performance guidance for Pi 4B

- Start with 1280x720 at 30 FPS and JPEG quality 80–85.
- 2592x1944 at 30 FPS is a sensor mode, but JPEG encoding, Wi-Fi and browser delivery can become bottlenecks. Use it for snapshots/low-rate viewing rather than assuming 30 FPS end-to-end.
- 640x480 at 60 FPS is the performance profile; the actual achieved rate depends on encoding and network throughput.
- Avoid simultaneous 5MP streaming, YOLO inference, and software H.264 relay on Pi 4B.
- Prefer wired Ethernet for high-bitrate streams.

## Important limitations / validation

This is a deployable first implementation, but it must be validated on the actual Pi, camera, kernel and package versions. The capture service is intentionally the only process that opens the CSI camera. Camera reconfiguration, recording codecs and optional CV modules vary by package/driver version. Test camera controls and all selected sensor modes before unattended operation.

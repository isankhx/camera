#!/usr/bin/env python3
"""Raspberry Pi Camera Station: веб-сервер."""
import glob
import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import struct
import threading
import time
from collections import deque
from functools import wraps
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, request, send_from_directory
from waitress import serve
from werkzeug.security import check_password_hash, generate_password_hash

from monitoring.system import system_stats
from recording.recorder import Recorder
from vision.processor import VisionProcessor

ROOT = os.path.dirname(os.path.abspath(__file__))
RECORD_DIR = os.environ.get('CAM_RECORD_DIR', os.path.join(ROOT, 'recordings'))
FRAME_ADDR = ('127.0.0.1', 5555)
CONTROL_ADDR = ('127.0.0.1', 5556)
MAX_FRAME = 12 * 1024 * 1024
VISION_MIN_INTERVAL = float(os.environ.get('CAM_VISION_INTERVAL', '0.15'))   # пауза между анализами, с
MIN_FREE_MB = int(os.environ.get('CAM_MIN_FREE_MB', '300'))
CAMERA_KEYS = ('width', 'height', 'fps', 'quality', 'exposure_us', 'analogue_gain',
               'brightness', 'contrast', 'saturation', 'awb_mode', 'rotate180')
PROFILE_NAMES = ['performance', 'balanced', 'fullhd', 'quality']

app = Flask(__name__)
recorder = Recorder(RECORD_DIR)
vision = VisionProcessor()


# --------------------------------------------------------------------------- #
# Авторизация: без входа можно только смотреть видео, администратор управляет
# --------------------------------------------------------------------------- #
# Учётные записи CAM_ADMINS: {логин: {password_hash}}. Старое поле ip игнорируется.
# Для совместимости поддерживается CAM_USER/CAM_PASS_HASH; CAM_ALLOWED_IP больше не используется.
ADMINS_RAW = os.getenv('CAM_ADMINS', '').strip()
try:
    ADMINS = json.loads(ADMINS_RAW) if ADMINS_RAW else {}
    if not isinstance(ADMINS, dict):
        raise ValueError('CAM_ADMINS must be a JSON object')
except (json.JSONDecodeError, ValueError) as exc:
    raise SystemExit(f'CAM_ADMINS is invalid: {exc}')
if not ADMINS and os.getenv('CAM_USER'):
    legacy_hash = os.getenv('CAM_PASS_HASH', '').strip()
    legacy_pass = os.getenv('CAM_PASS', '')
    if legacy_hash or legacy_pass:
        ADMINS[os.getenv('CAM_USER')] = {'password_hash': legacy_hash, 'password': legacy_pass}
for admin_name, account in ADMINS.items():
    if (not isinstance(admin_name, str) or not admin_name or not isinstance(account, dict)
            or not (account.get('password_hash') or account.get('password'))):
        raise SystemExit(f'Invalid admin account {admin_name!r}: each account needs password_hash/password')
    if account.get('password_hash'):
        try:
            check_password_hash(account['password_hash'], '')
        except (ValueError, TypeError) as exc:
            raise SystemExit(f'Invalid password hash for {admin_name}: {exc}')
AUTH_ENABLED = bool(ADMINS)
PUBLIC_VIEW = os.getenv('CAM_PUBLIC_VIEW', '1').strip().lower() not in ('0', 'false', 'no', 'off')
SESSION_SECONDS = max(1, int(float(os.getenv('CAM_SESSION_HOURS', '12')) * 3600))
COOKIE_SECURE = os.getenv('CAM_COOKIE_SECURE', '0').strip().lower() in ('1', 'true', 'yes', 'on')
COOKIE_NAME = 'cam_session'
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW = 300
LOGIN_BLOCK = 300
MAX_SESSIONS = 50

_fails = {}
_fails_lock = threading.Lock()
_sessions = {}
_sessions_lock = threading.Lock()

# Активные браузерные видеоподключения. Heartbeat здесь не нужен: живой MJPEG-поток
# обновляет last_seen на каждом кадре; зависшие записи очищаются по TTL.
_viewers = {}
_viewers_lock = threading.Lock()
VIEWER_TTL = 30


def describe_client(user_agent):
    ua = (user_agent or '').lower()
    if 'ipad' in ua:
        device = 'iPad'
    elif 'iphone' in ua:
        device = 'iPhone'
    elif 'android' in ua:
        device = 'Android'
    elif 'windows' in ua:
        device = 'Windows PC'
    elif 'macintosh' in ua or 'mac os' in ua:
        device = 'Mac'
    elif 'linux' in ua:
        device = 'Linux'
    else:
        device = 'Неизвестное устройство'
    if 'edg/' in ua:
        browser = 'Edge'
    elif 'opr/' in ua or 'opera' in ua:
        browser = 'Opera'
    elif 'firefox/' in ua:
        browser = 'Firefox'
    elif 'chrome/' in ua and 'chromium' not in ua:
        browser = 'Chrome'
    elif 'safari/' in ua:
        browser = 'Safari'
    else:
        browser = 'Неизвестный браузер'
    return device, browser


def register_viewer(ip, user_agent, role='viewer'):
    now = time.time()
    device, browser = describe_client(user_agent)
    viewer_id = secrets.token_urlsafe(18)
    with _viewers_lock:
        for key in [key for key, value in _viewers.items()
                    if now - value['last_seen'] > VIEWER_TTL or value.get('disconnected')]:
            _viewers.pop(key, None)
        _viewers[viewer_id] = {
            'id': viewer_id, 'ip': ip, 'device': device, 'browser': browser,
            'user_agent': (user_agent or '')[:300], 'connected_at': now,
            'last_seen': now, 'role': role, 'disconnected': False
        }
    return viewer_id


def viewer_is_active(viewer_id):
    with _viewers_lock:
        item = _viewers.get(viewer_id)
        if not item or item.get('disconnected'):
            return False
        item['last_seen'] = time.time()
        return True


def remove_viewer(viewer_id):
    with _viewers_lock:
        _viewers.pop(viewer_id, None)


def active_viewers():
    now = time.time()
    with _viewers_lock:
        for key in [key for key, value in _viewers.items()
                    if now - value['last_seen'] > VIEWER_TTL or value.get('disconnected')]:
            _viewers.pop(key, None)
        return [
            {key: value[key] for key in ('id', 'ip', 'device', 'browser', 'connected_at', 'last_seen')}
            for value in _viewers.values() if value.get('role') == 'viewer'
        ]


def _b(text):
    return text.encode('utf-8', 'surrogatepass')


def check_credentials(username, password):
    """Проверяет пароль и возвращает запись учётной записи либо None."""
    account = ADMINS.get(username) if isinstance(username, str) else None
    if not account:
        # Сравнение фиктивного значения сглаживает разницу времени для неизвестного логина.
        hmac.compare_digest(_b(password), _b('invalid-user-password'))
        return None
    if account.get('password_hash'):
        pass_ok = check_password_hash(account['password_hash'], password)
    else:
        pass_ok = hmac.compare_digest(_b(password), _b(account.get('password', '')))
    return account if pass_ok else None


def client_ip():
    return request.remote_addr or 'unknown'


def login_wait(ip):
    """Сколько секунд адрес ещё заблокирован (0, если не заблокирован)."""
    with _fails_lock:
        rec = _fails.get(ip)
        now = time.time()
        return int(rec['until'] - now) + 1 if rec and rec['until'] > now else 0


def register_fail(ip):
    now = time.time()
    with _fails_lock:
        rec = _fails.get(ip)
        if not rec or now - rec['first'] > LOGIN_WINDOW:
            rec = {'count': 0, 'first': now, 'until': 0}
        rec['count'] += 1
        if rec['count'] >= LOGIN_MAX_FAILS:
            rec.update(count=0, first=now, until=now + LOGIN_BLOCK)
        _fails[ip] = rec
        if len(_fails) > 1000:
            for key in [k for k, v in _fails.items() if v['until'] < now and now - v['first'] > LOGIN_WINDOW]:
                del _fails[key]


def clear_fails(ip):
    with _fails_lock:
        _fails.pop(ip, None)


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(username):
    token, csrf, now = secrets.token_urlsafe(32), secrets.token_urlsafe(24), time.time()
    with _sessions_lock:
        for key in [k for k, v in _sessions.items() if v['expires'] <= now]:
            del _sessions[key]
        while len(_sessions) >= MAX_SESSIONS:
            del _sessions[min(_sessions, key=lambda k: _sessions[k]['created'])]
        _sessions[_digest(token)] = {'csrf': csrf, 'created': now, 'expires': now + SESSION_SECONDS, 'user': username}
    return token, csrf


def current_session():
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    with _sessions_lock:
        sess = _sessions.get(_digest(token))
        if sess and sess['expires'] > time.time():
            return sess
        if sess:
            del _sessions[_digest(token)]
    return None


def destroy_session():
    token = request.cookies.get(COOKIE_NAME)
    if token:
        with _sessions_lock:
            _sessions.pop(_digest(token), None)


def basic_ok():
    """HTTP Basic для скриптов и curl: браузеру подсказку входа мы не отправляем."""
    a = request.authorization
    if a is None or getattr(a, 'type', 'basic') != 'basic':
        return False
    ip = client_ip()
    if login_wait(ip):
        return False
    account = check_credentials(a.username or '', a.password or '')
    if not account:
        register_fail(ip)
    else:
        clear_fails(ip)
    return bool(account)


def is_admin():
    return (not AUTH_ENABLED) or current_session() is not None or basic_ok()


def can_view():
    return PUBLIC_VIEW or is_admin()


def viewer_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not can_view():
            return jsonify({'error': 'authentication required'}), 401
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if AUTH_ENABLED:
            sess = current_session()
            if sess is not None:
                if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                    sent = request.headers.get('X-CSRF-Token', '')
                    if not hmac.compare_digest(_b(sent), _b(sess['csrf'])):
                        return jsonify({'error': 'invalid CSRF token'}), 403
            elif not basic_ok():
                return jsonify({'error': 'authentication required'}), 401
        return fn(*args, **kwargs)
    return wrapper


@app.before_request
def reject_cross_origin():
    """Запросы, меняющие состояние, принимаются только со страниц этого же сервера."""
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        origin = request.headers.get('Origin')
        if origin and urlsplit(origin).netloc != request.host:
            return jsonify({'error': 'cross-origin request rejected'}), 403
    return None


@app.after_request
def security_headers(resp):
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    return resp


@app.get('/api/me')
def api_me():
    sess = current_session() if AUTH_ENABLED else None
    resp = jsonify({'auth_enabled': AUTH_ENABLED, 'authenticated': (not AUTH_ENABLED) or sess is not None,
                    'user': sess.get('user') if sess else None, 'csrf': sess['csrf'] if sess else '',
                    'public_view': PUBLIC_VIEW or not AUTH_ENABLED})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.post('/api/login')
def api_login():
    if not AUTH_ENABLED:
        return jsonify({'ok': True, 'open_mode': True})
    ip = client_ip()
    wait = login_wait(ip)
    if wait:
        resp = jsonify({'ok': False, 'error': f'Слишком много попыток. Повторите через {wait} с'})
        resp.status_code = 429
        resp.headers['Retry-After'] = str(wait)
        return resp
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    username, password = data.get('username'), data.get('password')
    account = (check_credentials(username, password) if isinstance(username, str)
               and isinstance(password, str) and len(username) <= 128 and len(password) <= 256 else None)
    if not account:
        register_fail(ip)
        time.sleep(0.4)
        return jsonify({'ok': False, 'error': 'Неверный логин или пароль'}), 401
    clear_fails(ip)
    destroy_session()
    token, csrf = create_session(username)
    resp = jsonify({'ok': True, 'user': username, 'csrf': csrf})
    resp.set_cookie(COOKIE_NAME, token, max_age=SESSION_SECONDS, httponly=True,
                    samesite='Lax', secure=COOKIE_SECURE, path='/')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.post('/api/logout')
@admin_required
def api_logout():
    destroy_session()
    resp = jsonify({'ok': True})
    resp.delete_cookie(COOKIE_NAME, path='/')
    return resp


@app.get('/api/admins')
@admin_required
def api_admins():
    # Пароли и хэши никогда не передаются в браузер.
    return jsonify({'count': len(ADMINS), 'admins': [
        {'login': name} for name in sorted(ADMINS)
    ]})

@app.get('/api/viewers')
@admin_required
def api_viewers():
    viewers = active_viewers()
    return jsonify({'count': len(viewers), 'viewers': sorted(viewers, key=lambda item: item['connected_at'])})


@app.post('/api/viewers/<viewer_id>/disconnect')
@admin_required
def api_viewer_disconnect(viewer_id):
    with _viewers_lock:
        viewer = _viewers.get(viewer_id)
        if not viewer or viewer.get('role') != 'viewer':
            return jsonify({'ok': False, 'error': 'Зритель не найден или уже отключён'}), 404
        viewer['disconnected'] = True
    with hub.cv:
        hub.cv.notify_all()
    return jsonify({'ok': True})



# --------------------------------------------------------------------------- #
# Хранилище кадров
# --------------------------------------------------------------------------- #
class Hub:
    def __init__(self):
        self.cv = threading.Condition()
        self.frame = None
        self.seq = 0
        self.viewers = 0
        self.connections = 0
        self.last = None
        self.history = deque(maxlen=120)

    def publish(self, data):
        with self.cv:
            self.frame = data
            self.seq += 1
            self.last = time.monotonic()
            self.history.append((self.last, len(data)))
            self.cv.notify_all()

    def current_seq(self):
        with self.cv:
            return self.seq

    def wait(self, seq, timeout=5):
        with self.cv:
            self.cv.wait_for(lambda: self.seq != seq, timeout)
            return self.seq, self.frame

    def add_viewer(self, delta, count_as_viewer=True):
        with self.cv:
            self.connections = max(0, self.connections + delta)
            if count_as_viewer:
                self.viewers = max(0, self.viewers + delta)

    def has_viewers(self):
        with self.cv:
            return self.connections > 0

    def stats(self):
        with self.cv:
            now = time.monotonic()
            pts = [p for p in self.history if now - p[0] < 3]
            age = None if self.last is None else now - self.last
            span = pts[-1][0] - pts[0][0] if len(pts) > 1 else 0
            fps = (len(pts) - 1) / span if span > 0 else 0
            mbps = sum(x[1] for x in pts[1:]) * 8 / span / 1e6 if span > 0 else 0
            return {'online': age is not None and age < 3, 'age': age, 'fps': fps, 'mbps': mbps,
                    'viewers': self.viewers, 'frame': self.frame}


hub = Hub()


class VisionWorker(threading.Thread):
    """Анализ только последнего кадра в отдельном потоке: приём видео не тормозит."""

    def __init__(self):
        super().__init__(daemon=True)
        self.cv = threading.Condition()
        self.frame = None
        self.seq = 0

    def submit(self, frame):
        with self.cv:
            self.frame = frame
            self.seq += 1
            self.cv.notify()

    def run(self):
        done = 0
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.seq != done)
                frame, done = self.frame, self.seq
            if any(vision.enabled.values()):
                try:
                    vision.process(frame)
                except Exception as exc:
                    app.logger.warning('Vision error: %s', exc)
            time.sleep(VISION_MIN_INTERVAL)


vision_worker = VisionWorker()


def recv_exact(sock, n):
    data = bytearray()
    while len(data) < n:
        part = sock.recv(n - len(data))
        if not part:
            raise ConnectionError('capture disconnected')
        data.extend(part)
    return bytes(data)


def needs_frames():
    return hub.has_viewers() or recorder.active or any(vision.enabled.values())


def receiver():
    while True:
        if not needs_frames():
            time.sleep(.2)
            continue
        try:
            with socket.create_connection(FRAME_ADDR, timeout=2) as s:
                s.settimeout(5)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                while needs_frames():
                    (n,) = struct.unpack('>I', recv_exact(s, 4))
                    if n < 4 or n > MAX_FRAME:
                        raise ValueError('invalid frame size')
                    frame = recv_exact(s, n)
                    hub.publish(frame)
                    if recorder.active:
                        recorder.push(frame)          # не блокируется: очередь с отбрасыванием
                    if any(vision.enabled.values()):
                        vision_worker.submit(frame)
        except (OSError, ValueError):
            time.sleep(1)


vision_worker.start()
threading.Thread(target=receiver, daemon=True).start()


def command(payload):
    """Отправляет команду capture.py; всегда возвращает словарь с ключом ok."""
    try:
        with socket.create_connection(CONTROL_ADDR, timeout=2) as s:
            s.sendall(json.dumps(payload).encode() + b'\n')
            s.settimeout(3)
            data = b''
            while b'\n' not in data:
                part = s.recv(4096)
                if not part:
                    break
                data += part
        return json.loads(data.split(b'\n')[0])
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': str(exc) or 'capture is not responding'}


# --------------------------------------------------------------------------- #
# Страницы и поток
# --------------------------------------------------------------------------- #
@app.get('/')
def index():
    return send_from_directory(os.path.join(ROOT, 'templates'), 'index.html')


@app.get('/static/<path:name>')
def static_file(name):
    return send_from_directory(os.path.join(ROOT, 'static'), name)


def mjpeg(limit, viewer_id, count_as_viewer=True):
    hub.add_viewer(+1, count_as_viewer)
    try:
        seq = hub.current_seq()
        last = 0
        while True:
            new, frame = hub.wait(seq, 1)
            if not viewer_is_active(viewer_id):
                break
            if new == seq or frame is None:
                continue
            seq = new
            now = time.monotonic()
            if limit and now - last < 0.9 / limit:
                continue
            last = now
            yield (b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '
                   + str(len(frame)).encode() + b'\r\n\r\n' + frame + b'\r\n')
    finally:
        hub.add_viewer(-1, count_as_viewer)
        remove_viewer(viewer_id)


@app.get('/stream')
@viewer_required
def stream():
    fps = max(0, min(60, request.args.get('fps', 0, type=float)))
    role = 'admin' if (not AUTH_ENABLED or current_session() is not None) else 'viewer'
    viewer_id = register_viewer(client_ip(), request.headers.get('User-Agent', ''), role)
    return Response(mjpeg(fps, viewer_id, role == 'viewer'), mimetype='multipart/x-mixed-replace; boundary=frame',
                    headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@app.get('/snapshot.jpg')
@viewer_required
def snapshot():
    hub.add_viewer(+1)
    try:
        seq = hub.current_seq()
        new, frame = hub.wait(seq, 5)
        if new == seq or frame is None:
            abort(503)
        return Response(frame, mimetype='image/jpeg', headers={'Cache-Control': 'no-store'})
    finally:
        hub.add_viewer(-1)


def jpeg_dimensions(data):
    if not data or data[:2] != b'\xff\xd8':
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xff:
            return None
        marker = data[i + 1]
        if marker == 0xff:
            i += 1
            continue
        if marker in (0xd8, 0xd9, 0x01) or 0xd0 <= marker <= 0xd7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], 'big')
        if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
            return {'height': int.from_bytes(data[i + 5:i + 7], 'big'),
                    'width': int.from_bytes(data[i + 7:i + 9], 'big')}
        if length < 2:
            return None
        i += 2 + length
    return None


# --------------------------------------------------------------------------- #
# Состояние и камера
# --------------------------------------------------------------------------- #
@app.get('/api/status')
@viewer_required
def status():
    st = hub.stats()
    frame = st.pop('frame')
    data = {'camera_online': st['online'], 'frame_age': st['age'], 'fps': round(st['fps'], 1),
            'mbps': round(st['mbps'], 2), 'viewers': st['viewers'], 'image': jpeg_dimensions(frame)}
    if is_admin():                      # служебные данные только администратору
        data.update({'recording': recorder.status(), 'timelapse': dict(timelapse_state),
                     'vision': vision.last, 'system': system_stats()})
    return jsonify(data)


@app.get('/api/camera')
@admin_required
def camera_get():
    reply = command({'action': 'get'})
    config = reply.get('config') if reply.get('ok') else None
    return jsonify({'source': (config or {}).get('source', os.getenv('CAM_SOURCE', 'csi')),
                    'profiles': PROFILE_NAMES, 'config': config,
                    'error': None if config else reply.get('error')})


@app.post('/api/camera')
@admin_required
def camera_set():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'ok': False, 'error': 'JSON object expected'}), 400
    if 'profile' in data:
        reply = command({'action': 'profile', 'name': data['profile']})
    else:
        values = {k: data[k] for k in CAMERA_KEYS if k in data}
        if not values:
            return jsonify({'ok': False, 'error': 'No supported settings supplied'}), 400
        reply = command({'action': 'set_camera', **values})
    return jsonify(reply), (200 if reply.get('ok') else 400)


# --------------------------------------------------------------------------- #
# Запись и архив
# --------------------------------------------------------------------------- #
@app.post('/api/record/start')
@admin_required
def record_start():
    result = recorder.start()
    return jsonify(result), (200 if result.get('ok') else 409)


@app.post('/api/record/stop')
@admin_required
def record_stop():
    return jsonify(recorder.stop())


@app.get('/api/files')
@admin_required
def files():
    os.makedirs(RECORD_DIR, exist_ok=True)
    result = []
    for path in sorted(glob.glob(os.path.join(RECORD_DIR, '*')), key=os.path.getmtime, reverse=True):
        if os.path.isfile(path):
            result.append({'name': os.path.basename(path), 'size': os.path.getsize(path),
                           'modified': os.path.getmtime(path)})
    return jsonify(result)


@app.get('/files/<path:name>')
@admin_required
def download(name):
    return send_from_directory(RECORD_DIR, name, as_attachment=True)


@app.delete('/api/files/<path:name>')
@admin_required
def delete_file(name):
    path = os.path.abspath(os.path.join(RECORD_DIR, name))
    if os.path.dirname(path) != os.path.abspath(RECORD_DIR):
        abort(400)
    if not os.path.isfile(path):
        abort(404)
    if recorder.active and name == recorder.status()['file']:
        return jsonify({'error': 'file is being recorded'}), 409
    os.remove(path)
    return jsonify({'deleted': name})


# --------------------------------------------------------------------------- #
# Computer vision
# --------------------------------------------------------------------------- #
@app.post('/api/vision')
@admin_required
def vision_set():
    vision.configure(request.get_json(silent=True) or {})
    return jsonify({'enabled': vision.enabled})


@app.get('/api/vision')
@admin_required
def vision_get():
    return jsonify({'enabled': vision.enabled, 'result': vision.last, 'events': vision.events[-20:]})


# --------------------------------------------------------------------------- #
# Таймлапс (один за раз, с остановкой и защитой от переполнения диска)
# --------------------------------------------------------------------------- #
timelapse_state = {'running': False, 'saved': 0, 'count': 0, 'interval': 0, 'error': None}
timelapse_stop = threading.Event()
timelapse_lock = threading.Lock()


def timelapse_worker(interval, count):
    hub.add_viewer(+1)
    try:
        os.makedirs(RECORD_DIR, exist_ok=True)
        stamp = int(time.time())
        for i in range(count):
            if shutil.disk_usage(RECORD_DIR).free / 1048576 < MIN_FREE_MB:
                timelapse_state['error'] = f'stopped: free space below {MIN_FREE_MB} MB'
                break
            seq = hub.current_seq()
            new, frame = hub.wait(seq, 5)          # только свежий кадр, не устаревший
            if new != seq and frame:
                with open(os.path.join(RECORD_DIR, f'timelapse-{stamp}-{i:05d}.jpg'), 'wb') as f:
                    f.write(frame)
                timelapse_state['saved'] += 1
            if timelapse_stop.wait(interval):
                break
    finally:
        hub.add_viewer(-1)
        timelapse_state['running'] = False


@app.post('/api/timelapse')
@admin_required
def timelapse_start():
    data = request.get_json(silent=True) or {}
    try:
        interval = max(1, min(3600, int(data.get('interval', 10))))
        count = max(1, min(10000, int(data.get('count', 100))))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'interval and count must be integers'}), 400
    with timelapse_lock:
        if timelapse_state['running']:
            return jsonify({'ok': False, 'error': 'timelapse already running'}), 409
        timelapse_stop.clear()
        timelapse_state.update(running=True, saved=0, count=count, interval=interval, error=None)
        threading.Thread(target=timelapse_worker, args=(interval, count), daemon=True).start()
    return jsonify({'ok': True, 'started': True, 'interval': interval, 'count': count})


@app.delete('/api/timelapse')
@admin_required
def timelapse_cancel():
    timelapse_stop.set()
    return jsonify({'ok': True, 'state': dict(timelapse_state)})


@app.get('/api/timelapse')
@admin_required
def timelapse_get():
    return jsonify(timelapse_state)


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument('--host', default='0.0.0.0')
    p.add_argument('--port', type=int, default=8000)
    p.add_argument('--hash-password', action='store_true',
                   help='запросить пароль и вывести хэш для CAM_PASS_HASH')
    args = p.parse_args()
    if args.hash_password:
        import getpass
        first = getpass.getpass('Новый пароль: ')
        if not first or first != getpass.getpass('Повторите пароль: '):
            raise SystemExit('Пароли пусты или не совпадают')
        print(generate_password_hash(first))
        raise SystemExit(0)
    if AUTH_ENABLED:
        print(f"Auth: {len(ADMINS)} administrator account(s), password-only; view without login: {'yes' if PUBLIC_VIEW else 'no'}", flush=True)
    else:
        print('WARNING: CAM_USER and CAM_PASS/CAM_PASS_HASH are not set; everyone on the network is an administrator.', flush=True)
    print(f'Camera Station listening on http://{args.host}:{args.port}', flush=True)
    serve(app, host=args.host, port=args.port, threads=12)

#!/usr/bin/env python3
"""Демон захвата камеры. Кадры: 4 байта (big-endian) длины JPEG + сам JPEG.

Порты (только 127.0.0.1): --port кадры, --control-port команды (по одной JSON-строке).
Команды: {"action":"profile","name":...}, {"action":"set_camera",...}, {"action":"get"}.
Входные данные команд проверяются ДО постановки в очередь, ошибка возвращается
отправителю, а сам демон из-за некорректной команды не падает.
"""
import argparse
import json
import math
import os
import queue
import signal
import socket
import struct
import sys
import threading
import time

os.environ.setdefault('LIBCAMERA_LOG_LEVELS', '*:WARN')
import cv2

EXIT_NO_PICAMERA = 3   # systemd: RestartPreventExitStatus=3, чтобы не перезапускаться впустую

RUNNING = True
COMMAND_QUEUE = queue.Queue()

PROFILES = {
    'performance': {'width': 640, 'height': 480, 'fps': 60, 'quality': 75},
    'balanced': {'width': 1280, 'height': 720, 'fps': 30, 'quality': 85},
    'quality': {'width': 2592, 'height': 1944, 'fps': 15, 'quality': 92},
    'fullhd': {'width': 1920, 'height': 1080, 'fps': 30, 'quality': 90},
}
INT_RANGES = {'width': (160, 2592), 'height': (120, 1944), 'fps': (1, 60), 'quality': (20, 100)}
FLOAT_RANGES = {'brightness': (-1.0, 1.0), 'contrast': (0.0, 32.0), 'saturation': (0.0, 32.0)}
MANUAL_KEYS = ('exposure_us', 'analogue_gain')   # пусто, 0 или null: автоматический режим
AWB_MODES = ('auto', 'tungsten', 'fluorescent', 'daylight', 'cloudy')


def log(message):
    print(f"[capture] {message}", flush=True)


def stop(*_):
    global RUNNING
    RUNNING = False


def device_arg(value):
    return int(value) if value.isdigit() else value


def number(value, name):
    """Строгое преобразование в конечное число; bool и мусор отвергаются."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f'{name}: expected a number')
    try:
        result = float(value)
    except ValueError:
        raise ValueError(f'{name}: expected a number, got {value!r}') from None
    if not math.isfinite(result):
        raise ValueError(f'{name}: value is not finite')
    return result


def normalize_command(cmd):
    """Проверяет команду и возвращает {'values': {...}} с безопасными значениями."""
    if not isinstance(cmd, dict):
        raise ValueError('command must be a JSON object')
    action = cmd.get('action')
    if action == 'profile':
        name = cmd.get('name')
        if name not in PROFILES:
            raise ValueError(f'unknown profile: {name!r}')
        return {'action': 'apply', 'values': dict(PROFILES[name])}
    if action != 'set_camera':
        raise ValueError(f'unknown action: {action!r}')
    values = {}
    for key, (lo, hi) in INT_RANGES.items():
        if key in cmd:
            n = int(max(lo, min(hi, number(cmd[key], key))))
            values[key] = n - n % 2 if key in ('width', 'height') else n   # чётные размеры для ISP
    for key, (lo, hi) in FLOAT_RANGES.items():
        if key in cmd:
            values[key] = max(lo, min(hi, number(cmd[key], key)))
    for key in MANUAL_KEYS:
        if key in cmd:
            raw = cmd[key]
            values[key] = None if raw in (None, '', 0, '0') else max(0.0, number(raw, key)) or None
    if 'awb_mode' in cmd:
        if cmd['awb_mode'] not in AWB_MODES:
            raise ValueError(f"awb_mode must be one of {AWB_MODES}")
        values['awb_mode'] = cmd['awb_mode']
    if 'rotate180' in cmd:
        values['rotate180'] = bool(cmd['rotate180'])
    if not values:
        raise ValueError('no supported settings supplied')
    return {'action': 'apply', 'values': values}


class Publisher:
    def __init__(self, port):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(('127.0.0.1', port))
        self.server.listen(1)
        self.conn = None
        self.lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while RUNNING:
            try:
                conn, _ = self.server.accept()
            except OSError:
                break
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(2)
            with self.lock:
                old, self.conn = self.conn, conn
            if old:
                try:
                    old.close()
                except OSError:
                    pass

    @property
    def has_client(self):
        with self.lock:
            return self.conn is not None

    def send(self, payload):
        with self.lock:
            if self.conn is None:
                return
            try:
                self.conn.sendall(struct.pack('>I', len(payload)) + payload)
            except OSError:
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None

    def close(self):
        try:
            self.server.close()
        except OSError:
            pass
        with self.lock:
            if self.conn:
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None


class CommandServer:
    """Локальный управляющий канал: одна JSON-строка на соединение."""

    def __init__(self, port, cfg):
        self.cfg = cfg
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', port))
        self.sock.listen(4)
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while RUNNING:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        with conn:
            conn.settimeout(3)
            buf = b''
            try:
                while b'\n' not in buf and len(buf) < 65536:
                    part = conn.recv(4096)
                    if not part:
                        return
                    buf += part
                cmd = json.loads(buf.split(b'\n', 1)[0].decode())
                if isinstance(cmd, dict) and cmd.get('action') == 'get':
                    reply = {'ok': True, 'config': dict(self.cfg)}
                else:
                    COMMAND_QUEUE.put(normalize_command(cmd))
                    reply = {'ok': True, 'queued': True}
            except (ValueError, UnicodeDecodeError) as exc:      # включая JSONDecodeError
                reply = {'ok': False, 'error': str(exc)}
            except OSError:
                return
            try:
                conn.sendall(json.dumps(reply).encode() + b'\n')
            except OSError:
                pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class CsiCamera:
    def __init__(self, cfg):
        from picamera2 import Picamera2
        self.cfg = cfg
        self.cam = Picamera2(cfg.get('csi_index', 0))
        self.configure()

    def configure(self):
        from libcamera import Transform
        c = self.cam
        try:
            c.stop()
        except Exception:
            pass
        flip = 1 if self.cfg.get('rotate180') else 0       # поворот на 180° = hflip + vflip
        cfg = c.create_video_configuration(
            main={'size': (self.cfg['width'], self.cfg['height']), 'format': 'RGB888'},
            controls={'FrameRate': float(self.cfg['fps'])},
            transform=Transform(hflip=flip, vflip=flip), buffer_count=4)
        c.configure(cfg)
        c.start()
        self.apply_controls(self.cfg)
        log(f"CSI active {self.cfg['width']}x{self.cfg['height']} @ {self.cfg['fps']} fps"
            f"{', rotated 180' if flip else ''}")

    def apply_controls(self, values):
        from libcamera import controls
        mapping = {}
        manual = bool(values.get('exposure_us')) or bool(values.get('analogue_gain'))
        mapping['AeEnable'] = not manual                    # возврат в авто, когда ручные поля пусты
        if values.get('exposure_us'):
            mapping['ExposureTime'] = int(values['exposure_us'])
        if values.get('analogue_gain'):
            mapping['AnalogueGain'] = float(values['analogue_gain'])
        for key, name in (('brightness', 'Brightness'), ('contrast', 'Contrast'), ('saturation', 'Saturation')):
            if values.get(key) is not None:
                mapping[name] = float(values[key])
        awb_map = {'auto': controls.AwbModeEnum.Auto, 'tungsten': controls.AwbModeEnum.Tungsten,
                   'fluorescent': controls.AwbModeEnum.Fluorescent, 'daylight': controls.AwbModeEnum.Daylight,
                   'cloudy': controls.AwbModeEnum.Cloudy}
        awb = values.get('awb_mode', 'auto')
        if awb in awb_map:
            mapping['AwbMode'] = awb_map[awb]
        try:
            self.cam.set_controls(mapping)
        except Exception as exc:
            log(f"Some camera controls rejected: {exc}")

    def read(self):
        try:
            return True, self.cam.capture_array('main')
        except Exception as exc:
            log(f"capture_array failed: {exc}")
            return False, None

    def release(self):
        for method in ('stop', 'close'):
            try:
                getattr(self.cam, method)()
            except Exception:
                pass


class UsbCamera:
    def __init__(self, cfg):
        self.cap = cv2.VideoCapture(cfg['device'], cv2.CAP_V4L2)
        if not self.cap.isOpened():
            self.cap.release()
            raise RuntimeError(f"Cannot open {cfg['device']}")
        self.cfg = cfg
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, cfg['width'])
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cfg['height'])
        self.cap.set(cv2.CAP_PROP_FPS, cfg['fps'])
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        log(f"USB active {int(self.cap.get(3))}x{int(self.cap.get(4))}")

    def read(self):
        ok, frame = self.cap.read()
        if ok and self.cfg.get('rotate180'):
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        return ok, frame

    def release(self):
        self.cap.release()


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument('--source', choices=['csi', 'usb'], default='csi')
    p.add_argument('--csi-index', type=int, default=0)
    p.add_argument('--device', type=device_arg, default=0)
    p.add_argument('--width', type=int, default=1280)
    p.add_argument('--height', type=int, default=720)
    p.add_argument('--fps', type=int, default=30)
    p.add_argument('--quality', type=int, default=85)
    p.add_argument('--port', type=int, default=5555)
    p.add_argument('--control-port', type=int, default=5556)
    p.add_argument('--rotate180', action='store_true', help='камера установлена вверх ногами')
    return vars(p.parse_args())


def open_camera(cfg):
    return CsiCamera(cfg) if cfg['source'] == 'csi' else UsbCamera(cfg)


def apply_command(cmd, cfg, cam):
    """Применяет проверенную команду. При ошибке возвращает прежние настройки."""
    old = dict(cfg)
    cfg.update(cmd['values'])
    if cam is None:
        return None
    try:
        if cfg['source'] == 'csi':
            cam.configure()
            return cam
        cam.release()
        return UsbCamera(cfg)
    except Exception as exc:
        log(f"Reconfigure failed ({exc}); restoring previous settings")
        cfg.clear()
        cfg.update(old)
        try:
            cam.release()
        except Exception:
            pass
        return None     # основной цикл заново откроет камеру с прежними настройками


def main():
    cfg = parse_args()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    pub = Publisher(cfg['port'])
    ctl = CommandServer(cfg['control_port'], cfg)
    cam = None
    log(f"Frame socket 127.0.0.1:{cfg['port']}; control socket 127.0.0.1:{cfg['control_port']}")
    while RUNNING:
        try:
            while True:
                cam = apply_command(COMMAND_QUEUE.get_nowait(), cfg, cam)
        except queue.Empty:
            pass
        except Exception as exc:                       # команда не должна ронять демон
            log(f"Command failed: {exc}")
        if cam is None:
            try:
                cam = open_camera(cfg)
            except ImportError:
                log('Picamera2 missing: sudo apt install python3-picamera2')
                pub.close()
                ctl.close()
                sys.exit(EXIT_NO_PICAMERA)
            except Exception as exc:
                log(f'Camera open failed: {exc}')
                time.sleep(2)
                continue
        ok, frame = cam.read()
        if not ok or frame is None:
            log('Frame read failed; reopening camera')
            cam.release()
            cam = None
            time.sleep(1)
            continue
        if pub.has_client:
            quality = max(20, min(100, int(cfg['quality'])))
            ok, encoded = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if ok:
                pub.send(encoded.tobytes())
    if cam:
        cam.release()
    pub.close()
    ctl.close()
    log('Stopped')


if __name__ == '__main__':
    main()

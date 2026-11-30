"""Запись видео: JPEG-кадры копируются в MKV без перекодирования (ffmpeg -c copy).

Почему так:
  * Matroska читается даже после обрыва питания (в отличие от MP4, где индекс пишется
    в конце), а сегменты по CAM_SEGMENT_SECONDS секунд ограничивают потери одним файлом.
  * Нет декодирования и повторного кодирования кадров: почти не нагружает процессор Pi.
  * Метки времени берутся по часам (wallclock), поэтому длительность видео равна
    реальному времени, даже если частота кадров менялась.
Файлы: recording-<начало сессии ГГГГММДД-ЧЧММСС>-<номер сегмента>.mkv; реальное время сегмента
смотрите по дате изменения файла. MJPEG в MKV воспроизводят
VLC, mpv и ffmpeg; браузеры его не играют.
"""
import os
import queue
import shutil
import subprocess
import threading
import time

SEGMENT_SECONDS = max(5, int(os.environ.get('CAM_SEGMENT_SECONDS', '60')))
MIN_FREE_MB = max(50, int(os.environ.get('CAM_MIN_FREE_MB', '300')))
QUEUE_FRAMES = 90          # запас кадров, если ffmpeg или диск временно тормозят
_STOP = object()


class Recorder:
    def __init__(self, directory):
        self.directory = directory
        os.makedirs(directory, exist_ok=True)
        self.lock = threading.Lock()
        self.active = False
        self.frames = 0
        self.dropped = 0
        self.error = None
        self.started = None
        self._queue = None
        self._thread = None

    # ------------------------------------------------------------------ #
    def _free_mb(self):
        return shutil.disk_usage(self.directory).free / 1048576

    def _latest_file(self):
        try:
            files = [f for f in os.listdir(self.directory)
                     if f.startswith('recording-') and f.endswith('.mkv')]
            if not files:
                return None
            return max(files, key=lambda f: os.path.getmtime(os.path.join(self.directory, f)))
        except OSError:
            return None

    def start(self, *_args, **_kwargs):
        with self.lock:
            if self.active:
                return {'ok': False, 'error': 'already recording'}
            if shutil.which('ffmpeg') is None:
                return {'ok': False, 'error': 'ffmpeg is not installed (sudo apt install ffmpeg)'}
            free = self._free_mb()
            if free < MIN_FREE_MB * 2:
                return {'ok': False, 'error': f'not enough free space: {free:.0f} MB'}
            cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'warning', '-nostdin',
                   '-f', 'image2pipe', '-c:v', 'mjpeg', '-use_wallclock_as_timestamps', '1', '-i', 'pipe:0',
                   '-c:v', 'copy', '-f', 'segment', '-segment_time', str(SEGMENT_SECONDS),
                   '-segment_format', 'matroska', '-reset_timestamps', '1',
                   os.path.join(self.directory, f"recording-{time.strftime('%Y%m%d-%H%M%S')}-%04d.mkv")]
            try:
                log = open(os.path.join(self.directory, '.ffmpeg.log'), 'ab')
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
            except OSError as exc:
                return {'ok': False, 'error': str(exc)}
            self._queue = queue.Queue(maxsize=QUEUE_FRAMES)
            self.frames = self.dropped = 0
            self.error = None
            self.started = time.time()
            self.active = True
            self._thread = threading.Thread(target=self._run, args=(proc, self._queue, log), daemon=True)
            self._thread.start()
            return {'ok': True, 'message': f'Запись идёт сегментами по {SEGMENT_SECONDS} с',
                    'segment_seconds': SEGMENT_SECONDS}

    def push(self, jpeg):
        """Вызывается из потока приёма кадров; никогда не блокируется."""
        q = self._queue
        if not self.active or q is None:
            return
        try:
            q.put_nowait(jpeg)
            self.frames += 1
        except queue.Full:
            self.dropped += 1

    def _run(self, proc, q, log):
        last_check = time.monotonic()
        try:
            while True:
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    item = None
                if item is _STOP:
                    break
                if item is not None:
                    try:
                        proc.stdin.write(item)
                        proc.stdin.flush()
                    except (BrokenPipeError, OSError, ValueError):
                        self.error = 'ffmpeg stopped unexpectedly (see .ffmpeg.log)'
                        break
                if time.monotonic() - last_check > 5:
                    last_check = time.monotonic()
                    if self._free_mb() < MIN_FREE_MB:
                        self.error = f'recording stopped: free space below {MIN_FREE_MB} MB'
                        break
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
            self.active = False

    def stop(self):
        with self.lock:
            thread, q, was = self._thread, self._queue, self.active
        if was and q is not None:
            try:
                q.put(_STOP, timeout=3)
            except queue.Full:
                pass
        if thread is not None:
            thread.join(timeout=20)
        return {'ok': was or bool(self.error), 'file': self._latest_file(),
                'frames': self.frames, 'dropped': self.dropped, 'error': self.error}

    def status(self):
        return {'active': self.active, 'frames': self.frames, 'dropped': self.dropped,
                'file': self._latest_file() if self.active else None,
                'segment_seconds': SEGMENT_SECONDS, 'error': self.error}

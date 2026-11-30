#!/usr/bin/env bash
set -euo pipefail
if [[ $EUID -ne 0 ]]; then echo 'Run with: sudo bash install.sh'; exit 1; fi
TARGET=/opt/camera-station
SERVICE_USER=${SUDO_USER:-pi}
if ! id "$SERVICE_USER" >/dev/null 2>&1; then SERVICE_USER=pi; fi
apt update
apt install -y python3 python3-venv python3-pip python3-picamera2 python3-opencv python3-numpy ffmpeg
mkdir -p "$TARGET" /var/lib/camera-station/recordings
cp -a . "$TARGET/"
chown -R "$SERVICE_USER:$SERVICE_USER" "$TARGET" /var/lib/camera-station
sudo -u "$SERVICE_USER" python3 -m venv --system-site-packages "$TARGET/.venv"
sudo -u "$SERVICE_USER" "$TARGET/.venv/bin/pip" install --upgrade pip
sudo -u "$SERVICE_USER" "$TARGET/.venv/bin/pip" install Flask waitress
sed -i "s|User=pi|User=$SERVICE_USER|g" "$TARGET/systemd/camera-capture.service" "$TARGET/systemd/camera-server.service"
install -m 0644 "$TARGET/systemd/camera-capture.service" /etc/systemd/system/
install -m 0644 "$TARGET/systemd/camera-server.service" /etc/systemd/system/
if [[ ! -f /etc/camera-station.env ]]; then
  ADMIN_PASS=$("$TARGET/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(12))')
  ADMIN_HASH=$(ADMIN_PASS="$ADMIN_PASS" "$TARGET/.venv/bin/python" -c 'import os; from werkzeug.security import generate_password_hash as g; print(g(os.environ["ADMIN_PASS"]))')
  cat >/etc/camera-station.env <<ENV
# Администратор: настройки камеры, запись, архив, CV. Без входа доступен только просмотр видео.
CAM_USER=admin
CAM_PASS_HASH=${ADMIN_HASH}
# Укажите IP-адрес устройства, с которого разрешён вход (один IP на учётную запись).
CAM_ALLOWED_IP=
# Закрыть просмотр без входа: CAM_PUBLIC_VIEW=0
# Срок сессии в часах: CAM_SESSION_HOURS=12
# Если сайт открыт через HTTPS-прокси: CAM_COOKIE_SECURE=1
CAM_RECORD_DIR=/var/lib/camera-station/recordings
ENV
  chmod 600 /etc/camera-station.env
  echo "Пароль администратора (показан один раз, сохраните): admin / ${ADMIN_PASS}"
else
  echo '/etc/camera-station.env уже существует и не изменён.'
fi
systemctl daemon-reload
systemctl enable --now camera-capture.service camera-server.service
IP=$(hostname -I | awk '{print $1}')
echo "Installed. Open http://${IP}:8000"
echo 'IMPORTANT: set CAM_ALLOWED_IP in /etc/camera-station.env to the client device IP, then restart camera-server.'
echo 'Смена пароля: /opt/camera-station/.venv/bin/python /opt/camera-station/server.py --hash-password, затем CAM_PASS_HASH в /etc/camera-station.env и sudo systemctl restart camera-server'
echo 'Optional RTSP/WebRTC relay is described in README.md; it is not enabled automatically.'

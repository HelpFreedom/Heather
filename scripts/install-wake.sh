#!/bin/sh
# Системная часть будильника Хизер: она сможет будить компьютер ото сна своими таймерами.
# Запускать один раз от root:   sudo scripts/install-wake.sh
# Убрать:                       sudo scripts/install-wake.sh remove
#
# Что ставится (всё принадлежит root, Хизер этого менять не может):
#   /usr/local/sbin/heather-wake                 — взводит часы компьютера по её файлу
#   /usr/lib/systemd/system-sleep/heather-wake   — зовёт его перед каждым сном и после него
#   /etc/systemd/system/heather-wake.path        — зовёт его, как только файл изменился
#   /etc/systemd/system/heather-wake.service
# Прав root Хизер не получает: она пишет в свой файл только времена, а скрипт берёт из него
# только цифры и умеет одно — поставить будильник не дальше 62 дней.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
WAKE_FILE="$ROOT/heather/modules/heather-timers/state/wake_at"
BIN=/usr/local/sbin/heather-wake
HOOK=/usr/lib/systemd/system-sleep/heather-wake
UNITS=/etc/systemd/system

if [ "$(id -u)" -ne 0 ]; then
    echo "Нужен root: sudo $0 $*" >&2
    exit 1
fi

if [ "${1:-}" = "remove" ]; then
    systemctl disable --now heather-wake.path heather-wake.service 2>/dev/null || true
    rm -f "$BIN" "$HOOK" "$UNITS/heather-wake.path" "$UNITS/heather-wake.service"
    rm -rf /run/heather-wake
    systemctl daemon-reload
    echo "Будильник Хизер убран."
    exit 0
fi

case "$WAKE_FILE" in
    *[!A-Za-z0-9/._-]*) echo "В пути к проекту есть необычные символы: $WAKE_FILE" >&2; exit 1 ;;
esac
[ -e /sys/class/rtc/rtc0/wakealarm ] || { echo "У этого компьютера нет часов с будильником (rtc0)." >&2; exit 1; }

install -d -m 755 /usr/local/sbin
sed "s|@WAKE_FILE@|$WAKE_FILE|" "$HERE/heather-wake" > "$BIN.new"
chown root:root "$BIN.new"
chmod 755 "$BIN.new"
mv -f "$BIN.new" "$BIN"

install -d -m 755 "$(dirname "$HOOK")"
cat > "$HOOK" <<HOOK_EOF
#!/bin/sh
# Хизер: перед сном взвести будильник компьютера, после сна — следующий.
case "\$1" in
    pre|post) $BIN "\$1" ;;
esac
exit 0
HOOK_EOF
chown root:root "$HOOK"
chmod 755 "$HOOK"

cat > "$UNITS/heather-wake.service" <<UNIT_EOF
[Unit]
Description=Хизер: взвести будильник компьютера

[Service]
Type=oneshot
ExecStart=$BIN change

[Install]
WantedBy=multi-user.target
UNIT_EOF

cat > "$UNITS/heather-wake.path" <<UNIT_EOF
[Unit]
Description=Хизер: следить за файлом будильника

[Path]
PathChanged=$WAKE_FILE
Unit=heather-wake.service

[Install]
WantedBy=multi-user.target
UNIT_EOF

systemctl daemon-reload
systemctl enable --now heather-wake.path
systemctl enable heather-wake.service        # и при загрузке
systemctl start heather-wake.service
echo "Готово. Состояние: $(cat /run/heather-wake/status 2>/dev/null || echo 'нет')"

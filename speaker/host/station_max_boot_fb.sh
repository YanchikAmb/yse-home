#!/system/bin/sh
# Выдача fb4/fb5 приложению YSE после adb root (постоянный режим, без reader4).
set +e
LOG=/data/local/tmp/boot_fb.log
: > "$LOG"
log() { echo "$1" >> "$LOG"; }
log "start id=$(id)"
chmod 666 /dev/graphics/fb4 /dev/graphics/fb5 2>>"$LOG"
chmod 666 /sys/class/backlight/fb4/brightness /sys/class/backlight/fb5/brightness 2>>"$LOG"
echo 0 > /sys/fs/selinux/enforce 2>>"$LOG"
i=0
while [ "$i" -lt 40 ]; do
  pid=$(pidof com.yse.station 2>/dev/null)
  if [ -n "$pid" ]; then
    uid=$(awk '/^Uid:/{print $2; exit}' /proc/$pid/status 2>/dev/null)
    if [ -n "$uid" ]; then
      chown "$uid:$uid" /dev/graphics/fb4 /dev/graphics/fb5 2>>"$LOG"
      chmod 600 /dev/graphics/fb4 /dev/graphics/fb5 2>>"$LOG"
      log "fb own uid=$uid $(ls -l /dev/graphics/fb4 2>/dev/null)"
      iopid=$(pidof com.yandex.io.sdk 2>/dev/null)
      if [ -n "$iopid" ]; then
        kill "$iopid" 2>>"$LOG"
        log "io.sdk restart pid=$iopid"
      fi
      break
    fi
  fi
  i=$((i + 1))
  sleep 3
done
echo 200 > /sys/class/backlight/fb4/brightness 2>>"$LOG"
echo 255 > /sys/class/backlight/fb5/brightness 2>>"$LOG"
date > /dev/.yse_rooted
chmod 644 /dev/.yse_rooted
log "done enforce=$(getenforce 2>/dev/null)"
echo BOOT_FB_OK
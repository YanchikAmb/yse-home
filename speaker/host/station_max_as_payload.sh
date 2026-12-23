#!/system/bin/sh
set +e
LOG=/data/local/tmp/autoroot_payload.log
: > "$LOG"
log() { echo "$1" >> "$LOG"; }
log "start id=$(id)"
# Постоянный lite-root (один раз): adb root после reboot, без reader4 на каждой загрузке.
if ! grep -q 'yse_persistent_root_lite' /product/build.prop 2>/dev/null; then
  mkdir -p /data/yse
  cp /product/build.prop /data/yse/product_build.prop.bak 2>> "$LOG"
  mount -o remount,rw /product >> "$LOG" 2>&1
  if [ ! -w /product/build.prop ] 2>/dev/null; then
    log "persist mount rw failed $(mount | grep product)"
  fi
  cat >> /product/build.prop <<'PROP'
# yse_persistent_root_lite
ro.debuggable=1
service.adb.root=1
ro.adb.secure=0
ro.secure=0
persist.sys.usb.config=adb
service.adb.tcp.port=5555
PROP
  chcon u:object_r:system_file:s0 /product/build.prop 2>> "$LOG"
  sync
  mount -o remount,ro /product 2>> "$LOG" || true
  log "persist build.prop patched"
fi
if [ ! -x /data/yse/station_boot_fb.sh ]; then
  cat > /data/yse/station_boot_fb.sh <<'BOOT'
#!/system/bin/sh
set +e
LOG=/data/local/tmp/boot_fb.log
: > "$LOG"
log() { echo "$1" >> "$LOG"; }
chmod 666 /dev/graphics/fb4 /dev/graphics/fb5 2>>"$LOG"
echo 0 > /sys/fs/selinux/enforce 2>>"$LOG"
i=0
while [ "$i" -lt 40 ]; do
  pid=$(pidof com.yse.station 2>/dev/null)
  if [ -n "$pid" ]; then
    uid=$(awk '/^Uid:/{print $2; exit}' /proc/$pid/status 2>/dev/null)
    if [ -n "$uid" ]; then
      chown "$uid:$uid" /dev/graphics/fb4 /dev/graphics/fb5 2>>"$LOG"
      chmod 600 /dev/graphics/fb4 /dev/graphics/fb5 2>>"$LOG"
      iopid=$(pidof com.yandex.io.sdk 2>/dev/null)
      [ -n "$iopid" ] && kill "$iopid" 2>>"$LOG"
      break
    fi
  fi
  i=$((i + 1)); sleep 3
done
date > /dev/.yse_rooted
chmod 644 /dev/.yse_rooted
echo BOOT_FB_OK
BOOT
  chmod 755 /data/yse/station_boot_fb.sh
  log "station_boot_fb installed"
fi
pm disable-user --user 0 com.yandex.launcher.updaterapp 2>/dev/null || \
  pm disable com.yandex.launcher.updaterapp 2>/dev/null || true
mkdir -p /data/opt/bin /data/opt/etc/dropbear
# Нельзя монтировать свой каталог поверх /system/etc: пропадает системный etc и колонка перезагружается.
# root для dropbear виден только внутри отдельного chroot.
RF=/data/opt/rootfs
mkdir -p "$RF/etc" "$RF/dev" "$RF/proc" "$RF/system" "$RF/data/opt/etc/dropbear" "$RF/data/opt/bin"
cat > "$RF/etc/passwd" <<'EOS'
root:x:0:0:root:/data:/system/bin/sh
EOS
cat > "$RF/etc/shadow" <<'EOS'
root::19000:0:99999:7:::
EOS
printf '%s\n' 'root:x:0:root' > "$RF/etc/group"
printf '%s\n' '/system/bin/sh' > "$RF/etc/shells"
chmod 644 "$RF/etc/passwd" "$RF/etc/group" "$RF/etc/shells"
chmod 600 "$RF/etc/shadow"
chmod 755 /data/local/tmp/dropbear /data/local/tmp/dropbearkey
cp /data/local/tmp/dropbear /data/local/tmp/dropbearkey /data/opt/bin/
chmod 755 /data/opt/bin/dropbear /data/opt/bin/dropbearkey
chcon u:object_r:system_file:s0 /data/opt/bin/dropbear /data/opt/bin/dropbearkey 2>> "$LOG"
DB=/data/opt/bin/dropbear
DK=/data/opt/bin/dropbearkey
HK=/data/opt/etc/dropbear/dropbear_ed25519_host_key
if [ -s /data/local/tmp/authorized_keys ]; then
  cp /data/local/tmp/authorized_keys /data/opt/etc/dropbear/authorized_keys
  chmod 600 /data/opt/etc/dropbear/authorized_keys
fi
"$DB" -h >> "$LOG" 2>&1
[ -s "$HK" ] || "$DK" -t ed25519 -f "$HK" >> "$LOG" 2>&1
log "hk_bytes=$(wc -c < "$HK" 2>/dev/null)"
mountpoint -q "$RF/dev" || mount -o bind /dev "$RF/dev" >> "$LOG" 2>&1
mountpoint -q "$RF/proc" || mount -o bind /proc "$RF/proc" >> "$LOG" 2>&1
mountpoint -q "$RF/system" || mount -o bind /system "$RF/system" >> "$LOG" 2>&1
mountpoint -q "$RF/data/opt" || mount -o bind /data/opt "$RF/data/opt" >> "$LOG" 2>&1
pkill dropbear 2>/dev/null
# setsid: dropbear переживает выход оболочки эксплойта. chroot не трогает системный /etc.
toybox setsid chroot "$RF" /data/opt/bin/dropbear -B -D /data/opt/etc/dropbear -r "$HK" -p 2222 >> "$LOG" 2>&1 < /dev/null &
sleep 3
PID=$(pidof dropbear)
log "dropbear_pid=${PID:-none}"
chmod 666 /dev/graphics/fb4 /dev/graphics/fb5 2>> "$LOG"
# Кольцо отсюда не запускаем: этот шелл в контексте ядра и не видит службу activity,
# поэтому am broadcast не меняет громкость. Читатель поднимает сторож по adb от shell.
chmod 666 /sys/class/backlight/fb4/brightness /sys/class/backlight/fb5/brightness 2>> "$LOG"
# Когда поднимется наше приложение — отдать ему fb4/fb5 эксклюзивно,
# чтобы штатный LedService не рисовал поверх часов.
(
  i=0
  while [ "$i" -lt 40 ]; do
    pid=$(pidof com.yse.station 2>/dev/null)
    if [ -n "$pid" ]; then
      uid=$(awk '/^Uid:/{print $2; exit}' /proc/$pid/status 2>/dev/null)
      if [ -n "$uid" ]; then
        chown "$uid:$uid" /dev/graphics/fb4 /dev/graphics/fb5 2>> "$LOG"
        chmod 600 /dev/graphics/fb4 /dev/graphics/fb5 2>> "$LOG"
        log "fb own uid=$uid $(ls -l /dev/graphics/fb4 2>/dev/null)"
        # Уже открытый fd у io.sdk chown не отбирает — процесс надо перезапустить,
        # чтобы он открыл fb заново и получил EACCES. Пакет не отключаем.
        iopid=$(pidof com.yandex.io.sdk 2>/dev/null)
        if [ -n "$iopid" ]; then
          kill $iopid 2>> "$LOG"
          log "io.sdk restart pid=$iopid"
        fi
        break
      fi
    fi
    i=$((i + 1))
    sleep 3
  done
) >> "$LOG" 2>&1 &
echo 200 > /sys/class/backlight/fb4/brightness 2>> "$LOG"
echo 255 > /sys/class/backlight/fb5/brightness 2>> "$LOG"
echo 0 > /sys/fs/selinux/enforce 2>> "$LOG"
log "enforce=$(getenforce 2>/dev/null)"
log "fb4=$(ls -l /dev/graphics/fb4 2>/dev/null)"
dmesg 2>/dev/null | grep -i avc | tail -n 5 >> "$LOG"
date > /dev/.yse_rooted
chmod 644 /dev/.yse_rooted
if [ -n "$PID" ]; then
  echo AUTOROOT_PAYLOAD_OK
else
  echo AUTOROOT_DROPBEAR_FAIL
  tail -n 12 "$LOG"
fi
id
getenforce
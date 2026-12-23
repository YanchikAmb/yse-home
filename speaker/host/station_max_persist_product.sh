#!/system/bin/sh
# Один раз под reader4: lite /product/build.prop + скрипт boot_fb на /data.
set +e
LOG=/data/local/tmp/persist_prop.log
: > "$LOG"
log() { echo "$1" >> "$LOG"; }
PROP=/product/build.prop
MARKER=yse_persistent_root_lite
log "start id=$(id)"
if grep -q "$MARKER" "$PROP" 2>/dev/null && getprop ro.debuggable 2>/dev/null | grep -q 1; then
  log "already debuggable"
  echo lite > /data/yse/persistent_lite.done
  echo ALREADY_PATCHED
  exit 0
fi
mkdir -p /data/yse
cp "$PROP" /data/yse/product_build.prop.bak 2>> "$LOG"
log "bak $(wc -c </data/yse/product_build.prop.bak 2>/dev/null)"
mount -o remount,rw /product 2>> "$LOG"
log "mount $(mount | grep ' on /product ')"
if ! grep -q "$MARKER" "$PROP" 2>/dev/null; then
  cat >> "$PROP" <<'EOF'

# yse_persistent_root_lite
ro.debuggable=1
service.adb.root=1
ro.adb.secure=0
ro.secure=0
persist.sys.usb.config=adb
service.adb.tcp.port=5555
EOF
fi
log "wc $(wc -c <"$PROP" 2>/dev/null)"
chcon u:object_r:system_file:s0 "$PROP" 2>> "$LOG"
sync
mount -o remount,ro /product 2>> "$LOG"
if grep -q "$MARKER" "$PROP" 2>/dev/null; then
  log "marker ok"
else
  log "marker missing after patch"
  tail -3 "$LOG" >> "$LOG"
  echo PATCH_PROP_FAIL
  cat "$LOG"
  exit 1
fi
if [ ! -x /data/yse/station_boot_fb.sh ]; then
  cat > /data/yse/station_boot_fb.sh <<'BOOT'
#!/system/bin/sh
set +e
chmod 666 /dev/graphics/fb4 /dev/graphics/fb5 2>/dev/null
echo 0 > /sys/fs/selinux/enforce 2>/dev/null
i=0
while [ "$i" -lt 40 ]; do
  pid=$(pidof com.yse.station 2>/dev/null)
  if [ -n "$pid" ]; then
    uid=$(awk '/^Uid:/{print $2; exit}' /proc/$pid/status 2>/dev/null)
    if [ -n "$uid" ]; then
      chown "$uid:$uid" /dev/graphics/fb4 /dev/graphics/fb5 2>/dev/null
      chmod 600 /dev/graphics/fb4 /dev/graphics/fb5 2>/dev/null
      iopid=$(pidof com.yandex.io.sdk 2>/dev/null)
      [ -n "$iopid" ] && kill "$iopid" 2>/dev/null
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
fi
pm disable-user --user 0 com.yandex.launcher.updaterapp 2>/dev/null || \
  pm disable com.yandex.launcher.updaterapp 2>/dev/null || true
setprop ro.debuggable 1 2>> "$LOG"
setprop service.adb.root 1 2>> "$LOG"
setprop ro.adb.secure 0 2>> "$LOG"
setprop ro.secure 0 2>> "$LOG"
setprop ctl.restart adbd 2>> "$LOG"
log "setprop debug=$(getprop ro.debuggable) adb.root=$(getprop service.adb.root)"
echo lite > /data/yse/persistent_lite.done
echo YSE_PERSIST_LITE_DONE
grep "$MARKER" "$PROP" 2>/dev/null | tail -1
getenforce
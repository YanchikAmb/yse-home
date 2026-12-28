# -*- coding: utf-8 -*-
"""Сторож Max: один reader4 на новый boot_id (через ADB), без повторов в том же boot.

Запускается как yse-max-autoroot@stolovaya.service на frigate.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

IP = os.environ.get("YSE_SPEAKER", "")
SPEAKER_ID = os.environ.get("YSE_SPEAKER_ID", "stolovaya")
ADB = f"adb -s {IP}:5555" if IP else "adb"
STATE_DIR = Path(f"/var/lib/yse-max-autoroot-{SPEAKER_ID}")
STATE_DIR.mkdir(parents=True, exist_ok=True)
BOOT_ID_FILE = STATE_DIR / "last_boot_id"
DONE_FILE = STATE_DIR / "done_boot_id"
ATTEMPT_FILE = STATE_DIR / "attempted_boot_id"
ROOT_D = Path(os.environ.get("YSE_AUTOROOT_ROOT", "/storage/yse/s905x2-root"))


def ndk_path() -> str:
    chosen = os.environ.get("YSE_AUTOROOT_NDK", "").strip()
    if chosen:
        return chosen
    bundled = Path("/storage/yse/android-ndk-r26d")
    if (bundled / "ndk-build").is_file():
        return str(bundled)
    return "/home/administrator/android-ndk-r26d"


def lock_dir() -> Path:
    chosen = os.environ.get("YSE_AUTOROOT_LOCK", "").strip()
    if chosen:
        return Path(chosen)
    bundled = Path("/storage/yse/dropbear")
    if (bundled / "dropbear").is_file():
        return bundled
    return Path("/home/administrator/yse-stand/lock/bin")
AUTH_PUB = os.environ.get("YSE_AUTOROOT_KEY", "/home/administrator/.ssh/secretary_backup.pub")
MIN_UPTIME = int(os.environ.get("YSE_AUTOROOT_MIN_UP", "300"))
MIN_UPTIME_ADB_ROOT = int(os.environ.get("YSE_AUTOROOT_MIN_UP_LITE", "120"))
POLL = int(os.environ.get("YSE_AUTOROOT_POLL", "45"))
BOOT_FB_DEVICE = "/data/yse/station_boot_fb.sh"
BOOT_FB_HOST = "/storage/yse/app/station_max_boot_fb.sh"


def refresh() -> str:
    """Адрес из пакетов колонки. Кабель и Wi-Fi меняют его, сторож идёт следом."""
    global IP, ADB
    fallback = os.environ.get("YSE_SPEAKER", "").strip()
    base = os.environ.get("YSE_BASE", "").strip()
    if not base:
        env = Path("/storage/yse/%s.env" % SPEAKER_ID)
        try:
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.startswith("YSE_BASE="):
                    base = line.split("=", 1)[1].strip()
        except OSError:
            base = ""
    try:
        import yse_peer
        ip = yse_peer.current_for(base, fallback) if base else fallback
    except Exception:
        ip = fallback
    ip = (ip or fallback).strip()
    if ip and ip != IP:
        if IP:
            run(f"adb disconnect {IP}:5555", timeout=15)
            print("peer %s -> %s" % (IP, ip), flush=True)
        else:
            print("peer %s" % ip, flush=True)
        IP = ip
        ADB = "adb -s %s:5555" % IP
    return IP


def run(cmd: str, timeout: int = 120) -> tuple[int, str]:
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode, out.strip()


def adb_shell(script: str, timeout: int = 30) -> str:
    safe = script.replace("'", "'\"'\"'")
    _, out = run(f"{ADB} shell '{safe}'", timeout=timeout)
    return out


def connect() -> bool:
    run(f"adb connect {IP}:5555", timeout=25)
    code, out = run(f"{ADB} get-state", timeout=15)
    return code == 0 and "device" in out


def boot_id() -> str:
    return adb_shell("cat /proc/sys/kernel/random/boot_id").splitlines()[0].strip()


def uptime_sec() -> int:
    line = adb_shell("cat /proc/uptime").split()
    try:
        return int(float(line[0]))
    except (IndexError, ValueError):
        return 0


def rooted() -> bool:
    out = adb_shell("test -f /dev/.yse_rooted && echo MARKER")
    if "MARKER" in out:
        return True
    out = adb_shell("ls -l /dev/graphics/fb4 2>/dev/null")
    return bool(out and "u0_a" in out)


def persistent_lite() -> bool:
    out = adb_shell(
        "getprop ro.debuggable; test -f /data/yse/persistent_lite.done && echo FLAG"
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if lines and lines[0] == "1":
        return True
    if "FLAG" in out:
        return True
    out2 = adb_shell(
        "grep -q yse_persistent_root_lite /product/build.prop && echo LITE || echo no"
    )
    return "LITE" in out2


def try_adb_root_boot(bid: str) -> bool:
    """После lite-патча или /data/yse/persistent_lite.done: adb root + boot_fb."""
    if not persistent_lite():
        return False
    adb_shell(
        "getprop ro.debuggable | grep -q 1 || (setprop ro.debuggable 1; setprop ro.adb.secure 0; "
        "setprop ctl.restart adbd)"
    )
    run("adb kill-server", timeout=15)
    run("adb start-server", timeout=20)
    if not connect():
        return False
    code, out = run(f"{ADB} root", timeout=25)
    time.sleep(2)
    if not connect():
        return False
    uid_out = adb_shell("id", timeout=15)
    if "uid=0" not in uid_out:
        print("adb_root_fail", (out + uid_out)[-200:], flush=True)
        return False
    host_fb = BOOT_FB_HOST if os.path.isfile(BOOT_FB_HOST) else ""
    if host_fb:
        run(f"cp {host_fb} /tmp/station_max_boot_fb.sh", timeout=10)
        run(f"{ADB} push /tmp/station_max_boot_fb.sh {BOOT_FB_DEVICE}", timeout=30)
    adb_shell(f"chmod 755 {BOOT_FB_DEVICE} 2>/dev/null; sh {BOOT_FB_DEVICE}", timeout=90)
    tail = adb_shell("tail -n 4 /data/local/tmp/boot_fb.log 2>/dev/null; test -f /dev/.yse_rooted && echo MARKER_OK")
    ok = "BOOT_FB_OK" in tail or "MARKER_OK" in tail or rooted()
    print("adb_root_boot", tail[-400:], "ok", ok, flush=True)
    if ok:
        DONE_FILE.write_text(bid, encoding="utf-8")
        ATTEMPT_FILE.write_text(bid, encoding="utf-8")
    return ok


def ssh_up() -> bool:
    import socket
    sock = socket.socket()
    sock.settimeout(2)
    try:
        return sock.connect_ex((IP, 2222)) == 0
    except OSError:
        return False
    finally:
        sock.close()


def ssh_works() -> bool:
    """Порт 2222 сам по себе не рут: dropbear может слушать, а входа root ещё нет."""
    if not ssh_up():
        return False
    code, out = run(f"/storage/yse/bin/yse-ssh {IP} id", timeout=20)
    return code == 0 and "uid=0" in out


def build_reader4() -> bool:
    code, out = run(
        f'cd "{ROOT_D}" && python3 tools/build.py "{ndk_path()}" '
        '--payload-cmd "sh /data/local/tmp/as_payload.sh"',
        timeout=180,
    )
    if code != 0:
        print("build_reader4_fail", out[-800:])
    return code == 0 and (ROOT_D / "src" / "reader4").is_file()


def push_prereqs() -> bool:
    if not connect():
        return False
    lock = lock_dir()
    if lock.joinpath("dropbear").is_file():
        run(f"{ADB} push {lock}/dropbear /data/local/tmp/dropbear", timeout=60)
        run(f"{ADB} push {lock}/dropbearkey /data/local/tmp/dropbearkey", timeout=60)
    auth = AUTH_PUB
    run(f"test -f {auth} && {ADB} push {auth} /data/local/tmp/authorized_keys", timeout=30)
    src = "/storage/yse/app/station_max_as_payload.sh"
    if not os.path.isfile(src):
        src = "/storage/yse/pkg/host/station_max_as_payload.sh"
    run(f"cp {src} /tmp/as_payload.sh", timeout=10)
    code, _ = run(f"{ADB} push /tmp/as_payload.sh /data/local/tmp/as_payload.sh", timeout=30)
    if code != 0:
        return False
    adb_shell(
        "chmod 755 /data/local/tmp/as_payload.sh /data/local/tmp/dropbear /data/local/tmp/dropbearkey 2>/dev/null"
    )
    # На стенде уже лежит собранный reader4. Сборка в контейнере — только по YSE_AUTOROOT_BUILD=1.
    bundled = ROOT_D / "src" / "reader4"
    if os.environ.get("YSE_AUTOROOT_BUILD", "").strip() == "1":
        if build_reader4() and bundled.is_file():
            code, _ = run(f"{ADB} push {bundled} /data/local/tmp/reader4", timeout=60)
            return code == 0
    elif bundled.is_file():
        code, _ = run(f"{ADB} push {bundled} /data/local/tmp/reader4", timeout=60)
        if code == 0:
            print("reader4 push bundled", flush=True)
            return True
    have = adb_shell("test -x /data/local/tmp/reader4 && echo HAVE")
    if "HAVE" in have:
        print("reader4 keep device binary", flush=True)
        return True
    print("reader4_missing", flush=True)
    return False


def run_reader4_once(bid: str) -> bool:
    if not push_prereqs():
        return False
    ATTEMPT_FILE.write_text(bid, encoding="utf-8")
    # adbd рвёт связь под нагрузкой. Если держать reader4 в этом shell, обрыв
    # убивает процесс посреди ядра. Запуск отдельно, потом только читаем журнал.
    adb_shell(
        "chmod 755 /data/local/tmp/reader4 /data/local/tmp/as_payload.sh; "
        "rm -f /data/local/tmp/r4_autoroot.log; "
        "toybox setsid /data/local/tmp/reader4 </dev/null >/data/local/tmp/r4_autoroot.log 2>&1 & "
        "echo STARTED",
        timeout=20,
    )
    out = ""
    deadline = time.time() + 240
    while time.time() < deadline:
        time.sleep(5)
        if not connect():
            continue
        out = adb_shell(
            "tail -n 30 /data/local/tmp/r4_autoroot.log 2>/dev/null; echo ---; pidof reader4 || true",
            timeout=15,
        )
        if "AUTOROOT_PAYLOAD_OK" in out or "AUTOROOT_DROPBEAR_FAIL" in out:
            break
        alive = any(part.strip().isdigit() for part in out.split("---")[-1].split())
        if "PGD_RESTORED" in out and not alive:
            break
        if not alive and "STARTED" not in out and len(out.strip()) > 80 and "PGD_RESTORED" not in out:
            break
    out = adb_shell(
        "grep -E 'AUTOROOT_PAYLOAD_OK|DROPBEAR_FAIL|passwd_root' /data/local/tmp/r4_autoroot.log /data/local/tmp/autoroot_payload.log 2>/dev/null; "
        "test -f /dev/.yse_rooted && echo MARKER_OK"
    )
    ok = False
    if "passwd_root=1" in out or "passwd_mount=1" in out:
        ok = True
    if ssh_works():
        ok = True
    elif "AUTOROOT_PAYLOAD_OK" in out and ssh_up():
        print("reader4_dropbear_no_login", flush=True)
    print("reader4_result", out[-500:], "ssh_ok", ssh_works())
    return ok


def exploit_ran_this_boot() -> bool:
    """Журнал reader4 новее загрузки. Повтор в той же загрузке гасит экран."""
    out = adb_shell(
        "f=/data/local/tmp/r4_autoroot.log; "
        "if [ -f \"$f\" ]; then echo $(( $(date +%s) - $(stat -c %Y \"$f\") )); else echo missing; fi"
    )
    line = ""
    for part in out.splitlines():
        part = part.strip()
        if part.isdigit() or part == "missing":
            line = part
    if line == "missing" or not line.isdigit():
        return False
    return int(line) < uptime_sec() + 30


def maybe_run_for_boot(bid: str) -> None:
    # Готово только если вход root по SSH реально работает. Открытый порт — не рут.
    if ssh_works():
        print("autoroot ssh ok, skip", flush=True)
        if not DONE_FILE.is_file():
            DONE_FILE.write_text(bid, encoding="utf-8")
        return
    if ssh_up():
        print("autoroot port_open_no_login", flush=True)
    prev = BOOT_ID_FILE.read_text(encoding="utf-8").strip() if BOOT_ID_FILE.is_file() else ""
    done = DONE_FILE.read_text(encoding="utf-8").strip() if DONE_FILE.is_file() else ""
    attempted = ATTEMPT_FILE.read_text(encoding="utf-8").strip() if ATTEMPT_FILE.is_file() else ""
    if bid != prev:
        BOOT_ID_FILE.write_text(bid, encoding="utf-8")
        for f in (DONE_FILE, ATTEMPT_FILE):
            if f.is_file():
                f.unlink()
    if bid == done and ssh_works():
        return
    u = uptime_sec()
    min_up = MIN_UPTIME_ADB_ROOT if persistent_lite() else MIN_UPTIME
    if u < min_up:
        return
    if bid == done and rooted():
        return
    if persistent_lite():
        print("autoroot uptime=%s — adb root path" % u, flush=True)
        if try_adb_root_boot(bid):
            return
    if bid == done:
        return
    # Попытка без эксплоита (старый журнал, SSH нет) не занимает загрузку.
    # Повтор, если reader4 в этой загрузке уже отработал, гасит экран.
    if bid == attempted and exploit_ran_this_boot():
        return
    if u < MIN_UPTIME:
        return
    print("autoroot uptime=%s — reader4 once" % u, flush=True)
    run_reader4_once(bid)
    if ssh_works():
        DONE_FILE.write_text(bid, encoding="utf-8")


RING_MARK = "yse-ring-http-20261224"
RING_SH = """#!/system/bin/sh
trap '' HUP
# yse-ring-http-20261224
# media volume поднимает Java на каждый щелчок (~0,7 с) и на это время кольцо глухое,
# поэтому полный поворот почти ничего не менял. Страница колонки отвечает за ~0,02 с.
# Шаг 10 из 100: короткий поворот, не несколько оборотов.
STEP=10
vol_of() {
  sed -n 's/.*"volume":\\([0-9][0-9]*\\).*/\\1/p'
}
while true; do
  line=$(getevent -l -c 1 /dev/input/event2 2>/dev/null) || {
    usleep 200000
    continue
  }
  case "$line" in
    *KEY_PAGEUP*DOWN*|*KEY_PAGEUP*REPEAT*|*KEY_PAGEUP*00000001*|*KEY_PAGEUP*00000002*|*0068*00000001*|*0068*00000002*)
      step=$STEP ;;
    *KEY_PAGEDOWN*DOWN*|*KEY_PAGEDOWN*REPEAT*|*KEY_PAGEDOWN*00000001*|*KEY_PAGEDOWN*00000002*|*006d*00000001*|*006d*00000002*)
      step=$((-STEP)) ;;
    *)
      continue ;;
  esac
  vol=$(wget -T 2 -q -O - http://127.0.0.1:18080/api/volume 2>/dev/null | vol_of)
  if [ -z "$vol" ]; then
    vol=$(media volume --stream 3 --get 2>/dev/null | sed -n 's/.*volume is \\([0-9][0-9]*\\).*/\\1/p')
  fi
  [ -n "$vol" ] || continue
  next=$((vol + step))
  if [ "$next" -lt 0 ]; then next=0; fi
  if [ "$next" -gt 100 ]; then next=100; fi
  if ! wget -T 2 -q -O /dev/null --post-data="$next" http://127.0.0.1:18080/api/volume 2>/dev/null; then
    media volume --stream 3 --set "$next" >/dev/null 2>&1
  fi
done
"""


def ring_text() -> str:
    return RING_SH.replace("\r\n", "\n").replace("\r", "").strip()


def stop_ring() -> None:
    adb_shell(
        "ps -A -o PID,ARGS | grep yse-ring-adb.sh | grep -v grep | while read pid rest; do kill $pid; done; "
        "ps -A -o PID,ARGS | grep getevent | grep event2 | grep -v grep | while read pid rest; do kill $pid; done; "
        "echo RING_STOPPED"
    )
    time.sleep(0.3)


def ensure_ring() -> None:
    """Кольцо крутит громкость. Живой старый читатель больше не оставляем."""
    want = ring_text()
    got = adb_shell("cat /data/local/tmp/yse-ring-adb.sh 2>/dev/null").replace("\r\n", "\n").replace("\r", "").strip()
    running = "yse-ring-adb.sh" in adb_shell("ps -A -o ARGS | grep yse-ring-adb.sh | grep -v grep")
    if running and got == want and RING_MARK in got:
        return
    if running or (got and got != want):
        print("ring replace stale", flush=True)
        stop_ring()
    local = STATE_DIR / "yse-ring-adb.sh"
    local.write_text(want + "\n", encoding="utf-8", newline="\n")
    code, pushed = run(f"{ADB} push {local} /data/local/tmp/yse-ring-adb.sh", timeout=20)
    if code != 0:
        print("ring push fail", pushed[-200:], flush=True)
        return
    started = adb_shell(
        "chmod 755 /data/local/tmp/yse-ring-adb.sh; "
        "toybox setsid sh /data/local/tmp/yse-ring-adb.sh </dev/null >/data/local/tmp/yse-ring-adb.log 2>&1 & "
        "echo RING_STARTED"
    )
    print("ring", started.strip()[-80:], flush=True)


def main() -> None:
    print(f"watchdog speaker={SPEAKER_ID}")
    while True:
        try:
            refresh()
            if not IP:
                print("adb_not_ready")
            elif connect():
                ensure_ring()
                bid = boot_id()
                if bid:
                    maybe_run_for_boot(bid)
            else:
                print("adb_not_ready")
        except Exception as exc:
            print("watchdog_error", exc)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
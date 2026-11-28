#!/usr/bin/env python3
"""LANDeploy agent - runs on client PCs, receives software from the LANDeploy
server and ASKS THE USER before installing anything (unless the admin marked
the package as silent).

    python landeploy_agent.py --token <agent token>                 # auto-discovers the server
    python landeploy_agent.py --server http://192.168.1.10:8080 --token <token>

Run it with admin/root rights (installers need them). On Windows the simplest
way is a Scheduled Task "At log on", "Run with highest privileges", so the
consent dialog appears on the user's desktop.
"""
import argparse
import getpass
import hashlib
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path

VERSION = "1.9.0"
IS_WIN = os.name == "nt"

# When packaged (PyInstaller / AppImage), our bundled libraries must not leak into the system
# programs we launch (zenity, apt, installers) or they crash on a library/symbol mismatch.
_HOST_ENV_VARS = ("LD_LIBRARY_PATH", "LD_PRELOAD", "GTK_PATH", "GDK_PIXBUF_MODULE_FILE",
                  "GDK_PIXBUF_MODULEDIR", "GIO_MODULE_DIR", "GI_TYPELIB_PATH", "GSETTINGS_SCHEMA_DIR",
                  "FONTCONFIG_FILE", "FONTCONFIG_PATH", "GCONV_PATH", "QT_PLUGIN_PATH", "XDG_DATA_DIRS",
                  "PYTHONHOME", "PYTHONPATH")


def host_env(extra=None):
    env = dict(os.environ)
    for var in _HOST_ENV_VARS:
        orig = env.pop(var + "_ORIG", None)
        if orig:
            env[var] = orig
        else:
            env.pop(var, None)
    if extra:
        env.update(extra)
    return env
if IS_WIN:
    AGENT_DIR = Path(os.environ.get("PROGRAMDATA", "C:\\ProgramData")) / "LANDeploy-Agent"
    STATE = AGENT_DIR / "agent.json"
    OLD_STATE = AGENT_DIR.parent / "LANDeploy" / "agent.json"         # before 1.2: shared with the server app
elif os.geteuid() == 0:
    STATE = Path("/var/lib/landeploy-agent/agent.json")
    OLD_STATE = Path("/var/lib/landeploy/agent.json")
else:
    STATE = OLD_STATE = Path.home() / ".landeploy" / "agent.json"


def discover(timeout=3):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(timeout)
    try:
        s.sendto(b"LANDEPLOY?", ("255.255.255.255", 4012))
        data, _ = s.recvfrom(256)
        if data.startswith(b"LANDEPLOY "):
            return data[10:].decode().strip()
    except OSError:
        return None
    finally:
        s.close()


def macs():
    out = set()
    try:
        if IS_WIN:
            r = subprocess.run(["getmac", "/fo", "csv", "/nh"], capture_output=True, text=True)
            for line in r.stdout.splitlines():
                m = line.split(",")[0].strip('"')
                if len(m) == 17:
                    out.add(m.replace("-", ":").lower())
        else:
            for p in Path("/sys/class/net").iterdir():
                a = (p / "address").read_text().strip()
                if a and a != "00:00:00:00:00:00":
                    out.add(a)
    except Exception:
        pass
    n = uuid.getnode()
    out.add(":".join(f"{(n >> s) & 0xff:02x}" for s in range(40, -1, -8)))
    return sorted(out)


class Client:
    def __init__(self, server, token):
        self.server, self.token = server.rstrip("/"), token

    def call(self, path, body=None):
        req = urllib.request.Request(self.server + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Agent-Token": self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")

    def download(self, url, dest, on_progress=None, resume=False):
        """Download url to dest. With resume=True, continue a partial file via an HTTP Range request."""
        dest = Path(dest)
        h = hashlib.sha256()
        start, mode = 0, "wb"
        if resume and dest.exists() and dest.stat().st_size > 0:
            start = dest.stat().st_size
            with open(dest, "rb") as f:                # re-hash what we already have
                for blk in iter(lambda: f.read(1 << 20), b""):
                    h.update(blk)
            mode = "ab"
        headers = {"X-Agent-Token": self.token}
        if start:
            headers["Range"] = f"bytes={start}-"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as r:
            if start and r.getcode() != 206:           # server didn't honour the range: start over
                h, start, mode = hashlib.sha256(), 0, "wb"
            total = int(r.headers.get("Content-Length") or 0) + start
            done = start
            with open(dest, mode) as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if on_progress:
                        on_progress(done, total)
        return h.hexdigest()


# ------------------------------------------------------------------ consent UI
def _win_ask(title, text, timeout):
    """Show Yes/No on the logged-in user's desktop. Works even when the agent runs as SYSTEM
    (scheduled task at startup), via WTSSendMessage."""
    import ctypes
    from ctypes import wintypes
    sid = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
    if sid == 0xFFFFFFFF:                                       # nobody logged on
        return False
    style = 0x4 | 0x20 | 0x40000 | 0x10000                       # YESNO | QUESTION | TOPMOST | SETFOREGROUND
    resp = wintypes.DWORD(0)
    ok = ctypes.windll.wtsapi32.WTSSendMessageW(None, sid, title, len(title) * 2, text, len(text) * 2,
                                                style, timeout, ctypes.byref(resp), True)
    return bool(ok) and resp.value == 6                          # IDYES (32000 = timeout)


def _linux_session():
    """Find the active graphical session so a root service can show a dialog to that user."""
    try:
        out = subprocess.run(["loginctl", "list-sessions", "--no-legend"], capture_output=True, text=True).stdout
        for line in out.splitlines():
            sid = line.split()[0]
            r = subprocess.run(["loginctl", "show-session", sid, "-p", "Type", "-p", "Active", "-p", "Name",
                                "-p", "User", "-p", "Display"], capture_output=True, text=True).stdout
            p = dict(x.split("=", 1) for x in r.splitlines() if "=" in x)
            if p.get("Active") == "yes" and p.get("Type") in ("x11", "wayland"):
                uid = p["User"]
                env = {"DISPLAY": p.get("Display") or ":0", "XDG_RUNTIME_DIR": f"/run/user/{uid}",
                       "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}
                if p["Type"] == "wayland":
                    env["WAYLAND_DISPLAY"] = "wayland-0"
                return p["Name"], env
    except Exception:
        pass
    return None, None


def ask_user(title, text, timeout=300):
    """Return True only if the user explicitly clicks Yes. No answer = no install."""
    if IS_WIN:
        try:
            return _win_ask(title, text, timeout)
        except Exception:
            import ctypes
            return ctypes.windll.user32.MessageBoxW(0, text, title, 0x4 | 0x20 | 0x40000) == 6
    zen = ["--question", "--title", title, "--text", text, f"--timeout={timeout}", "--width=420"]
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        for exe, args in (("zenity", zen), ("kdialog", ["--title", title, "--yesno", text])):
            if shutil.which(exe):
                return subprocess.run([exe] + args, env=host_env()).returncode == 0
    elif os.geteuid() == 0 and shutil.which("zenity"):          # root service: ask the desktop user
        user, env = _linux_session()
        if user:
            cmd = ["runuser", "-u", user, "--", "env"] + [f"{k}={v}" for k, v in env.items()] + ["zenity"] + zen
            return subprocess.run(cmd, env=host_env()).returncode == 0
    if sys.stdin and sys.stdin.isatty():
        return input(f"{title}\n{text}\nInstall? [y/N] ").strip().lower() in ("y", "yes")
    return False


def fix_command(cmd):
    """winget isn't on PATH for the SYSTEM account: use its full path."""
    if IS_WIN and cmd.lower().startswith("winget") and not shutil.which("winget"):
        import glob
        hits = sorted(glob.glob(r"C:\Program Files\WindowsApps\Microsoft.DesktopAppInstaller_*_x64__8wekyb3d8bbwe\winget.exe"))
        if hits:
            return f'"{hits[-1]}"' + cmd[6:]
    return cmd


# ------------------------------------------------------------------ installers
ZIP_DEFAULTS = ["setup.exe", "install.cmd", "install.bat", "install.ps1", "install.sh"]


def unzip_package(path, into=None):
    """Extract a folder-type package (e.g. Office: setup.exe + Office\\ + configuration.xml).
    Returns the folder that holds the installer (descends into a single top-level folder)."""
    import zipfile
    dest = (Path(into) if into else path.parent) / "pkg"
    with zipfile.ZipFile(path) as z:
        for m in z.infolist():                                     # refuse ../ paths
            target = (dest / m.filename).resolve()
            if dest.resolve() not in target.parents and target != dest.resolve():
                raise ValueError(f"unsafe path in zip: {m.filename}")
        z.extractall(dest)
    items = list(dest.iterdir())
    while len(items) == 1 and items[0].is_dir():
        dest = items[0]
        items = list(dest.iterdir())
    return dest


def zip_command(folder, args):
    """args is the command line to run inside the extracted folder; guessed if empty."""
    if args.strip():
        return args
    for name in ZIP_DEFAULTS:
        if (folder / name).is_file():
            if name.endswith(".ps1"):
                return f"powershell -NoProfile -ExecutionPolicy Bypass -File {name}"
            if name.endswith(".sh"):
                return f"sh {name}"
            return name
    raise ValueError("package: set the command to run (e.g. setup.exe /configure configuration.xml)")


IMAGE_EXT = (".img", ".iso")


def mount_image(path, work):
    """Mount a disk image (e.g. Microsoft's Office .img) read-only; returns its root folder."""
    if IS_WIN:
        p = str(path).replace("'", "''")
        ps = (f"$i = Mount-DiskImage -ImagePath '{p}' -StorageType ISO -Access ReadOnly -PassThru; "
              "($i | Get-Volume).DriveLetter")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True)
        letter = r.stdout.strip()[-1:]
        if r.returncode or not letter.isalpha():
            raise RuntimeError("could not mount the image: " + (r.stderr.strip() or r.stdout.strip())[-300:])
        return Path(f"{letter}:\\")
    mnt = work / "image"
    mnt.mkdir(exist_ok=True)
    for fs in ("udf", "iso9660"):
        if subprocess.run(["mount", "-t", fs, "-o", "loop,ro", str(path), str(mnt)], capture_output=True).returncode == 0:
            return mnt
    raise RuntimeError("could not mount the image")


def unmount_image(path, work):
    if IS_WIN:
        p = str(path).replace("'", "''")
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        f"Dismount-DiskImage -ImagePath '{p}' -ErrorAction SilentlyContinue | Out-Null"], capture_output=True)
    else:
        subprocess.run(["umount", str(work / "image")], capture_output=True)


def install_cmd(path, args):
    ext = path.suffix.lower()
    a = args.split() if args else []
    if ext == ".msi":
        return ["msiexec", "/i", str(path)] + (a or ["/qn", "/norestart"])
    if ext == ".exe":
        return [str(path)] + a
    if ext == ".ps1":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)] + a
    if ext in (".bat", ".cmd"):
        return ["cmd", "/c", str(path)] + a
    if ext == ".deb":
        return ["apt-get", "install", "-y", str(path)] if shutil.which("apt-get") else ["dpkg", "-i", str(path)]
    if ext == ".rpm":
        for pm in ("dnf", "zypper", "yum"):
            if shutil.which(pm):
                return [pm, "install", "-y", str(path)]
        return ["rpm", "-i", str(path)]
    if ext == ".sh":
        return ["sh", str(path)] + a
    if ext == ".appimage":
        dest = Path("/opt/landeploy-apps") / path.name
        return ["sh", "-c", f'mkdir -p /opt/landeploy-apps && cp "{path}" "{dest}" && chmod +x "{dest}"']
    raise ValueError(f"don't know how to install {path.name}")


# ------------------------------------------------------------------ runners
def logged_on_user():
    if IS_WIN:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            "(Get-CimInstance Win32_ComputerSystem).UserName"], capture_output=True, text=True)
        return r.stdout.strip() or None
    return _linux_session()[0]


def cache_dir():
    d = (AGENT_DIR / "cache") if IS_WIN else (Path(tempfile.gettempdir()) / "landeploy-cache")
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_file(job):
    key = (job.get("sha256") or hashlib.sha256(job.get("url", "").encode()).hexdigest())[:16]
    return cache_dir() / f"{key}{Path(job.get('file', 'pkg')).suffix}"


def sweep_leftovers():
    """Remove stale job folders and trim the launch log (startup housekeeping)."""
    try:
        import time as _t
        jobs = AGENT_DIR / "jobs"
        if jobs.is_dir():
            shutil.rmtree(jobs, ignore_errors=True)
        for f in cache_dir().glob("*"):                # drop half-downloads older than a week
            if _t.time() - f.stat().st_mtime > 7 * 86400:
                f.unlink(missing_ok=True)
        log = PROGRESS_DIR / "launch.log"
        if log.is_file() and log.stat().st_size > 200000:
            lines = log.read_text(errors="replace").splitlines()[-500:]
            log.write_text("\n".join(lines) + "\n")
    except Exception:
        pass


def job_dir(jid):
    if IS_WIN:
        d = AGENT_DIR / "jobs" / jid
        d.mkdir(parents=True, exist_ok=True)
        return d
    d = Path(tempfile.mkdtemp(prefix=f"landeploy-{jid}-"))
    d.chmod(0o755)
    return d


def _kill_tree(p):
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGTERM)
        except Exception:
            p.terminate()


def run_system(cmd, cwd, timeout, cancelled=None):
    if isinstance(cmd, str):
        cmd = fix_command(cmd)
    kw = {} if IS_WIN else {"start_new_session": True}
    p = subprocess.Popen(cmd, shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, cwd=cwd, env=host_env(), **kw)
    deadline = time.time() + timeout
    while p.poll() is None:
        if cancelled is not None and cancelled.is_set():
            _kill_tree(p)
            return None, "(stopped)"
        if time.time() > deadline:
            _kill_tree(p)
            return 1, "(timed out)"
        time.sleep(2)
    out = p.stdout.read() if p.stdout else ""
    return p.returncode, out or ""


def run_user(cmd, cwd, timeout, jid, cancelled=None):
    """Run inside the logged-in user's account, so per-user apps (Antigravity, VS Code user setup,
    Cursor, Discord...) land in THEIR profile instead of the SYSTEM profile."""
    line = cmd if isinstance(cmd, str) else subprocess.list2cmdline(cmd)
    cwd = Path(cwd)
    if not IS_WIN:
        user, env = _linux_session()
        full = ["runuser", "-u", user, "--", "env"] + [f"{k}={v}" for k, v in env.items()] + ["sh", "-c", line]
        p = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=cwd,
                             env=host_env(), start_new_session=True)
        deadline = time.time() + timeout
        while p.poll() is None:
            if cancelled is not None and cancelled.is_set():
                _kill_tree(p)
                return None, "(stopped)"
            if time.time() > deadline:
                _kill_tree(p)
                return 1, "(timed out)"
            time.sleep(2)
        return p.returncode, (p.stdout.read() if p.stdout else "")
    user = logged_on_user()
    log, rc, bat = cwd / "out.log", cwd / "rc.txt", cwd / "run.cmd"
    rc.unlink(missing_ok=True)
    bat.write_text(f'@echo off\r\ncd /d "{cwd}"\r\n{line} > "{log}" 2>&1\r\necho %errorlevel%> "{rc}"\r\n')
    subprocess.run(["icacls", str(cwd), "/grant", "*S-1-5-32-545:(OI)(CI)M", "/T", "/Q"], capture_output=True)
    task = f"LANDeploy-job-{jid}"
    ps = (f"$a = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c \"{bat}\"'; "
          f"$p = New-ScheduledTaskPrincipal -UserId '{user}' -LogonType Interactive -RunLevel Limited; "
          f"Register-ScheduledTask -TaskName '{task}' -Action $a -Principal $p -Force | Out-Null; "
          f"Start-ScheduledTask -TaskName '{task}'")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"could not start the task as {user}: {r.stderr.strip()[-400:]}")
    try:
        deadline = time.time() + timeout
        while not rc.exists():
            if cancelled is not None and cancelled.is_set():
                subprocess.run(["schtasks", "/end", "/tn", task], capture_output=True)
                return None, "(stopped)"
            if time.time() > deadline:
                raise TimeoutError("installer did not finish in time")
            time.sleep(3)
        time.sleep(1)
        code = int((rc.read_text(errors="replace").strip() or "1").split()[0])
        return code, f"(ran as {user})\n" + (log.read_text(errors="replace") if log.exists() else "")
    finally:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        f"Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false"], capture_output=True)


PROGRESS_DIR = (STATE.parent / "progress")


def write_progress(jid, name, phase, percent, done=False):
    try:
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        (PROGRESS_DIR / f"{jid}.json").write_text(json.dumps(
            {"name": name, "phase": phase or "", "percent": percent if percent is not None else -1, "done": done}))
    except Exception:
        pass


PROGRESS_PS1 = r'''
param([string]$File)
$ErrorActionPreference = "SilentlyContinue"
$Host.UI.RawUI.WindowTitle = "LANDeploy - software install"
try { $Host.UI.RawUI.BackgroundColor = "Black"; Clear-Host } catch {}
Write-Host "  LANDeploy is installing software on this computer." -ForegroundColor Cyan
Write-Host "  Please leave this window open until it finishes." -ForegroundColor DarkGray
Write-Host ""
$last = ""
while ($true) {
  if (-not (Test-Path $File)) { break }
  $j = $null
  try { $j = Get-Content $File -Raw | ConvertFrom-Json } catch {}
  if ($j) {
    $p = [int]$j.percent
    if ($p -ge 0) { Write-Progress -Activity $j.name -Status $j.phase -PercentComplete $p }
    else { Write-Progress -Activity $j.name -Status "$($j.phase)..." }
    $line = "  $($j.phase)" + $(if ($p -ge 0) { " - $p%" } else { "..." })
    if ($line -ne $last) { Write-Host $line; $last = $line }
    if ($j.done) {
      Write-Progress -Activity $j.name -Completed
      Write-Host ""; Write-Host "  Finished." -ForegroundColor Green
      Start-Sleep 3; break
    }
  }
  Start-Sleep -Milliseconds 700
}
'''


def _progress_log(msg):
    try:
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        with open(PROGRESS_DIR / "launch.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _win_spawn_in_session(cmdline):
    """Start a VISIBLE process on the active user's desktop from a SYSTEM service (CreateProcessAsUser)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    ue = ctypes.WinDLL("userenv", use_last_error=True)
    wts.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    wts.WTSQueryUserToken.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]

    class STARTUPINFO(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
                    ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

    adv.CreateProcessAsUserW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.LPWSTR, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPWSTR,
        ctypes.POINTER(STARTUPINFO), ctypes.POINTER(PROCESS_INFORMATION)]

    sid = wts.WTSGetActiveConsoleSessionId()
    if sid == 0xFFFFFFFF:
        _progress_log("no active console session")
        return False
    hTok = wintypes.HANDLE()
    if not wts.WTSQueryUserToken(sid, ctypes.byref(hTok)):
        _progress_log(f"WTSQueryUserToken failed err={ctypes.get_last_error()} (agent not SYSTEM?)")
        return False
    hDup = wintypes.HANDLE()
    env = ctypes.c_void_p()
    try:
        if not adv.DuplicateTokenEx(hTok, 0x02000000, None, 2, 1, ctypes.byref(hDup)):  # MAXIMUM_ALLOWED, Primary
            _progress_log(f"DuplicateTokenEx failed err={ctypes.get_last_error()}")
            return False
        ue.CreateEnvironmentBlock(ctypes.byref(env), hDup, False)
        si = STARTUPINFO()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = "winsta0\\default"
        si.dwFlags = 1          # STARTF_USESHOWWINDOW
        si.wShowWindow = 1      # SW_SHOWNORMAL
        pi = PROCESS_INFORMATION()
        buf = ctypes.create_unicode_buffer(cmdline)
        ok = adv.CreateProcessAsUserW(hDup, None, buf, None, None, False,
                                      0x00000010 | 0x00000400,   # NEW_CONSOLE | UNICODE_ENVIRONMENT
                                      env, None, ctypes.byref(si), ctypes.byref(pi))
        if not ok:
            _progress_log(f"CreateProcessAsUser failed err={ctypes.get_last_error()}")
            return False
        k32.CloseHandle(pi.hProcess)
        k32.CloseHandle(pi.hThread)
        _progress_log(f"progress window launched in session {sid}")
        return True
    finally:
        if env:
            ue.DestroyEnvironmentBlock(env)
        if hDup:
            k32.CloseHandle(hDup)
        k32.CloseHandle(hTok)


def show_progress_window(jid):
    """Best-effort: show a small progress window on the logged-in user's desktop (Windows)."""
    if not IS_WIN:
        return
    try:
        if not logged_on_user():
            return
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        ps1 = PROGRESS_DIR / "progress.ps1"
        ps1.write_text(PROGRESS_PS1, encoding="utf-8")
        jfile = PROGRESS_DIR / f"{jid}.json"
        cmdline = f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{ps1}" -File "{jfile}"'
        if not _win_spawn_in_session(cmdline):
            launch_in_user_session(ps1, jfile, jid)      # fallback: one-shot interactive task
    except Exception as e:
        print("progress window:", e)


def launch_in_user_session(ps1, jfile, jid):
    """Open a VISIBLE PowerShell console on the logged-in user's desktop (via a one-shot task)."""
    user = logged_on_user()
    if not user:
        return
    task = f"LANDeployUI-{jid}"
    # cmd /c start "" ... forces a new, visible console window in the user's session
    inner = f'start "LANDeploy" powershell -NoProfile -ExecutionPolicy Bypass -File "{ps1}" -File "{jfile}"'
    ps = ("$a = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c " + inner.replace("'", "''") + "'; "
          f"$p = New-ScheduledTaskPrincipal -UserId '{user}' -LogonType Interactive -RunLevel Limited; "
          f"Register-ScheduledTask -TaskName '{task}' -Action $a -Principal $p -Force | Out-Null; "
          f"Start-ScheduledTask -TaskName '{task}'")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True)


class Cancelled(Exception):
    pass


def run_job(cli, job):
    jid = job["job_id"]
    as_user = job.get("run_as") == "user"
    cancelled = threading.Event()
    stop_poll = threading.Event()

    def poll_cancel():
        while not stop_poll.is_set():
            try:
                if cli.call(f"/api/agent/jobstate?id={jid}").get("cancelled"):
                    cancelled.set()
                    return
            except Exception:
                pass
            stop_poll.wait(4)
    threading.Thread(target=poll_cancel, daemon=True).start()

    def report(status, msg="", percent=None, phase=None):
        write_progress(jid, job.get("name", ""), phase, percent, done=status in ("success", "failed", "denied", "cancelled"))
        body = {"job_id": jid, "status": status, "message": msg}
        if percent is not None:
            body["percent"] = percent
        if phase is not None:
            body["phase"] = phase
        try:
            return cli.call("/api/agent/report", body)
        except Exception as e:
            print("report failed:", e)
            return {}

    if as_user and not logged_on_user():
        report("pending", "Waiting for someone to log on (this app installs into the user's account).")
        return
    if job.get("consent", True):
        if report("asking").get("cancelled"):
            return
        text = (f"Your IT administrator wants to install:\n\n    {job['name']}\n\n"
                f"on this computer ({socket.gethostname()}).\n\nAllow the installation now?")
        if not ask_user("LANDeploy - software installation", text):
            report("denied", "User declined (or did not answer).")
            return
    report("running", "Installing..." + (" (as the logged-in user)" if as_user else ""))
    work = job_dir(jid)
    image = None
    show_progress_window(jid)
    try:
        if job.get("command"):
            cmd, cwd, limit = job["command"], work, 3600
        else:
            path = cache_file(job)                     # persistent, so a retry resumes the partial
            last = [0.0]

            def on_dl(done, total):
                import time as _t
                if cancelled.is_set():
                    raise Cancelled()
                pct = int(done * 100 / total) if total else 0
                if _t.time() - last[0] > 1.5 or pct >= 100:
                    last[0] = _t.time()
                    mb = f"{done >> 20} MB" + (f" / {total >> 20} MB" if total else "")
                    report("running", f"Downloading {job['file']} ({mb})", percent=pct, phase="Downloading")

            digest = cli.download(job["url"], path, on_dl, resume=True)
            if job.get("sha256") and digest != job["sha256"]:
                path.unlink(missing_ok=True)           # corrupt: drop it so a retry starts clean
                return report("failed", "Checksum mismatch - download corrupted or tampered with.")
            if path.suffix.lower() in IMAGE_EXT:                # disk image: mount it, run setup from it
                report("running", "Mounting the image...", phase="Mounting")
                cwd = mount_image(path, work)
                image = path
                cmd, limit = zip_command(cwd, job.get("args", "")), 4 * 3600
            elif path.suffix.lower() == ".zip":                   # folder package: unzip, run command inside
                report("running", "Extracting package...", phase="Extracting")
                cwd = unzip_package(path, work)
                cmd, limit = zip_command(cwd, job.get("args", "")), 4 * 3600
            else:
                if not IS_WIN:
                    path.chmod(0o755)
                cmd, cwd, limit = install_cmd(path, job.get("args", "")), work, 3600
        report("running", "Installing...", phase="Installing")
        code, out = (run_user(cmd, cwd, limit, jid, cancelled) if as_user
                     else run_system(cmd, cwd, limit, cancelled))
        if code is None or cancelled.is_set():
            report("cancelled", "Stopped by the administrator.")
        else:
            ok = code in (0, 3010, 1641)                           # 3010/1641 = success, reboot required
            if ok and not job.get("command"):
                cache_file(job).unlink(missing_ok=True)            # installed: remove the cached download
            report("success" if ok else "failed", f"exit code {code}\n{out[-1500:]}")
    except Cancelled:
        report("cancelled", "Stopped by the administrator.")
    except Exception as e:
        report("failed", repr(e))
    finally:
        stop_poll.set()
        if image:
            unmount_image(image, work)
        if IS_WIN:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            f"Unregister-ScheduledTask -TaskName 'LANDeployUI-{jid}' -Confirm:$false "
                            "-ErrorAction SilentlyContinue"], capture_output=True)
        try:
            (PROGRESS_DIR / f"{jid}.json").unlink()
        except Exception:
            pass
        shutil.rmtree(work, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="LANDeploy agent")
    ap.add_argument("--server", help="http://ip:8080 (auto-discovered if omitted)")
    ap.add_argument("--token", required=True, help="agent token shown in the LANDeploy console")
    ap.add_argument("--interval", type=int, default=20, help="poll interval in seconds")
    ap.add_argument("--once", action="store_true", help="check once and exit")
    a = ap.parse_args()

    src = STATE if STATE.exists() else OLD_STATE      # keep the same identity after moving folders
    state = json.loads(src.read_text()) if src.exists() else {}
    server = a.server or state.get("server")
    while not server:
        server = discover()
        if not server:
            print("No LANDeploy server found on the LAN, retrying in 30 s...")
            time.sleep(30)
    cli = Client(server, a.token)
    sweep_leftovers()                                 # tidy any leftovers from a previous run
    print(f"LANDeploy agent {VERSION} -> {server}")
    while True:
        try:
            r = cli.call("/api/agent/hello", {
                "id": state.get("id"), "hostname": socket.gethostname(), "version": VERSION,
                "os": f"{platform.system()} {platform.release()}", "user": getpass.getuser(), "macs": macs()})
            if r.get("id") != state.get("id") or state.get("server") != server:
                state.update(id=r["id"], server=server)
                STATE.parent.mkdir(parents=True, exist_ok=True)
                STATE.write_text(json.dumps(state))
            for job in cli.call(f"/api/agent/jobs?id={state['id']}").get("jobs", []):
                print("job:", job["name"])
                run_job(cli, job)
        except Exception as e:
            print("server unreachable:", e)
        if a.once:
            break
        time.sleep(a.interval)


if __name__ == "__main__":
    main()

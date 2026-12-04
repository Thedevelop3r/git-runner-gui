"""OS-specific operations. `PLATFORM` is the backend for the current OS.

Windows: runners run as Windows services (actions.runner.*) or via run.cmd;
         elevation via UAC; process stats via performance counters.
Linux:   runners run as systemd units (installed with svc.sh) or via run.sh;
         elevation via pkexec; process stats via /proc.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

IS_WIN = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


def ps_quote(s) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _extract_exe_path(pathname: str) -> str:
    raw = (pathname or "").strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        end = raw.find('"', 1)
        return raw[1:end] if end > 1 else raw.strip('"')
    m = re.match(r"^(.+?\.exe)(?:\s|$)", raw, re.I)
    return m.group(1) if m else raw.split()[0]


def is_reparse_or_symlink(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        st = os.lstat(p)
        return bool(getattr(st, "st_file_attributes", 0) & 0x0400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def stream_process(cmd: list[str], cwd: Path, log, secret: str = "", env: dict | None = None) -> int:
    """Run a command, streaming its output lines to log(); returns the exit code."""
    p = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env=env)
    for raw in p.stdout:
        line = raw.decode("utf-8", "replace").rstrip()
        if line:
            log(line.replace(secret, "***") if secret else line)
    return p.wait()


class BasePlatform:
    label = ""
    config_script = ""
    run_script = ""
    elevation_hint = ""

    # -- generic -------------------------------------------------------------
    def is_admin(self) -> bool:
        raise NotImplementedError

    def default_search_paths(self) -> list[str]:
        raise NotImplementedError

    def open_path(self, p) -> None:
        raise NotImplementedError

    def open_url(self, url: str) -> None:
        import urllib.parse
        import webbrowser
        parsed = urllib.parse.urlparse((url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Refusing to open unsafe URL: {url!r}")
        webbrowser.open(url)

    def notify(self, title: str, message: str) -> None:
        pass

    def run_elevated(self, script: str, timeout: int = 900) -> tuple[int, str]:
        raise NotImplementedError

    # -- runners -------------------------------------------------------------
    def system_info(self) -> dict:
        """{'services': [{name,state,startup,root,pid}], 'listeners': [{pid,ppid,root}], 'workers': [{pid,ppid}]}"""
        raise NotImplementedError

    def service_action(self, svc: str, action: str, root: Path) -> None:
        raise NotImplementedError

    def service_actions_batch(self, svcs: list[str], action: str) -> None:
        for svc in svcs:
            self.service_action(svc, action, Path())

    def startup_modes(self) -> list[tuple[str, str]]:
        raise NotImplementedError

    def set_startup(self, svc: str, mode: str) -> None:
        raise NotImplementedError

    def start_interactive(self, root: Path):
        raise NotImplementedError

    def stop_interactive(self, pids: list[int]) -> None:
        raise NotImplementedError

    def process_stats(self, listener_pids: list[int]) -> dict[int, tuple[float, int, int]]:
        """listener pid -> (cpu % of whole machine, memory bytes, process count) for its process tree."""
        return {}

    def runner_version(self, exe: Path) -> str:
        deps = exe.parent / "Runner.Listener.deps.json"
        try:
            m = re.search(r'"Runner\.Listener/(\d+\.\d+\.\d+)"', deps.read_text(encoding="utf-8", errors="replace"))
            return m.group(1) if m else ""
        except OSError:
            return ""

    def configure(self, root: Path, args: list[str], service: bool, log, secret: str) -> int:
        raise NotImplementedError

    def unconfigure(self, root: Path, token: str, service: bool, log) -> int:
        raise NotImplementedError

    def clean_dir_contents(self, path: Path) -> None:
        """Delete everything inside path (keep path itself); elevate if needed."""
        if is_reparse_or_symlink(path):
            raise RuntimeError(f"Refusing to clean symlink/reparse point: {path}")
        errors = []
        for child in list(path.iterdir()):
            try:
                if is_reparse_or_symlink(child):
                    try:
                        child.unlink()
                    except OSError:
                        os.rmdir(child)
                elif child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except OSError as e:
                errors.append(e)
        if errors:
            self._elevated_clean(path)

    def delete_files_older(self, path: Path, days: int, keep: set[Path]) -> tuple[int, int]:
        if is_reparse_or_symlink(path):
            raise RuntimeError(f"Refusing to traverse symlink/reparse point: {path}")
        keep_norm = {str(k.resolve()).lower() if IS_WIN else str(k.resolve()) for k in keep}
        cutoff = time.time() - days * 86400
        n = freed = 0
        denied = False
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            dirnames[:] = [d for d in dirnames if not is_reparse_or_symlink(Path(dirpath) / d)]
            for name in filenames:
                p = Path(dirpath) / name
                if is_reparse_or_symlink(p):
                    continue
                try:
                    key = str(p.resolve()).lower() if IS_WIN else str(p.resolve())
                    if key in keep_norm:
                        continue
                    st = p.lstat()
                    if st.st_mtime < cutoff:
                        p.unlink()
                        n += 1
                        freed += st.st_size
                except PermissionError:
                    denied = True
                except OSError:
                    pass
        if denied:
            en, ef = self._elevated_delete_older(path, days, keep)
            n += en
            freed += ef
        return n, freed

    def _elevated_clean(self, path: Path) -> None:
        raise NotImplementedError

    def _elevated_delete_older(self, path: Path, days: int, keep: set[Path]) -> tuple[int, int]:
        raise NotImplementedError


# ==============================================================================
# Windows
# ==============================================================================
class WindowsPlatform(BasePlatform):
    label = "Windows"
    config_script = "config.cmd"
    run_script = "run.cmd"
    elevation_hint = "not elevated — service actions will prompt UAC"

    def is_admin(self) -> bool:
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def default_search_paths(self) -> list[str]:
        return ["C:\\", "C:\\actions-runners", str(Path.home())]

    def open_path(self, p) -> None:
        os.startfile(str(p))

    def run_ps(self, script: str, timeout: int = 60) -> tuple[int, str, str]:
        script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=NO_WINDOW,
            )
            return r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            return 1, "", "PowerShell command timed out"
        except OSError as e:
            return 1, "", str(e)

    def run_elevated(self, script: str, timeout: int = 900) -> tuple[int, str]:
        if self.is_admin():
            code, out, err = self.run_ps(script, timeout)
            return code, (out + err).strip()
        tmpdir = Path(tempfile.mkdtemp(prefix="runnermgr_"))
        script_file = tmpdir / "run.ps1"
        outfile = tmpdir / "out.log"
        try:
            of = ps_quote(outfile)
            wrapped = (
                "$ErrorActionPreference='Continue'; $global:LASTEXITCODE=0; $ok=$true;\n"
                "try {\n"
                f"  & {{ {script} }} *>&1 | Out-File -FilePath {of} -Encoding utf8;\n"
                "  if (-not $? -and $LASTEXITCODE -eq 0) { $ok = $false }\n"
                "  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
                "  if (-not $ok) { exit 1 }\n"
                "  exit 0\n"
                "} catch {\n"
                f"  ($_ | Out-String) | Out-File -Append -FilePath {of} -Encoding utf8;\n"
                "  exit 1\n"
                "}\n"
            )
            script_file.write_text(wrapped, encoding="utf-8-sig")
            launcher = (
                "$ErrorActionPreference='Stop'; "
                "$p = Start-Process powershell -Verb RunAs -WindowStyle Hidden -Wait -PassThru "
                f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',{ps_quote(script_file)}; "
                "if (-not $p) { exit 1 }; exit $p.ExitCode"
            )
            code, out, err = self.run_ps(launcher, timeout)
            try:
                text = outfile.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                text = ""
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if code != 0 and not text.strip():
            text = (err or out).strip() or "Elevated command failed (UAC prompt cancelled?)"
        return code, text.strip()

    def _try_then_elevate(self, script: str) -> None:
        code, out, err = self.run_ps(script)
        if code == 0:
            return
        if self.is_admin():
            raise RuntimeError(err.strip() or out.strip())
        code, text = self.run_elevated(script)
        if code != 0:
            raise RuntimeError(text)

    def notify(self, title: str, message: str) -> None:
        def x(s):
            return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    .replace("'", "&apos;").replace('"', "&quot;"))
        xml = (f"<toast><visual><binding template='ToastGeneric'><text>{x(title)}</text>"
               f"<text>{x(message)}</text></binding></visual></toast>")
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null;"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null;"
            f"$d = New-Object Windows.Data.Xml.Dom.XmlDocument; $d.LoadXml({ps_quote(xml)});"
            "$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show("
            "[Windows.UI.Notifications.ToastNotification]::new($d))"
        )
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                         creationflags=NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    DISCOVERY_PS = r"""
$s = @(Get-CimInstance Win32_Service -Filter "Name LIKE 'actions.runner.%'" |
       Select-Object Name,State,StartMode,PathName,ProcessId)
$p = @(Get-CimInstance Win32_Process -Filter "Name='Runner.Listener.exe' OR Name='Runner.Worker.exe'" |
       Select-Object ProcessId,ParentProcessId,Name,ExecutablePath)
[pscustomobject]@{ services = $s; procs = $p } | ConvertTo-Json -Depth 4 -Compress
"""

    def system_info(self) -> dict:
        code, out, _ = self.run_ps(self.DISCOVERY_PS)
        try:
            data = json.loads(out.strip() or "{}")
        except ValueError:
            data = {}

        def as_list(v):
            return [] if v is None else (v if isinstance(v, list) else [v])

        services = []
        for s in as_list(data.get("services")):
            path = _extract_exe_path(s.get("PathName") or "")
            services.append({
                "name": s.get("Name", ""),
                "state": s.get("State", ""),
                "startup": {"Auto": "Automatic"}.get(s.get("StartMode", ""), s.get("StartMode", "")),
                "root": str(Path(path).parent.parent) if path else None,
                "pid": s.get("ProcessId") or None,
            })
        listeners, workers = [], []
        for p in as_list(data.get("procs")):
            exe = p.get("ExecutablePath") or ""
            item = {"pid": p["ProcessId"], "ppid": p.get("ParentProcessId"),
                    "root": str(Path(exe).parent.parent) if exe else None}
            (listeners if p.get("Name") == "Runner.Listener.exe" else workers).append(item)
        return {"services": services, "listeners": listeners, "workers": workers}

    def _service_ps_cmd(self, svc: str, action: str) -> str:
        return {
            "start": f"Start-Service -Name {ps_quote(svc)} -ErrorAction Stop",
            "stop": f"Stop-Service -Name {ps_quote(svc)} -Force -ErrorAction Stop",
            "restart": f"Restart-Service -Name {ps_quote(svc)} -Force -ErrorAction Stop",
        }[action]

    def service_action(self, svc: str, action: str, root: Path) -> None:
        self._try_then_elevate(self._service_ps_cmd(svc, action))

    def service_actions_batch(self, svcs: list[str], action: str) -> None:
        if not svcs:
            return
        script = "; ".join(self._service_ps_cmd(svc, action) for svc in svcs)
        self._try_then_elevate(script)

    def startup_modes(self) -> list[tuple[str, str]]:
        return [("Automatic (start at boot)", "Automatic"), ("Manual", "Manual"), ("Disabled", "Disabled")]

    def set_startup(self, svc: str, mode: str) -> None:
        if mode not in ("Automatic", "Manual", "Disabled"):
            raise ValueError(f"Unsupported startup mode: {mode!r}")
        self._try_then_elevate(f"Set-Service -Name {ps_quote(svc)} -StartupType {mode} -ErrorAction Stop")

    def start_interactive(self, root: Path):
        # Own console window so the runner survives if this app is closed.
        return subprocess.Popen(["cmd", "/c", str(root / "run.cmd")], cwd=str(root), creationflags=NEW_CONSOLE)

    def stop_interactive(self, pids: list[int]) -> None:
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)

    def process_stats(self, listener_pids: list[int]) -> dict[int, tuple[float, int, int]]:
        if not listener_pids:
            return {}
        code, out, _ = self.run_ps(
            "Get-CimInstance Win32_PerfFormattedData_PerfProc_Process | "
            "Select-Object IDProcess,CreatingProcessID,PercentProcessorTime,WorkingSetPrivate | "
            "ConvertTo-Json -Compress", timeout=30)
        try:
            rows = json.loads(out or "[]")
        except ValueError:
            return {}
        if isinstance(rows, dict):
            rows = [rows]
        by_pid, children = {}, {}
        for r in rows:
            pid = r.get("IDProcess")
            if not pid:
                continue
            by_pid[pid] = r
            children.setdefault(r.get("CreatingProcessID"), []).append(pid)
        ncpu = os.cpu_count() or 1
        res = {}
        for lp in listener_pids:
            stack, seen = [lp], set()
            while stack:
                p = stack.pop()
                if p in seen or p not in by_pid:
                    continue
                seen.add(p)
                stack.extend(children.get(p, []))
            cpu = sum(by_pid[p].get("PercentProcessorTime") or 0 for p in seen) / ncpu
            mem = sum(by_pid[p].get("WorkingSetPrivate") or 0 for p in seen)
            res[lp] = (min(cpu, 100.0), mem, len(seen))
        return res

    @staticmethod
    def _runner_cmd(root: Path, subcmd: str, args: list[str]) -> tuple[Path, list[str]]:
        """Prefer bin/Runner.Listener.exe directly to avoid cmd.exe batch parsing."""
        listener = root / "bin" / "Runner.Listener.exe"
        if listener.is_file():
            return listener, [subcmd, *args]
        for a in args:
            if any(c in a for c in "&|<>^%!\r\n"):
                raise ValueError(f"Unsupported character in argument for config.cmd: {a!r}")
        return root / "config.cmd", ([subcmd, *args] if subcmd == "remove" else args)

    def configure(self, root: Path, args: list[str], service: bool, log, secret: str) -> int:
        if service:
            args = args + ["--runasservice"]
        exe, full_args = self._runner_cmd(root, "configure", args)
        log(f"> {exe.name} " + " ".join("***" if a == secret else a for a in full_args))
        if service and not self.is_admin():
            log("Requesting elevation (UAC) to install the service...")
            script = (f"Set-Location {ps_quote(root)}; & {ps_quote(exe)} "
                      + " ".join(map(ps_quote, full_args)))
            code, text = self.run_elevated(script)
            for line in text.splitlines():
                log(line.replace(secret, "***"))
            return code
        return stream_process([str(exe), *full_args], root, log, secret)

    def unconfigure(self, root: Path, token: str, service: bool, log) -> int:
        exe, full_args = self._runner_cmd(root, "remove", ["--token", token])
        log(f"> {exe.name} remove --token ***")
        if service and not self.is_admin():
            log("Requesting elevation (UAC) to remove the service...")
            code, text = self.run_elevated(f"Set-Location {ps_quote(root)}; & {ps_quote(exe)} "
                                           + " ".join(map(ps_quote, full_args)))
            for line in text.splitlines():
                log(line.replace(token, "***"))
            return code
        return stream_process([str(exe), *full_args], root, log, token)

    def _elevated_clean(self, path: Path) -> None:
        qp = ps_quote(path)
        script = (
            f"$root = Get-Item -LiteralPath {qp} -Force; "
            "if ($root.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Refusing to clean reparse point' }; "
            f"Get-ChildItem -LiteralPath {qp} -Force | ForEach-Object {{ "
            "  if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { "
            "    if ($_.PSIsContainer) { [IO.Directory]::Delete($_.FullName) } else { [IO.File]::Delete($_.FullName) } "
            "  } else { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction Stop } "
            "}"
        )
        code, text = self.run_elevated(script)
        if code != 0:
            raise RuntimeError(text)

    def _elevated_delete_older(self, path: Path, days: int, keep: set[Path]) -> tuple[int, int]:
        qp = ps_quote(path)
        keep_arr = "@(" + ",".join(ps_quote(str(k.resolve()).lower()) for k in keep) + ")"
        script = (
            f"$root = Get-Item -LiteralPath {qp} -Force; "
            "if ($root.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Refusing to clean reparse point' }; "
            f"$keep = [Collections.Generic.HashSet[string]]::new([string[]]{keep_arr}); "
            f"$cut = (Get-Date).AddDays(-{int(days)}); $n = 0; $b = [int64]0; "
            f"Get-ChildItem -LiteralPath {qp} -File -Recurse -Force | ForEach-Object {{ "
            "  if (($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $keep.Contains($_.FullName.ToLower())) { return }; "
            "  if ($_.LastWriteTime -lt $cut) { "
            "    $sz = $_.Length; Remove-Item -LiteralPath $_.FullName -Force -ErrorAction Stop; $n++; $b += $sz "
            "  } "
            "}; Write-Output \"DELETED:$n:$b\""
        )
        code, text = self.run_elevated(script)
        if code != 0:
            raise RuntimeError(text)
        m = re.search(r"DELETED:(\d+):(\d+)", text)
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


# ==============================================================================
# Linux
# ==============================================================================
class LinuxPlatform(BasePlatform):
    label = "Linux"
    config_script = "config.sh"
    run_script = "run.sh"
    elevation_hint = "not root — service actions will ask for your password (pkexec)"

    def __init__(self):
        self._cpu_prev_ts: float = 0.0
        self._cpu_prev_ticks: dict[int, int] = {}
        self._tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        self._page = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096

    def is_admin(self) -> bool:
        return hasattr(os, "geteuid") and os.geteuid() == 0

    def default_search_paths(self) -> list[str]:
        return ["~", "~/runners", "/opt", "/srv"]

    def open_path(self, p) -> None:
        subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def notify(self, title: str, message: str) -> None:
        if shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", "GitHub Runner Manager", "-i", "github-runner-manager",
                              title, message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def run_elevated(self, script: str, timeout: int = 900) -> tuple[int, str]:
        if self.is_admin():
            cmd = ["sh", "-c", script]
        elif shutil.which("pkexec"):
            cmd = ["pkexec", "sh", "-c", script]
        else:
            return 1, "Root privileges needed and pkexec is not installed. Run this app with sudo, or install policykit-1."
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 1, "Timed out"
        out = (r.stdout + r.stderr).strip()
        if r.returncode in (126, 127) and cmd[0] == "pkexec" and not out:
            out = "Authentication was cancelled or not authorized."
        return r.returncode, out

    def _elevate_or_raise(self, script: str) -> str:
        code, text = self.run_elevated(script)
        if code != 0:
            raise RuntimeError(text or f"exit code {code}")
        return text

    # -- /proc helpers -------------------------------------------------------
    def _procs(self) -> dict[int, dict]:
        res = {}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat", "rb") as f:
                    raw = f.read().decode("utf-8", "replace")
                comm = raw[raw.find("(") + 1: raw.rfind(")")]
                fields = raw[raw.rfind(")") + 2:].split()
                res[int(d)] = {
                    "comm": comm, "state": fields[0], "ppid": int(fields[1]),
                    "ticks": int(fields[11]) + int(fields[12]) + int(fields[13]) + int(fields[14]),
                    "rss": int(fields[21]) * self._page,
                }
            except (OSError, IndexError, ValueError):
                pass
        return res

    @staticmethod
    def _exe_path(pid: int) -> str:
        """Absolute executable path: /proc/pid/exe if readable, else argv[0] resolved against the cwd."""
        try:
            return os.readlink(f"/proc/{pid}/exe")
        except OSError:
            pass
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd0 = f.read().split(b"\0")[0].decode("utf-8", "replace")
        except OSError:
            return ""
        if cmd0 and not cmd0.startswith("/"):
            try:
                cmd0 = os.path.normpath(os.path.join(os.readlink(f"/proc/{pid}/cwd"), cmd0))
            except OSError:
                return ""
        return cmd0

    def system_info(self) -> dict:
        procs = self._procs()
        listeners, workers = [], []
        for pid, p in procs.items():
            if p["comm"] in ("Runner.Listener", "Runner.Worker"):
                exe = self._exe_path(pid)
                root = str(Path(exe).parent.parent) if exe.startswith("/") and "/bin/" in exe else None
                item = {"pid": pid, "ppid": p["ppid"], "root": root}
                (listeners if p["comm"] == "Runner.Listener" else workers).append(item)
        return {
            "services": self._services(),
            "listeners": listeners,
            "workers": workers,
            "ppids": {pid: p["ppid"] for pid, p in procs.items()},
        }

    def _services(self) -> list[dict]:
        if not shutil.which("systemctl"):
            return []
        try:
            r = subprocess.run(["systemctl", "list-unit-files", "--no-legend", "--plain", "actions.runner.*"],
                               capture_output=True, text=True, timeout=15)
            names = [l.split()[0] for l in r.stdout.splitlines() if l.strip()]
            if not names:
                return []
            r = subprocess.run(["systemctl", "show", "-p", "Id", "-p", "ActiveState", "-p", "UnitFileState",
                                "-p", "MainPID", "-p", "ExecStart", *names],
                               capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return []
        out = []
        for block in r.stdout.strip().split("\n\n"):
            kv = dict(l.split("=", 1) for l in block.splitlines() if "=" in l)
            if not kv.get("Id"):
                continue
            m = re.search(r"path=([^;]+)", kv.get("ExecStart", ""))
            exec_path = m.group(1).strip() if m else ""
            state = {"active": "Running", "inactive": "Stopped", "failed": "Failed",
                     "activating": "Starting", "deactivating": "Stopping"}.get(kv.get("ActiveState", ""), kv.get("ActiveState", ""))
            startup = {"enabled": "Automatic", "disabled": "Manual", "masked": "Disabled"}.get(
                kv.get("UnitFileState", ""), kv.get("UnitFileState", ""))
            pid = int(kv.get("MainPID") or 0) or None
            out.append({"name": re.sub(r"\.service$", "", kv["Id"]), "state": state, "startup": startup,
                        "root": str(Path(exec_path).parent) if exec_path else None, "pid": pid})
        return out

    def service_action(self, svc: str, action: str, root: Path) -> None:
        self.service_actions_batch([svc], action)

    def service_actions_batch(self, svcs: list[str], action: str) -> None:
        if action not in ("start", "stop", "restart"):
            raise ValueError(f"Unsupported service action: {action!r}")
        if not svcs:
            return
        units = " ".join(shlex.quote(s if s.endswith(".service") else s + ".service") for s in svcs)
        self._elevate_or_raise(f"systemctl {action} -- {units}")

    def startup_modes(self) -> list[tuple[str, str]]:
        return [("Start at boot (enable)", "Automatic"), ("Don't start at boot (disable)", "Manual")]

    def set_startup(self, svc: str, mode: str) -> None:
        if mode not in ("Automatic", "Manual"):
            raise ValueError(f"Unsupported startup mode: {mode!r}")
        unit = shlex.quote(svc if svc.endswith(".service") else svc + ".service")
        self._elevate_or_raise(f"systemctl {'enable' if mode == 'Automatic' else 'disable'} -- {unit}")

    TERMINALS = [
        ("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]), ("konsole", ["-e"]),
        ("xfce4-terminal", ["-x"]), ("mate-terminal", ["-x"]), ("tilix", ["-e"]),
        ("kitty", []), ("alacritty", ["-e"]), ("xterm", ["-e"]),
    ]

    def start_interactive(self, root: Path):
        script = str(root / "run.sh")
        has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        for term, flag in self.TERMINALS if has_display else []:
            if shutil.which(term):
                p = subprocess.Popen([term, *flag, script], cwd=str(root), start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    if p.wait(timeout=1.5) != 0:  # terminal failed to open -> try the next option
                        continue
                except subprocess.TimeoutExpired:
                    pass
                return p
        # No usable terminal: run in the background, output to _diag/interactive-run.out
        (root / "_diag").mkdir(exist_ok=True)
        with open(root / "_diag" / "interactive-run.out", "ab") as log:
            return subprocess.Popen([script], cwd=str(root), start_new_session=True, stdout=log,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def _descendants(self, roots: list[int]) -> list[int]:
        procs = self._procs()
        children: dict[int, list[int]] = {}
        for pid, p in procs.items():
            children.setdefault(p["ppid"], []).append(pid)
        stack, seen = list(roots), []
        visited = set()
        while stack:
            p = stack.pop()
            if p in visited or p not in procs:
                continue
            visited.add(p)
            seen.append(p)
            stack.extend(children.get(p, []))
        return seen

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                raw = f.read().decode("utf-8", "replace")
            state = raw[raw.rfind(")") + 2:].split()[0]
            return state != "Z"
        except (OSError, IndexError):
            return False

    def stop_interactive(self, pids: list[int]) -> None:
        denied = []
        for pid in pids:
            try:
                os.kill(pid, signal.SIGINT)  # graceful runner shutdown
            except ProcessLookupError:
                pass
            except PermissionError:
                denied.append(pid)
        deadline = time.time() + 8
        alive = [p for p in pids if p not in denied]
        while alive and time.time() < deadline:
            time.sleep(0.3)
            alive = [p for p in alive if self._pid_alive(p)]
        if alive:
            for pid in reversed(self._descendants(alive)):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        if denied:
            pid_list = " ".join(str(int(p)) for p in denied)
            self._elevate_or_raise(
                f"kill -INT {pid_list} 2>/dev/null || true; "
                f"i=0; while [ $i -lt 25 ]; do "
                f"alive=''; for p in {pid_list}; do kill -0 $p 2>/dev/null && alive=\"$alive $p\"; done; "
                f"[ -z \"$alive\" ] && exit 0; sleep 0.3; i=$((i+1)); done; "
                f"kill -KILL {pid_list} 2>/dev/null || true"
            )

    def process_stats(self, listener_pids: list[int]) -> dict[int, tuple[float, int, int]]:
        if not listener_pids:
            return {}
        procs = self._procs()
        now = time.monotonic()
        dt = (now - self._cpu_prev_ts) if self._cpu_prev_ts > 0 else 0.0
        children: dict[int, list[int]] = {}
        for pid, p in procs.items():
            children.setdefault(p["ppid"], []).append(pid)
        ncpu = os.cpu_count() or 1
        res = {}
        for lp in listener_pids:
            stack, seen = [lp], set()
            while stack:
                p = stack.pop()
                if p in seen or p not in procs:
                    continue
                seen.add(p)
                stack.extend(children.get(p, []))
            mem = sum(procs[p]["rss"] for p in seen)
            cpu = 0.0
            if dt > 0:
                delta_ticks = 0
                for p in seen:
                    cur = procs[p]["ticks"]
                    prev = self._cpu_prev_ticks.get(p)
                    delta_ticks += max(0, cur - prev) if prev is not None else cur
                cpu = max(0.0, delta_ticks / self._tck / dt / ncpu * 100)
            res[lp] = (min(cpu, 100.0), mem, len(seen))
        self._cpu_prev_ts = now
        self._cpu_prev_ticks = {pid: p["ticks"] for pid, p in procs.items()}
        return res

    def configure(self, root: Path, args: list[str], service: bool, log, secret: str) -> int:
        if self.is_admin():
            log("Note: config.sh refuses to run as root; allowing it via RUNNER_ALLOW_RUNASROOT=1.")
        env = dict(os.environ, RUNNER_ALLOW_RUNASROOT="1") if self.is_admin() else None
        log("> ./config.sh " + " ".join("***" if a == secret else a for a in args))
        code = stream_process([str(root / "config.sh"), *args], root, log, secret, env=env)
        if code == 0 and service:
            user = os.environ.get("SUDO_USER") or getpass.getuser()
            log(f"Installing systemd service (runs as '{user}', asks for your password)...")
            out = self._elevate_or_raise(f"cd {shlex.quote(str(root))} && ./svc.sh install {shlex.quote(user)} "
                                         "&& ./svc.sh start")
            for line in out.splitlines():
                log(line)
        return code

    def unconfigure(self, root: Path, token: str, service: bool, log) -> int:
        if service:
            log("Stopping and uninstalling systemd service (asks for your password)...")
            out = self._elevate_or_raise(f"cd {shlex.quote(str(root))} && (./svc.sh stop || true) && ./svc.sh uninstall")
            for line in out.splitlines():
                log(line)
        log("> ./config.sh remove --token ***")
        env = dict(os.environ, RUNNER_ALLOW_RUNASROOT="1") if self.is_admin() else None
        return stream_process([str(root / "config.sh"), "remove", "--token", token], root, log, token, env=env)

    def _elevated_clean(self, path: Path) -> None:
        qp = shlex.quote(str(path))
        self._elevate_or_raise(f"[ ! -L {qp} ] && find {qp} -mindepth 1 -delete")

    def _elevated_delete_older(self, path: Path, days: int, keep: set[Path]) -> tuple[int, int]:
        qp = shlex.quote(str(path))
        excludes = " ".join(f"! -path {shlex.quote(str(k.resolve()))}" for k in keep)
        mins = max(1, int(days)) * 1440
        out = self._elevate_or_raise(
            f"[ ! -L {qp} ] && find {qp} -type f -mmin +{mins} {excludes} -printf '%s\\n' -delete"
        )
        sizes = [int(l) for l in out.splitlines() if l.strip().isdigit()]
        return len(sizes), sum(sizes)


PLATFORM: BasePlatform = WindowsPlatform() if IS_WIN else LinuxPlatform()

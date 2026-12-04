"""Core logic shared by all platforms: config, discovery, log tailing, job tracking,
job history, GitHub (gh CLI) helpers, runner download and icon generation."""
from __future__ import annotations

import calendar
import collections
import copy
import glob
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from rm_platform import IS_WIN, NO_WINDOW, PLATFORM

APP_NAME = "GitHub Runner Manager"
APP_VERSION = "1.1.0"
APP_DIR = Path(__file__).resolve().parent

if IS_WIN:
    CONFIG_PATH = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "GitHubRunnerManager" / "config.json"
    _LEGACY_WIN_CONFIG = APP_DIR / "runner_manager.json"
else:
    CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "github-runner-manager" / "config.json"
    _LEGACY_WIN_CONFIG = None

DEFAULT_CONFIG = {
    "search_paths": PLATFORM.default_search_paths(),
    "extra_runners": [],
    "refresh_seconds": 5,
    "notify": True,
    "github_refresh_seconds": 30,
}
DEBUG_KEYS = ("ACTIONS_RUNNER_DEBUG", "ACTIONS_STEP_DEBUG")
MAX_LOG_LINES = 20000

# ---- log parsing --------------------------------------------------------------
TS_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\dZ) (\w+)\s+([\w.]+)\] ?(.*)$")
STEP_RE = re.compile(r"Processing step: DisplayName='(.*)'\s*$")
STEP_RESULT_RE = re.compile(r"current step result '(\w+)'")
JOB_NAME_RE = re.compile(r'"jobDisplayName":\s*"((?:[^"\\]|\\.)*)"')
JOB_RESULT_RE = re.compile(r"Job result after all job steps finish: (\w+)")
RUNNING_JOB_RE = re.compile(r"Running job: (.+?)\s*$")
JOB_DONE_RE = re.compile(r"Job (.+?) completed with result: (\w+)")
RUNLOG_RE = re.compile(
    r"WRITE LINE.*?(?:Running job: (?P<run>.+?)\s*$|Job (?P<done>.+?) completed with result: (?P<res>\w+))", re.M
)
META_KEYS = ("repository", "workflow", "run_id", "run_number", "run_attempt", "ref_name", "event_name", "actor", "sha")
_META_KEY_RE = re.compile(r'"k":\s*"(' + "|".join(META_KEYS) + r')"')
_META_VAL_RE = re.compile(r'"v":\s*"((?:[^"\\]|\\.)*)"')
META_RE = re.compile(r'"k":\s*"(' + "|".join(META_KEYS) + r')",\s*"v":\s*"((?:[^"\\]|\\.)*)"')
_STEP_TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")


def _unescape_json_str(s: str) -> str:
    try:
        return json.loads(f'"{s}"')
    except ValueError:
        return s


# ==============================================================================
# Small helpers
# ==============================================================================
def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    src = CONFIG_PATH
    migrated = False
    if not src.exists() and _LEGACY_WIN_CONFIG and _LEGACY_WIN_CONFIG.is_file():
        src = _LEGACY_WIN_CONFIG
        migrated = True
    try:
        loaded = json.loads(src.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cfg.update(loaded)
    except (OSError, ValueError):
        migrated = False
    if migrated:
        save_config(cfg)
    return cfg


def save_config(cfg: dict) -> bool:
    tmp_path = None
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(CONFIG_PATH.parent),
            prefix=".config_", suffix=".tmp", delete=False,
        ) as f:
            tmp_path = f.name
            json.dump(cfg, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, CONFIG_PATH)
        return True
    except OSError:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False


def safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def read_tail(p: Path, nbytes: int) -> str:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def ts_to_dt(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%SZ")
    except ValueError:
        return None


def utcnow() -> datetime:
    """Naive UTC 'now' (log timestamps are naive UTC); avoids deprecated datetime.utcnow()."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def fmt_duration(a: datetime | None, b: datetime | None) -> str:
    if not a:
        return ""
    secs = max(int(((b or utcnow()) - a).total_seconds()), 0)
    if secs >= 3600:
        return f"{secs // 3600}h {secs % 3600 // 60:02d}m"
    return f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def fmt_bytes(n: float | None) -> str:
    if n is None:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def local_time(dt: datetime | None) -> str:
    """UTC naive datetime -> local 'YYYY-MM-DD HH:MM'."""
    if not dt:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(calendar.timegm(dt.timetuple())))


def dir_size(p: Path, stop: threading.Event | None = None) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(p, onerror=lambda e: None):
        if stop is not None and stop.is_set():
            break
        for f in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


_GH_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def parse_github_url(url: str) -> tuple[str, str | None] | None:
    """https://github.com/owner[/repo] -> (owner, repo|None)."""
    m = re.match(r"^https?://github\.com/([^/\s?#]+)(?:/([^/\s?#]+?))?(?:\.git)?/?$", (url or "").strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if owner in (".", "..") or not _GH_SEG_RE.match(owner):
        return None
    if repo is not None and (repo in (".", "..") or not _GH_SEG_RE.match(repo)):
        return None
    return (owner, repo)


def api_base(url: str) -> str | None:
    p = parse_github_url(url)
    if not p:
        return None
    return f"repos/{p[0]}/{p[1]}" if p[1] else f"orgs/{p[0]}"


def runners_page_url(url: str) -> str:
    p = parse_github_url(url)
    if p and p[1]:
        return f"https://github.com/{p[0]}/{p[1]}/settings/actions/runners"
    if p:
        return f"https://github.com/organizations/{p[0]}/settings/actions/runners"
    return ""


def _build_run_url(meta: dict[str, str]) -> str:
    repo, run_id = str(meta.get("repository") or ""), str(meta.get("run_id") or "")
    if repo and run_id.isdigit() and _REPO_RE.match(repo) and ".." not in repo.split("/"):
        return f"https://github.com/{repo}/actions/runs/{run_id}"
    return ""


def read_env_file(root: Path) -> list[str]:
    try:
        return (root / ".env").read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []


# ==============================================================================
# GitHub via gh CLI
# ==============================================================================
def gh_available() -> bool:
    return shutil.which("gh") is not None


def gh(args: list[str], stdin: str | None = None, timeout: int = 60) -> str:
    r = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"gh {' '.join(args[:3])} failed")
    return r.stdout


def gh_json(path: str, method: str = "GET", body: dict | None = None):
    if not path or path.startswith("-"):
        raise ValueError(f"Invalid GitHub API path: {path!r}")
    args = ["api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
    if body is not None:
        args += ["--input", "-"]
    out = gh(args, stdin=json.dumps(body) if body is not None else None)
    return json.loads(out) if out.strip() else None


def gh_token(url: str, kind: str) -> str:
    """kind = 'registration-token' or 'remove-token'."""
    if kind not in ("registration-token", "remove-token"):
        raise ValueError(f"Unsupported token kind: {kind!r}")
    base = api_base(url)
    if not base:
        raise RuntimeError("Only github.com repository/organization URLs are supported.")
    res = gh_json(f"{base}/actions/runners/{kind}", "POST") or {}
    if "token" not in res:
        raise RuntimeError("GitHub API did not return a token.")
    return res["token"]


def gh_runners(url: str) -> list[dict]:
    base = api_base(url)
    if not base:
        return []
    runners: list[dict] = []
    for page in range(1, 51):
        res = gh_json(f"{base}/actions/runners?per_page=100&page={page}") or {}
        batch = res.get("runners", [])
        runners.extend(batch)
        if len(batch) < 100:
            break
    return runners


def gh_runs(repo_url: str, limit: int = 30) -> list[dict]:
    p = parse_github_url(repo_url)
    if not p or not p[1]:
        return []
    res = gh_json(f"repos/{p[0]}/{p[1]}/actions/runs?per_page={int(limit)}") or {}
    return res.get("workflow_runs", [])


def gh_set_labels(url: str, runner_id: int, labels: list[str]) -> list[str]:
    base = api_base(url)
    if not base:
        raise RuntimeError("Only github.com repository/organization URLs are supported.")
    res = gh_json(f"{base}/actions/runners/{int(runner_id)}/labels", "PUT", {"labels": labels}) or {}
    return [l["name"] for l in res.get("labels", [])]


_cache_lock = threading.Lock()
_latest_cache: dict = {}


def latest_runner_version() -> str:
    with _cache_lock:
        if "v" in _latest_cache and time.time() - _latest_cache["t"] < 3600:
            return _latest_cache["v"]
    req = urllib.request.Request("https://api.github.com/repos/actions/runner/releases/latest",
                                 headers={"User-Agent": "runner-manager", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        v = json.load(r).get("tag_name", "").lstrip("v")
    with _cache_lock:
        _latest_cache.update(v=v, t=time.time())
    return v


def version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])


# ==============================================================================
# Runner discovery
# ==============================================================================
@dataclass
class RunnerInfo:
    root: Path
    name: str = "?"
    url: str = ""
    pool: str = ""
    agent_id: int | None = None
    service: str | None = None
    service_state: str = ""
    start_mode: str = ""
    listener_pid: int | None = None
    worker_pids: list[int] = field(default_factory=list)
    current_job: str = ""
    last_result: str = ""
    verbose: bool = False
    version: str = ""

    @property
    def key(self) -> str:
        return str(self.root).lower() if IS_WIN else str(self.root)

    @property
    def mode(self) -> str:
        m = f"Service ({self.start_mode})" if self.service else "Interactive"
        return m + (" · verbose" if self.verbose else "")

    @property
    def online(self) -> bool:
        if self.service:
            return self.service_state == "Running"
        return self.listener_pid is not None

    @property
    def status(self) -> str:
        if self.service and self.service_state != "Running":
            return self.service_state or "Stopped"
        if not self.online:
            return "Stopped"
        return "Busy" if self.worker_pids else "Idle"


def runner_log_state(root: Path) -> tuple[str, str]:
    """(job currently running or '', last job result) from the newest Runner_*.log."""
    files = sorted((root / "_diag").glob("Runner_*.log"), key=safe_mtime)
    if not files:
        return "", ""
    cur = last = ""
    for m in RUNLOG_RE.finditer(read_tail(files[-1], 512 * 1024)):
        if m.group("run"):
            cur = m.group("run")
        else:
            cur, last = "", m.group("res")
    return cur, last


def _norm(p: Path) -> str:
    try:
        p = p.resolve()
    except OSError:
        pass
    return str(p).lower() if IS_WIN else str(p)


_version_cache: dict[str, tuple[tuple[float, float], str]] = {}
_DEPS_VER_RE = re.compile(r'"Runner\.Listener/(\d+\.\d+\.\d+)"')
_LOG_VER_RE = re.compile(r"(?:Runner version|Version):\s*(\d+\.\d+\.\d+)")


def runner_version(root: Path) -> str:
    """Read runner version statically without executing untrusted binaries."""
    deps = root / "bin" / "Runner.Listener.deps.json"
    deps_mt = safe_mtime(deps)
    logs = sorted((root / "_diag").glob("Runner_*.log"), key=safe_mtime)
    log_file = logs[-1] if logs else None
    log_mt = safe_mtime(log_file) if log_file else 0.0
    sig = (deps_mt, log_mt)
    with _cache_lock:
        c = _version_cache.get(str(root))
        if c and c[0] == sig:
            return c[1]
    v = ""
    if deps_mt:
        try:
            m = _DEPS_VER_RE.search(deps.read_text(encoding="utf-8", errors="replace"))
            if m:
                v = m.group(1)
        except OSError:
            pass
    if not v and log_file and log_mt:
        try:
            with open(log_file, "rb") as f:
                head = f.read(8192).decode("utf-8", "replace")
            m = _LOG_VER_RE.search(head)
            if m:
                v = m.group(1)
        except OSError:
            pass
    with _cache_lock:
        _version_cache[str(root)] = (sig, v)
    return v


def expand_search_path(sp: str) -> list[Path]:
    sp = os.path.expandvars(os.path.expanduser(sp))
    if any(c in sp for c in "*?["):
        return [Path(p) for p in glob.glob(sp)]
    return [Path(sp)]


def discover(cfg: dict) -> list[RunnerInfo]:
    roots: dict[str, Path] = {}

    def add(p) -> None:
        try:
            p = Path(p)
            if (p / ".runner").is_file():
                roots.setdefault(_norm(p), p.resolve())
        except OSError:
            pass

    for sp in cfg.get("search_paths", []):
        for base in expand_search_path(sp):
            if not base.is_dir():
                continue
            add(base)
            try:
                for child in base.iterdir():
                    add(child)
            except OSError:
                pass
    for r in cfg.get("extra_runners", []):
        add(r)

    info_sys = PLATFORM.system_info()
    services = info_sys.get("services", [])
    listeners = info_sys.get("listeners", [])
    workers = info_sys.get("workers", [])
    ppids = info_sys.get("ppids", {})

    def is_descendant(pid: int, ancestor_pid: int) -> bool:
        cur, hops = pid, 0
        while cur and hops < 16:
            if cur == ancestor_pid:
                return True
            nxt = ppids.get(cur)
            if not nxt or nxt == cur:
                break
            cur = nxt
            hops += 1
        return False

    svc_by_root: dict[str, dict] = {}
    svc_by_name: dict[str, dict] = {}
    for s in services:
        svc_by_name[s["name"].lower()] = s
        if s.get("root"):
            add(s["root"])
            svc_by_root[_norm(Path(s["root"]))] = s

    result: list[RunnerInfo] = []
    for key, root in sorted(roots.items()):
        info = RunnerInfo(root=root)
        try:
            meta = json.loads((root / ".runner").read_text(encoding="utf-8-sig"))
            info.name = meta.get("agentName", "?")
            info.url = meta.get("gitHubUrl", "")
            info.pool = meta.get("poolName", "")
            info.agent_id = meta.get("agentId")
        except (OSError, ValueError):
            pass
        svc = svc_by_root.get(key)
        if svc is None:
            try:
                svc = svc_by_name.get((root / ".service").read_text(encoding="utf-8-sig").strip().lower())
            except OSError:
                pass
        if svc:
            info.service = svc["name"]
            info.service_state = svc.get("state", "")
            info.start_mode = svc.get("startup", "")
        for lp in listeners:
            if lp.get("root") and _norm(Path(lp["root"])) == key:
                info.listener_pid = lp["pid"]
            elif svc and svc.get("pid") and (lp.get("ppid") == svc["pid"] or is_descendant(lp["pid"], svc["pid"])):
                info.listener_pid = lp["pid"]
        if info.listener_pid:
            info.worker_pids = [w["pid"] for w in workers if w.get("ppid") == info.listener_pid]
        info.current_job, info.last_result = runner_log_state(root)
        info.verbose = any(l.strip().upper().startswith(DEBUG_KEYS[0] + "=TRUE") for l in read_env_file(root))
        info.version = runner_version(root)
        result.append(info)
    return result


# ==============================================================================
# Real-time log tailing
# ==============================================================================
class LogTailer(threading.Thread):
    """Follows the newest Runner_/Worker_ diag logs plus live step output (blocks/pages).
    With static_files, reads those files once (history view) and stops."""

    POLL = 0.4

    def __init__(self, root: Path, out: queue.Queue, gen: int, static_files: list[Path] | None = None):
        super().__init__(daemon=True)
        self.root, self.out, self.gen = root, out, gen
        self.static_files = static_files
        self.stop_evt = threading.Event()
        self.files: dict[Path, list] = {}  # path -> [offset, partial, src, skip_first_line, last_read_t]
        self.retired: set[Path] = set()
        self.seen_step = collections.deque(maxlen=4000)
        self.seen_step_set: set[int] = set()

    def stop(self) -> None:
        self.stop_evt.set()

    def emit(self, *a) -> None:
        self.out.put((self.gen, *a))

    @staticmethod
    def _src(p: Path) -> str:
        if p.name.startswith("Runner_"):
            return "R"
        if p.name.startswith("Worker_"):
            return "W"
        return "S"

    def _candidates(self) -> list[Path]:
        if self.static_files is not None:
            return list(self.static_files)
        diag = self.root / "_diag"
        res: list[Path] = []
        for pat in ("Runner_*.log", "Worker_*.log"):
            fs = sorted(diag.glob(pat), key=safe_mtime)
            if fs:
                res.append(fs[-1])
        for sub in ("pages", "blocks"):
            try:
                res.extend(sorted((x for x in (diag / sub).iterdir() if x.is_file()), key=safe_mtime))
            except OSError:
                pass
        return res

    def run(self) -> None:
        first = True
        while not self.stop_evt.is_set():
            try:
                cands = self._candidates()
                cand_set = set(cands)
                now = time.monotonic()
                for p in cands:
                    if p in self.files or p in self.retired:
                        continue
                    src = self._src(p)
                    try:
                        size = p.stat().st_size
                    except OSError:
                        continue
                    if first and self.static_files is None:
                        # Backfill: recent runner history, the whole current worker log
                        # (rebuilds job state); skip old historical step pages and start
                        # active ones at EOF.
                        if src == "S" and time.time() - safe_mtime(p) > 300:
                            self.retired.add(p)
                            continue
                        off = {"R": max(0, size - 96 * 1024), "W": 0}.get(src, size)
                    else:
                        off = 0
                    self.files[p] = [off, b"", src, off > 0, now]
                    self.emit("file", src, str(p), first)
                for p in list(self.files):
                    if not p.exists():
                        del self.files[p]
                        continue
                    self._read(p, flush_eof=(self.static_files is not None))
                    st = self.files[p]
                    if self.static_files is None:
                        if st[2] in ("R", "W") and p not in cand_set:
                            del self.files[p]
                            self.retired.add(p)
                        elif st[2] == "S" and (now - st[4]) > 120:
                            del self.files[p]
                            self.retired.add(p)
            except Exception as e:
                self.emit("lines", "!", [f"[tailer error] {e}"])
            if first:
                self.emit("backfill_done")
                first = False
                if self.static_files is not None:
                    return
            self.stop_evt.wait(self.POLL)

    def _emit_parts(self, st: list, parts: list[bytes]) -> None:
        lines = []
        for raw in parts:
            line = raw.decode("utf-8", "replace").rstrip("\r").lstrip("\ufeff")
            if not line:
                continue
            if st[2] == "S" and _STEP_TS_RE.match(line):
                h = hash(line)
                if h in self.seen_step_set:
                    continue
                if len(self.seen_step) == self.seen_step.maxlen:
                    self.seen_step_set.discard(self.seen_step[0])
                self.seen_step.append(h)
                self.seen_step_set.add(h)
            lines.append(line)
        if lines:
            self.emit("lines", st[2], lines)

    def _read(self, p: Path, flush_eof: bool = False) -> None:
        st = self.files[p]
        while True:
            try:
                size = p.stat().st_size
                if size < st[0]:
                    st[0], st[1] = 0, b""
                if size == st[0]:
                    if flush_eof and st[1]:
                        tail, st[1] = st[1], b""
                        self._emit_parts(st, [tail])
                    return
                with open(p, "rb") as f:
                    f.seek(st[0])
                    data = f.read(min(size - st[0], 4 * 1024 * 1024))
            except OSError:
                return
            st[0] += len(data)
            st[4] = time.monotonic()
            parts = (st[1] + data).split(b"\n")
            st[1] = parts.pop()
            if st[3]:
                if parts:
                    parts, st[3] = parts[1:], False
            self._emit_parts(st, parts)
            if st[0] >= size:
                if flush_eof and st[1]:
                    tail, st[1] = st[1], b""
                    self._emit_parts(st, [tail])
                return


class JobTracker:
    """Builds a live view of a job and its steps from worker log lines."""

    def __init__(self):
        self.reset()

    def reset(self, job: str = "") -> None:
        self.job = job
        self.result = ""
        self.steps: list[dict] = []
        self.started: datetime | None = None
        self.ended: datetime | None = None
        self.meta: dict[str, str] = {}
        self._pending_key: str | None = None
        self.changed = True

    @property
    def run_url(self) -> str:
        return _build_run_url(self.meta)

    def feed(self, src: str, line: str, live: bool) -> None:
        m = TS_RE.match(line)
        ts = ts_to_dt(m.group(1)) if m else None
        msg = m.group(4) if m else line
        if src == "R":
            if not live or "WRITE LINE" not in msg:
                return
            if rm := RUNNING_JOB_RE.search(msg):
                self.reset(rm.group(1))
                self.started = ts
            elif dm := JOB_DONE_RE.search(msg):
                if not self.result:
                    self._finish(dm.group(2), ts)
            return
        if src != "W":
            return
        if self.started is None and ts:
            self.started = ts
        if not m:
            if not self.job and (jm := JOB_NAME_RE.search(line)):
                self.job = _unescape_json_str(jm.group(1))
                self.changed = True
            elif len(self.meta) < len(META_KEYS):
                if mm := META_RE.search(line):
                    if mm.group(1) not in self.meta:
                        self.meta[mm.group(1)] = _unescape_json_str(mm.group(2))
                        self.changed = True
                    self._pending_key = None
                elif self._pending_key and (vm := _META_VAL_RE.search(line)):
                    if self._pending_key not in self.meta:
                        self.meta[self._pending_key] = _unescape_json_str(vm.group(1))
                        self.changed = True
                    self._pending_key = None
                else:
                    km = _META_KEY_RE.search(line)
                    self._pending_key = km.group(1) if km else None
            return
        if sm := STEP_RE.search(msg):
            for s in self.steps:
                if s["status"] == "Running":
                    s["status"], s["end"] = "Done", ts
            self.steps.append({"name": sm.group(1), "status": "Running", "start": ts, "end": None})
            self.changed = True
        elif (rm := STEP_RESULT_RE.search(msg)) and self.steps:
            s = self.steps[-1]
            s["status"], s["end"] = rm.group(1), ts
            self.changed = True
        elif jr := JOB_RESULT_RE.search(msg):
            self._finish(jr.group(1), ts)

    def _finish(self, result: str, ts) -> None:
        self.result = result
        self.ended = ts
        for s in self.steps:
            if s["status"] == "Running":
                s["status"], s["end"] = result, ts
        self.changed = True


def classify(src: str, line: str) -> str:
    if src == "!":
        return "err"
    if src == "S":
        if "##[error]" in line:
            return "err"
        if "##[warning]" in line:
            return "warn"
        if "##[group]" in line or "##[section]" in line:
            return "step"
        return "stepout"
    m = TS_RE.match(line)
    if not m:
        return "dim"
    level, msg = m.group(2), m.group(4)
    if level.startswith("ERR"):
        return "err"
    if level.startswith("WARN"):
        return "warn"
    if STEP_RE.search(msg) or STEP_RESULT_RE.search(msg):
        return "step"
    if "WRITE LINE" in msg or JOB_RESULT_RE.search(msg) or "Job ID" in msg:
        return "job"
    return "info"


# ==============================================================================
# Job history (parsed from Worker_*.log files)
# ==============================================================================
@dataclass
class JobRecord:
    path: Path
    runner: str
    job: str = ""
    start: datetime | None = None
    end: datetime | None = None
    result: str = ""
    steps: int = 0
    failed_steps: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def duration_s(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds()) if self.start and self.end else 0.0

    @property
    def run_url(self) -> str:
        return _build_run_url(self.meta)


_history_cache: dict[str, tuple[tuple, JobRecord]] = {}


def parse_worker_log(path: Path, runner: str, is_active: bool = False) -> JobRecord | None:
    try:
        st = path.stat()
    except OSError:
        return None
    sig = (st.st_size, st.st_mtime, is_active)
    with _cache_lock:
        c = _history_cache.get(str(path))
        if c and c[0] == sig:
            return c[1]
    rec = JobRecord(path=path, runner=runner)
    last_step: str | None = None
    pending_key: str | None = None
    last_ts: datetime | None = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.rstrip("\r\n")
                m = TS_RE.match(line)
                if m:
                    ts = ts_to_dt(m.group(1))
                    if ts:
                        if rec.start is None:
                            rec.start = ts
                        last_ts = ts
                    msg = m.group(4)
                    if "Processing step: DisplayName=" in msg:
                        if sm := STEP_RE.search(msg):
                            last_step = sm.group(1)
                            rec.steps += 1
                    elif "current step result '" in msg and last_step:
                        if (rm := STEP_RESULT_RE.search(msg)) and rm.group(1) == "Failed":
                            rec.failed_steps.append(last_step)
                    elif "Job result after all job steps finish:" in msg:
                        if jr := JOB_RESULT_RE.search(msg):
                            rec.result = jr.group(1)
                    pending_key = None
                else:
                    if not rec.job and '"jobDisplayName"' in line:
                        if jm := JOB_NAME_RE.search(line):
                            rec.job = _unescape_json_str(jm.group(1))
                    elif len(rec.meta) < len(META_KEYS):
                        if mm := META_RE.search(line):
                            rec.meta.setdefault(mm.group(1), _unescape_json_str(mm.group(2)))
                            pending_key = None
                        elif pending_key and (vm := _META_VAL_RE.search(line)):
                            rec.meta.setdefault(pending_key, _unescape_json_str(vm.group(1)))
                            pending_key = None
                        else:
                            km = _META_KEY_RE.search(line)
                            pending_key = km.group(1) if km else None
    except OSError:
        return None
    rec.end = last_ts or rec.start
    if not rec.result:
        if is_active or time.time() - st.st_mtime < 300:
            rec.result = "Running"
        elif rec.job:
            rec.result = "Abandoned"
        else:
            rec.result = "No job"
    with _cache_lock:
        _history_cache[str(path)] = (sig, rec)
    return rec


def load_history(runners: list[RunnerInfo]) -> list[JobRecord]:
    recs = []
    seen_paths: set[str] = set()
    for r in runners:
        worker_logs = sorted((r.root / "_diag").glob("Worker_*.log"), key=safe_mtime)
        active_log = worker_logs[-1] if (worker_logs and r.worker_pids) else None
        for p in worker_logs:
            seen_paths.add(str(p))
            rec = parse_worker_log(p, r.name, is_active=(p == active_log))
            if rec and rec.result != "No job":
                recs.append(rec)
    with _cache_lock:
        for stale in list(_history_cache):
            if stale not in seen_paths:
                del _history_cache[stale]
    recs.sort(key=lambda x: x.start or datetime.min, reverse=True)
    return recs


# ==============================================================================
# Runner package download
# ==============================================================================
def runner_arch() -> str:
    m = platform.machine().lower()
    if m in ("arm64", "aarch64"):
        return "arm64"
    if m.startswith("arm"):
        return "arm"
    return "x64"


def _is_within_dir(base: Path, target: Path) -> bool:
    try:
        base_r = str(base.resolve())
        target_r = str(target.resolve())
        return os.path.commonpath([base_r, target_r]) == base_r
    except (OSError, ValueError):
        return False


def _validate_download_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url or "")
    host = (parsed.hostname or "").lower()
    allowed = host == "github.com" or host.endswith(".github.com") or host.endswith(".githubusercontent.com")
    if parsed.scheme != "https" or not allowed:
        raise RuntimeError(f"Refusing to download runner from untrusted URL: {url}")


def _safe_extract_zip(archive: Path, dest: Path) -> None:
    dest_r = dest.resolve()
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            name = info.filename
            if name.startswith(("/", "\\")) or Path(name).is_absolute():
                raise RuntimeError(f"Unsafe absolute path in zip archive: {name}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise RuntimeError(f"Refusing symlink entry in zip archive: {name}")
            if not _is_within_dir(dest_r, dest_r / name):
                raise RuntimeError(f"Path traversal detected in zip archive: {name}")
        z.extractall(dest_r)


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    dest_r = dest.resolve()
    with tarfile.open(archive) as t:
        for m in t.getmembers():
            if m.isdev() or m.isfifo():
                raise RuntimeError(f"Refusing special file in tar archive: {m.name}")
            if m.name.startswith(("/", "\\")) or Path(m.name).is_absolute():
                raise RuntimeError(f"Unsafe absolute path in tar archive: {m.name}")
            target = dest_r / m.name
            if not _is_within_dir(dest_r, target):
                raise RuntimeError(f"Path traversal detected in tar archive: {m.name}")
            if m.issym():
                link_target = Path(m.linkname)
                resolved_link = link_target if link_target.is_absolute() else (target.parent / link_target)
                if not _is_within_dir(dest_r, resolved_link):
                    raise RuntimeError(f"Escaping symlink in tar archive: {m.name} -> {m.linkname}")
            elif m.islnk():
                link_target = Path(m.linkname)
                resolved_link = link_target if link_target.is_absolute() else (dest_r / link_target)
                if not _is_within_dir(dest_r, resolved_link):
                    raise RuntimeError(f"Escaping hardlink in tar archive: {m.name} -> {m.linkname}")
        if hasattr(tarfile, "tar_filter"):
            t.extractall(dest_r, filter="tar")
        else:
            t.extractall(dest_r)


def download_runner(dest: Path, log) -> None:
    osname = "win" if IS_WIN else ("osx" if platform.system() == "Darwin" else "linux")
    arch = runner_arch()
    ext = "zip" if IS_WIN else "tar.gz"
    log("Querying latest actions/runner release...")
    req = urllib.request.Request("https://api.github.com/repos/actions/runner/releases/latest",
                                 headers={"User-Agent": "runner-manager", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rel = json.load(r)
    pat = re.compile(rf"actions-runner-{osname}-{arch}-[\d.]+\.{re.escape(ext)}")
    asset = next((a for a in rel.get("assets", []) if pat.fullmatch(a["name"])), None)
    if not asset:
        raise RuntimeError(f"No {osname}-{arch} asset in release {rel.get('tag_name')}")
    sha = re.search(rf"<!-- BEGIN SHA {osname}-{arch} -->\s*([0-9a-f]{{64}})\s*<!-- END SHA {osname}-{arch} -->",
                    rel.get("body") or "", re.I)
    if not sha:
        raise RuntimeError(f"No published SHA-256 checksum for {osname}-{arch} in release {rel.get('tag_name')}")
    dl_url = asset["browser_download_url"]
    _validate_download_url(dl_url)
    archive = dest / asset["name"]
    log(f"Downloading {asset['name']} ({asset['size'] / 1e6:.1f} MB)...")
    try:
        h = hashlib.sha256()
        req = urllib.request.Request(dl_url, headers={"User-Agent": "runner-manager"})
        with urllib.request.urlopen(req, timeout=60) as r, open(archive, "wb") as f:
            total, done, last_pct = asset["size"], 0, -10
            while chunk := r.read(1024 * 256):
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                pct = int(done * 100 / total) if total else 0
                if pct >= last_pct + 10:
                    log(f"  {pct}%")
                    last_pct = pct
        if h.hexdigest().lower() != sha.group(1).lower():
            raise RuntimeError("SHA-256 checksum mismatch - download discarded")
        log("Checksum OK.")
        log("Extracting...")
        if ext == "zip":
            _safe_extract_zip(archive, dest)
        else:
            _safe_extract_tar(archive, dest)
    finally:
        archive.unlink(missing_ok=True)
    log("Runner package ready.")
    if not IS_WIN:
        log("Tip: if the runner fails to start, install its dependencies once with "
            f"'sudo {dest}/bin/installdependencies.sh'.")


# ==============================================================================
# Icon (generated, no image files needed)
# ==============================================================================
def icon_rgba(n: int) -> list[bytes]:
    """Top-down RGBA rows: dark disc, green ring and green 'play' arrow."""
    rows = []
    c = (n - 1) / 2
    r = n / 2
    ring = max(1.5, n / 16)
    for y in range(n):
        row = bytearray()
        for x in range(n):
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5
            if d > r:
                row += b"\0\0\0\0"
                continue
            a = max(0, min(255, int((r - d) * 255)))
            tx, ty = (x - n * 0.36) / (n * 0.36), (y - c) / (n * 0.30)
            green = (0 <= tx <= 1 and abs(ty) <= 1 - tx) or d > r - ring
            row += bytes((0x2e, 0xb8, 0x3a, a) if green else (0x1e, 0x24, 0x30, a))
        rows.append(bytes(row))
    return rows


def png_bytes(n: int) -> bytes:
    raw = b"".join(b"\0" + row for row in icon_rgba(n))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def write_ico(path: Path) -> None:
    sizes = [16, 24, 32, 48, 64, 256]
    imgs = []
    for n in sizes:
        px = bytearray()
        for row in reversed(icon_rgba(n)):  # BMP rows bottom-up, BGRA
            for i in range(0, len(row), 4):
                px += bytes((row[i + 2], row[i + 1], row[i], row[i + 3]))
        mask = b"\0" * (((n + 31) // 32) * 4 * n)
        hdr = struct.pack("<IiiHHIIiiII", 40, n, n * 2, 1, 32, 0, len(px) + len(mask), 0, 0, 0, 0)
        imgs.append(hdr + bytes(px) + mask)
    out = struct.pack("<HHH", 0, 1, len(sizes))
    off = 6 + 16 * len(sizes)
    for n, data in zip(sizes, imgs):
        out += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(data), off)
        off += len(data)
    Path(path).write_bytes(out + b"".join(imgs))

"""Unit tests for rm_core, sorting helpers, and deb packaging."""
from __future__ import annotations

import io
import json
import os
import queue
import sys
import tarfile
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rm_core as core  # noqa: E402
import runner_manager as ui  # noqa: E402
from packaging import build_deb  # noqa: E402


class TestGitHubUrls(unittest.TestCase):
    def test_valid_urls(self):
        self.assertEqual(core.parse_github_url("https://github.com/octocat/hello-world"), ("octocat", "hello-world"))
        self.assertEqual(core.parse_github_url("https://github.com/octocat/hello-world.git/"), ("octocat", "hello-world"))
        self.assertEqual(core.parse_github_url("https://github.com/my-org"), ("my-org", None))
        self.assertEqual(core.api_base("https://github.com/my-org"), "orgs/my-org")
        self.assertEqual(core.api_base("https://github.com/octocat/repo"), "repos/octocat/repo")
        self.assertEqual(
            core.runners_page_url("https://github.com/octocat/repo"),
            "https://github.com/octocat/repo/settings/actions/runners",
        )
        self.assertEqual(
            core.runners_page_url("https://github.com/my-org"),
            "https://github.com/organizations/my-org/settings/actions/runners",
        )

    def test_rejects_unsafe_or_malformed_urls(self):
        bad = [
            "",
            "file:///C:/Windows/System32/calc.exe",
            "javascript:alert(1)",
            "https://github.com/owner/..",
            "https://github.com/../etc",
            "https://github.com/owner/repo?per_page=1",
            "https://github.com/owner/repo#frag",
            "https://evil.example/owner/repo",
        ]
        for u in bad:
            self.assertIsNone(core.parse_github_url(u), f"Expected None for {u!r}")
            self.assertEqual(core.runners_page_url(u), "", f"Expected empty page url for {u!r}")

    def test_gh_json_rejects_flag_path(self):
        with self.assertRaises(ValueError):
            core.gh_json("--help")


class TestStaticVersion(unittest.TestCase):
    def test_reads_deps_json_without_executing_binary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "bin").mkdir()
            (root / "bin" / "Runner.Listener.deps.json").write_text(
                '{"targets": {".NETCoreApp,Version=v8.0": {"Runner.Listener/2.321.0": {}}}}',
                encoding="utf-8",
            )
            with mock.patch("subprocess.run", side_effect=AssertionError("must not execute binary")):
                self.assertEqual(core.runner_version(root), "2.321.0")

    def test_falls_back_to_runner_log_header(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "_diag").mkdir()
            (root / "_diag" / "Runner_20260101-000000-utc.log").write_text(
                "[2026-01-01 00:00:00Z INFO Runner] Version: 2.319.1\n",
                encoding="utf-8",
            )
            self.assertEqual(core.runner_version(root), "2.319.1")


class TestConfig(unittest.TestCase):
    def test_deep_copy_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            with mock.patch.object(core, "CONFIG_PATH", cfg_path), mock.patch.object(core, "_LEGACY_WIN_CONFIG", None):
                cfg = core.load_config()
                cfg["extra_runners"].append("/tmp/r1")
                self.assertEqual(core.DEFAULT_CONFIG["extra_runners"], [])
                self.assertTrue(core.save_config(cfg))
                reloaded = core.load_config()
                self.assertEqual(reloaded["extra_runners"], ["/tmp/r1"])

    def test_non_dict_json_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text("[1, 2, 3]", encoding="utf-8")
            with mock.patch.object(core, "CONFIG_PATH", cfg_path), mock.patch.object(core, "_LEGACY_WIN_CONFIG", None):
                cfg = core.load_config()
                self.assertIn("search_paths", cfg)


class TestArchiveSecurity(unittest.TestCase):
    def test_validate_download_url(self):
        core._validate_download_url("https://github.com/actions/runner/releases/download/v2.320.0/a.zip")
        core._validate_download_url("https://objects.githubusercontent.com/some/file.tar.gz")
        with self.assertRaises(RuntimeError):
            core._validate_download_url("http://github.com/actions/runner/a.zip")
        with self.assertRaises(RuntimeError):
            core._validate_download_url("https://evil.example/a.zip")

    def test_zip_slip_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "evil.zip"
            dest = Path(td) / "out"
            dest.mkdir()
            with zipfile.ZipFile(zpath, "w") as z:
                z.writestr("../escape.txt", "pwned")
            with self.assertRaises(RuntimeError):
                core._safe_extract_zip(zpath, dest)

    def test_tar_slip_and_escaping_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "out"
            dest.mkdir()

            tpath = Path(td) / "traversal.tar.gz"
            with tarfile.open(tpath, "w:gz") as t:
                ti = tarfile.TarInfo("../escape.txt")
                ti.size = 3
                t.addfile(ti, io.BytesIO(b"bad"))
            with self.assertRaises(RuntimeError):
                core._safe_extract_tar(tpath, dest)

            spath = Path(td) / "symlink.tar.gz"
            with tarfile.open(spath, "w:gz") as t:
                ti = tarfile.TarInfo("link")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "../../etc/passwd"
                t.addfile(ti)
            with self.assertRaises(RuntimeError):
                core._safe_extract_tar(spath, dest)

    def test_download_runner_fails_closed_without_checksum(self):
        fake_rel = {
            "tag_name": "v2.320.0",
            "body": "Release notes without checksum block",
            "assets": [{
                "name": f"actions-runner-{'win' if core.IS_WIN else 'linux'}-{core.runner_arch()}-2.320.0."
                        f"{'zip' if core.IS_WIN else 'tar.gz'}",
                "size": 10,
                "browser_download_url": "https://github.com/actions/runner/releases/download/v2.320.0/file",
            }],
        }
        cm = mock.MagicMock()
        cm.__enter__.return_value = io.BytesIO(json.dumps(fake_rel).encode())
        with tempfile.TemporaryDirectory() as td, mock.patch("urllib.request.urlopen", return_value=cm):
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                core.download_runner(Path(td), lambda _m: None)


class TestLogsAndHistory(unittest.TestCase):
    def test_job_tracker_reset_and_metadata(self):
        tr = core.JobTracker()
        tr.feed("W", '"k": "workflow"', True)
        tr.reset("build")
        self.assertIsNone(tr._pending_key)
        tr.feed("W", '  "k": "repository", "v": "octocat/demo"', True)
        tr.feed("W", '  "k": "run_id"', True)
        tr.feed("W", '  "v": "12345"', True)
        self.assertEqual(tr.run_url, "https://github.com/octocat/demo/actions/runs/12345")

        tr2 = core.JobTracker()
        tr2.meta = {"repository": "../evil", "run_id": "12345"}
        self.assertEqual(tr2.run_url, "")
        tr2.meta = {"repository": "octocat/demo", "run_id": "123?x=1"}
        self.assertEqual(tr2.run_url, "")

    def test_job_record_negative_duration_clamped(self):
        now = datetime(2026, 1, 1, 12, 0, 0)
        rec = core.JobRecord(path=Path("Worker_1.log"), runner="r", start=now, end=now - timedelta(seconds=30))
        self.assertEqual(rec.duration_s, 0.0)

    def test_parse_worker_log_streaming_and_active_flag(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "Worker_20260101-000000-utc.log"
            p.write_text(
                "[2026-01-01 00:00:01Z INFO Worker] start\n"
                '  "jobDisplayName": "Build \\"App\\""\n'
                '  "k": "workflow", "v": "CI"\n'
                "Processing step: DisplayName='Spoofed'\n"
                "[2026-01-01 00:00:02Z INFO StepsRunner] Processing step: DisplayName='Test'\n"
                "[2026-01-01 00:00:05Z INFO StepsRunner] current step result 'Failed'\n",
                encoding="utf-8",
            )
            os.utime(p, (1000, 1000))
            rec_active = core.parse_worker_log(p, "r1", is_active=True)
            assert rec_active is not None
            self.assertEqual(rec_active.job, 'Build "App"')
            self.assertEqual(rec_active.meta.get("workflow"), "CI")
            self.assertEqual(rec_active.steps, 1)
            self.assertEqual(rec_active.failed_steps, ["Test"])
            self.assertEqual(rec_active.result, "Running")

            rec_idle = core.parse_worker_log(p, "r1", is_active=False)
            assert rec_idle is not None
            self.assertEqual(rec_idle.result, "Abandoned")

    def test_log_tailer_flushes_eof_in_static_mode(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "Worker_1.log"
            p.write_bytes(b"[2026-01-01 00:00:01Z INFO Worker] line1\nlast line without newline")
            q: queue.Queue = queue.Queue()
            t = core.LogTailer(Path(td), q, gen=1, static_files=[p])
            t.start()
            t.join(timeout=5)
            lines = []
            while not q.empty():
                ev = q.get_nowait()
                if ev[1] == "lines":
                    lines.extend(ev[3])
            self.assertIn("last line without newline", lines)


class TestSortingAndPackaging(unittest.TestCase):
    def test_sort_key_sizes_durations_versions(self):
        self.assertLess(ui.sort_key("512 KB"), ui.sort_key("1.2 GB"))
        self.assertLess(ui.sort_key("45s"), ui.sort_key("2m 30s"))
        self.assertLess(ui.sort_key("2m 30s"), ui.sort_key("1h 05m"))
        self.assertLess(ui.sort_key("2.9.0"), ui.sort_key("2.10.0"))
        self.assertLess(ui.sort_key("5%"), ui.sort_key("25%"))

    def test_deb_lf_and_reproducible_epoch(self):
        files = build_deb.build_files()
        for name in ("runner_manager.py", "rm_core.py", "rm_platform.py"):
            data, _ = files[f"{build_deb.LIB}/{name}"]
            self.assertNotIn(b"\r\n", data)
        t1 = build_deb.tar_gz({"a.txt": (b"hello\n", 0o644)}, add_dirs=False, mtime=1700000000)
        t2 = build_deb.tar_gz({"a.txt": (b"hello\n", 0o644)}, add_dirs=False, mtime=1700000000)
        self.assertEqual(t1, t2)


if __name__ == "__main__":
    unittest.main()

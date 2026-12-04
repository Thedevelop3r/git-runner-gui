"""Unit tests for rm_platform helpers and cross-platform logic."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rm_platform as plat  # noqa: E402


class TestPlatformHelpers(unittest.TestCase):
    def test_ps_quote(self):
        self.assertEqual(plat.ps_quote("a'b"), "'a''b'")

    def test_extract_exe_path(self):
        self.assertEqual(
            plat._extract_exe_path('"C:\\Program Files\\runner\\bin\\RunnerService.exe" --arg 1'),
            "C:\\Program Files\\runner\\bin\\RunnerService.exe",
        )
        self.assertEqual(
            plat._extract_exe_path("C:\\actions runner\\bin\\RunnerService.exe --arg"),
            "C:\\actions runner\\bin\\RunnerService.exe",
        )
        self.assertEqual(plat._extract_exe_path(""), "")

    def test_open_url_blocks_unsafe_schemes(self):
        base = plat.BasePlatform()
        for bad in ("file:///C:/Windows/calc.exe", "javascript:alert(1)", "\\\\server\\share\\x.exe", ""):
            with self.assertRaises(ValueError):
                base.open_url(bad)
        with mock.patch("webbrowser.open") as m_open:
            base.open_url("https://github.com/octocat/repo")
            m_open.assert_called_once_with("https://github.com/octocat/repo")

    def test_validation_guards(self):
        win = plat.WindowsPlatform()
        with self.assertRaises(ValueError):
            win.set_startup("actions.runner.test", "Automatic; Start-Process calc")

        lin = plat.LinuxPlatform()
        with self.assertRaises(ValueError):
            lin.service_action("actions.runner.test", "start; id", Path("/tmp"))
        with self.assertRaises(ValueError):
            lin.set_startup("actions.runner.test", "Invalid")

    def test_linux_services_path_with_spaces(self):
        lin = plat.LinuxPlatform()
        list_out = mock.Mock(stdout="actions.runner.org-repo.myrunner.service enabled\n")
        show_out = mock.Mock(
            stdout=(
                "Id=actions.runner.org-repo.myrunner.service\n"
                "ActiveState=active\n"
                "UnitFileState=enabled\n"
                "MainPID=4242\n"
                "ExecStart={ path=/opt/my runners/r1/runsvc.sh ; argv[]=/opt/my runners/r1/runsvc.sh ; }\n"
            )
        )
        with mock.patch("shutil.which", return_value="/usr/bin/systemctl"), \
             mock.patch("subprocess.run", side_effect=[list_out, show_out]):
            svcs = lin._services()
        self.assertEqual(len(svcs), 1)
        self.assertEqual(svcs[0]["root"], str(Path("/opt/my runners/r1")))
        self.assertEqual(svcs[0]["state"], "Running")
        self.assertEqual(svcs[0]["startup"], "Automatic")

    def test_linux_process_stats_tracks_exited_children(self):
        lin = plat.LinuxPlatform()
        lin._tck = 100
        # Poll 1: listener (pid 10) + busy child (pid 20)
        p1 = {
            10: {"comm": "Runner.Listener", "state": "S", "ppid": 1, "ticks": 100, "rss": 1000},
            20: {"comm": "gcc", "state": "R", "ppid": 10, "ticks": 200, "rss": 2000},
        }
        # Poll 2 (1s later): child 20 exited and was reaped into parent 10's cutime/cstime (+300 ticks)
        p2 = {
            10: {"comm": "Runner.Listener", "state": "S", "ppid": 1, "ticks": 400, "rss": 1000},
        }
        with mock.patch.object(lin, "_procs", side_effect=[p1, p2]), \
             mock.patch("time.monotonic", side_effect=[100.0, 101.0]), \
             mock.patch("os.cpu_count", return_value=4):
            res1 = lin.process_stats([10])
            res2 = lin.process_stats([10])
        self.assertEqual(res1[10][0], 0.0)
        self.assertGreater(res2[10][0], 0.0)

    def test_delete_files_older_preserves_keep(self):
        base = plat.BasePlatform()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_keep = root / "Runner_keep.log"
            old_del = root / "Runner_old.log"
            old_keep.write_text("keep", encoding="utf-8")
            old_del.write_text("delete", encoding="utf-8")
            os.utime(old_keep, (1000, 1000))
            os.utime(old_del, (1000, 1000))
            n, freed = base.delete_files_older(root, days=1, keep={old_keep})
            self.assertEqual(n, 1)
            self.assertGreater(freed, 0)
            self.assertTrue(old_keep.exists())
            self.assertFalse(old_del.exists())


if __name__ == "__main__":
    unittest.main()

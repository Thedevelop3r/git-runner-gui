# GitHub Runner Manager

A desktop app for GitHub Actions self-hosted runners on **Windows and Linux**.
It is written in Python with Tkinter and needs no third-party packages.

## Install

### Windows (Start Menu)
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1            # Start Menu entry
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Desktop   # + desktop shortcut
powershell -ExecutionPolicy Bypass -File .\install.ps1 -RunAsAdmin # one UAC prompt at launch instead of per action
```
To uninstall, use **Settings → Apps → GitHub Runner Manager**, or run `uninstall.ps1`.

## Build - Linux 
```
#Build dist/github-runner-manager_<version>_all.deb using only the Python stdlib
#(works on Windows, macOS or Linux - no dpkg-deb needed).

python packaging/build_deb.py --maintainer "Name <email>"
```

### Ubuntu, Linux Mint, Debian, Pop!_OS, elementary… (.deb)
```bash
sudo apt install ./github-runner-manager_1.1.0_all.deb
```
apt installs the dependencies (`python3-tk`, plus `pkexec` for password prompts).
Open **GitHub Runner Manager** from the app menu, or run `github-runner-manager`.
To remove it: `sudo apt remove github-runner-manager`.

### Any other distro (Fedora, Arch, openSUSE…), per user, no root
```bash
sh install.sh        # adds the app-menu entry and ~/.local/bin/github-runner-manager
sh uninstall.sh
```

### Building the .deb
```bash
python3 packaging/build_deb.py      # -> dist/github-runner-manager_<version>_all.deb
```
Pure Python, so it runs on Windows too; `dpkg-deb` is not needed.

## Features

| Area | What it does |
|---|---|
| **Runners table** | Finds every runner: folders with a `.runner` file, Windows services `actions.runner.*`, and systemd units. For each one it shows mode, status (Idle/Busy/Stopped), its status on GitHub, the current job or last result, live **CPU / memory** of the runner and its job processes, and the **version** (with a note when an update is available). |
| **Start / Stop / Restart** | Works per runner or **Start all / Stop all**. Service runners go through the Windows service (UAC prompt) or systemd (`pkexec`). Interactive runners start `run.cmd` or `run.sh` in a terminal. |
| **Startup type** | Windows: Automatic / Manual / Disabled. Linux: start at boot or not. |
| **Register runner** | Downloads the latest runner (SHA-256 checked) and runs `config` unattended. Can install it as a service (on Linux via `svc.sh`). **Get via gh** fetches the token for you. |
| **Remove runner** | Unregisters the runner and uninstalls its service. The removal token comes from `gh` if available. |
| **Live job logs** | Follows `_diag` Runner/Worker logs and step output live. You can filter by source, level and text. A step tracker shows each step's status and duration, plus the workflow, branch and run number, and has an **Open run on GitHub** button. |
| **Job history** | Every job the runner has run, read from its logs: time, workflow, job, branch, event, run #, result, duration, failed step. Includes success rate, average duration and a bar chart of recent jobs. Double-click a job to replay its full log and steps. |
| **GitHub tab** (needs `gh`) | Lists the runners registered on GitHub (online/busy/labels) and recent workflow runs, with **cancel**, **re-run failed**, **re-run all** and **open in browser**. |
| **Edit labels** (needs `gh`) | Changes the runner's custom labels on GitHub. |
| **Disk & cleanup** | Shows the size of `_work` and `_diag`. Can clean the work folder (when the runner is idle) and delete diag logs older than N days. |
| **Notifications** | Desktop notifications when a job starts or finishes, or when a runner goes offline. |
| **Debug logging** | Turns on runner verbose mode via `.env`, or the repository's `ACTIONS_STEP_DEBUG` / `ACTIONS_RUNNER_DEBUG` variables via `gh`. |

Keyboard: **F5** refreshes, **Ctrl+F** filters the log, **Ctrl+L** clears the log, **Esc** clears the filter.

Settings are saved in `%APPDATA%\GitHubRunnerManager\config.json` on Windows, and in
`~/.config/github-runner-manager/config.json` on Linux.

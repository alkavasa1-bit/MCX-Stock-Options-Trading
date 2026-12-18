#!/usr/bin/env bash
# Launches daemon.py in a fully detached POSIX session (setsid) so closing Terminal never kills it.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CORE_DIR="${TITANIUM_CORE_DIR:-/Users/raj/Desktop/Intraday Automated Trading}"
DATA_DIR="${TITANIUM_DATA_DIR:-${HOME}/titanium_data/mcx}"
LOG_DIR="${HOME}/Library/Logs/mcx-desk"
mkdir -p -m 0700 "${LOG_DIR}"
LOG_FILE="${LOG_DIR}/mcx_daemon.log"

if [ -x "${PROJECT_DIR}/.venv/bin/python" ]; then
  PYTHON_BIN="${PROJECT_DIR}/.venv/bin/python"
else
  PYTHON_BIN="${CORE_DIR}/.venv/bin/python"
fi

# If the LaunchAgent is already installed and loaded, kickstart it cleanly
if launchctl print "gui/$(id -u)/com.titanium.mcx.paper" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/com.titanium.mcx.paper"
  echo "Kickstarted LaunchAgent com.titanium.mcx.paper — Dashboard: http://127.0.0.1:8501"
  exit 0
fi

"${PYTHON_BIN}" - "${PROJECT_DIR}" "${PYTHON_BIN}" "${LOG_FILE}" "${CORE_DIR}" "${DATA_DIR}" <<'PY'
import fcntl, os, subprocess, sys, time

project_dir, py_bin, log_file, core_dir, data_dir = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
data_dir = os.path.expanduser(data_dir)
os.makedirs(data_dir, exist_ok=True)
lock_path = os.environ.get("TITANIUM_LOCK_FILE", "").strip() or os.path.join(data_dir, ".daemon.lock")
os.makedirs(os.path.dirname(lock_path), exist_ok=True)

if os.path.exists(lock_path):
    try:
        fh = open(lock_path, "r+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()
    except BlockingIOError:
        print("Paper desk is ALREADY running (singleton lock held). UI: http://127.0.0.1:8501")
        sys.exit(0)

env = os.environ.copy()
env["EXPANSION_EXECUTION_MODE"] = "PAPER"
env["TITANIUM_ENV_FILE"] = os.environ.get("TITANIUM_ENV_FILE", os.path.join(core_dir, ".env"))
env["TITANIUM_DATA_DIR"] = data_dir
env["PYTHONDONTWRITEBYTECODE"] = "1"

with open(log_file, "ab") as lf:
    proc = subprocess.Popen(
        [py_bin, os.path.join(project_dir, "daemon.py")],
        cwd=project_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=lf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )

if os.path.exists("/usr/bin/caffeinate"):
    subprocess.Popen(
        ["/usr/bin/caffeinate", "-i", "-s", "-w", str(proc.pid)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

time.sleep(2.0)
if proc.poll() is not None:
    print(f"ERROR: daemon exited immediately (code {proc.returncode}). Check {log_file}")
    sys.exit(1)

print(f"STARTED detached daemon (PID {proc.pid}) — safe to close Terminal!")
print("Dashboard: http://127.0.0.1:8501")
print(f"Logs:      {log_file}")
PY

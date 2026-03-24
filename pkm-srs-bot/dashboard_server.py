"""
Lightweight dashboard API server for the PKM-SRS Bot.
Uses only Python stdlib — zero external dependencies.
Runs on localhost:8500, serves status/start/stop endpoints.
"""

import http.server
import json
import os
import re
import subprocess
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from datetime import datetime

PORT = 8500
PROJECT_DIR = Path(__file__).resolve().parent
MAIN_PY = PROJECT_DIR / "main.py"
CONFIG_JSON = PROJECT_DIR / "config.json"
ENV_FILE = PROJECT_DIR / ".env"
BOT_LOG = PROJECT_DIR / "logs" / "bot.log"
START_HIDDEN_VBS = PROJECT_DIR / "start_hidden.vbs"
PYTHON_EXE = r"C:\Python314\python.exe"

# Non-secret env vars we're allowed to expose
SAFE_ENV_KEYS = {
    "OBSIDIAN_VAULT_PATH",
    "GOOGLE_SHEET_ID",
    "MAX_TOPICS_PER_DAY",
    "CHECKIN_TIME",
    "FUZZY_MATCH_THRESHOLD",
}


def get_bot_pid() -> int | None:
    """Find the PID of python.exe running main.py."""
    try:
        result = subprocess.run(
            ["wmic", "process", "where",
             "name='python.exe'", "get", "processid,commandline"],
            capture_output=True, text=True, timeout=5,
        )
        for line in result.stdout.splitlines():
            if ("main.py" in line or "run_path" in line) and "dashboard_server" not in line:
                # Extract PID — last number on the line
                parts = line.strip().split()
                if parts:
                    try:
                        return int(parts[-1])
                    except ValueError:
                        continue
    except Exception:
        pass
    return None


def read_config() -> dict:
    """Read runtime config from config.json."""
    try:
        with open(CONFIG_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def read_env_safe() -> dict:
    """Read non-secret values from .env file."""
    env = {}
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key in SAFE_ENV_KEYS:
                    env[key] = value
    except Exception:
        pass
    return env


def read_recent_logs(max_lines: int = 20) -> list[str]:
    """Read recent meaningful log lines (skip getUpdates polling spam)."""
    try:
        with open(BOT_LOG, "r", encoding="utf-8") as f:
            all_lines = f.readlines()

        # Filter out boring polling lines
        skip_patterns = [
            "/getUpdates",
            "/getMe",
            "/deleteWebhook",
        ]
        meaningful = []
        for line in all_lines:
            line = line.rstrip()
            if not line:
                continue
            if any(p in line for p in skip_patterns):
                continue
            meaningful.append(line)

        return meaningful[-max_lines:]
    except Exception:
        return []


def get_last_activity() -> str | None:
    """Get the timestamp of the last non-polling log entry."""
    logs = read_recent_logs(1)
    if logs:
        match = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", logs[-1])
        if match:
            return match.group(1)
    return None


def get_last_telegram_poll() -> str | None:
    """Get timestamp of last successful Telegram poll."""
    try:
        with open(BOT_LOG, "r", encoding="utf-8") as f:
            all_lines = f.readlines()
        for line in reversed(all_lines):
            if "/getUpdates" in line and "200 OK" in line:
                match = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                if match:
                    return match.group(1)
        return None
    except Exception:
        return None


def check_vault_accessible(path: str) -> bool:
    """Check if the Obsidian vault path exists and is accessible."""
    try:
        return os.path.isdir(path)
    except Exception:
        return False


def build_status_response() -> dict:
    """Build the full status response."""
    pid = get_bot_pid()
    config = read_config()
    env = read_env_safe()
    logs = read_recent_logs(20)
    last_poll = get_last_telegram_poll()
    vault_path = env.get("OBSIDIAN_VAULT_PATH", "")

    return {
        "running": pid is not None,
        "pid": pid,
        "config": {
            "active_model": config.get("active_model", "unknown"),
            "max_topics_per_day": config.get("max_topics_per_day", 3),
        },
        "env": {
            "obsidian_vault_path": vault_path,
            "vault_accessible": check_vault_accessible(vault_path),
            "google_sheet_id": env.get("GOOGLE_SHEET_ID", ""),
            "checkin_time": env.get("CHECKIN_TIME", "22:00"),
            "fuzzy_match_threshold": env.get("FUZZY_MATCH_THRESHOLD", "70"),
        },
        "last_telegram_poll": last_poll,
        "last_activity": get_last_activity(),
        "logs": logs,
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def start_bot() -> dict:
    """Start the bot as a hidden background process."""
    pid = get_bot_pid()
    if pid:
        return {"success": False, "message": f"Bot is already running (PID {pid})"}

    err_log = PROJECT_DIR / "logs" / "bot_start_err.log"
    try:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE

        # Use local deps/ for packages (user site-packages inaccessible from hidden processes)
        env = os.environ.copy()
        deps_dir = str(PROJECT_DIR / "deps")
        env["PYTHONPATH"] = deps_dir + os.pathsep + env.get("PYTHONPATH", "")

        with open(err_log, "w", encoding="utf-8") as ef:
            proc = subprocess.Popen(
                [PYTHON_EXE, str(MAIN_PY)],
                cwd=str(PROJECT_DIR),
                env=env,
                startupinfo=startupinfo,
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=ef,
            )

        # Wait and check if it's alive
        time.sleep(3)
        exit_code = proc.poll()

        if exit_code is not None:
            # Process already exited — read the error log
            try:
                err_text = err_log.read_text(encoding="utf-8").strip()[-500:]
            except Exception:
                err_text = "Could not read error log"
            return {"success": False, "message": f"Bot exited (code {exit_code}): {err_text}"}

        new_pid = get_bot_pid()
        if new_pid:
            return {"success": True, "message": f"Bot started (PID {new_pid})", "pid": new_pid}
        else:
            return {"success": True, "message": f"Bot started (PID {proc.pid})", "pid": proc.pid}

    except Exception as e:
        return {"success": False, "message": f"Failed to start bot: {e}"}


def stop_bot() -> dict:
    """Stop the bot process."""
    pid = get_bot_pid()
    if not pid:
        return {"success": False, "message": "Bot is not running"}

    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True, text=True, timeout=5,
        )

        # Verify it stopped
        time.sleep(1)
        check_pid = get_bot_pid()
        if check_pid is None:
            return {"success": True, "message": f"Bot stopped (was PID {pid})"}
        else:
            return {"success": False, "message": f"Kill sent but process {check_pid} still running"}

    except Exception as e:
        return {"success": False, "message": f"Failed to stop bot: {e}"}


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    """Handle API requests for the dashboard."""

    def _set_headers(self, status=200, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _send_json(self, data, status=200):
        self._set_headers(status)
        self.wfile.write(json.dumps(data).encode("utf-8"))

    def do_OPTIONS(self):
        self._set_headers(204)

    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/api/status":
            self._send_json(build_status_response())

        elif path == "/":
            # Serve the dashboard HTML
            html_path = PROJECT_DIR / "dashboard.html"
            if html_path.exists():
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html_path.read_bytes())
            else:
                self._send_json({"error": "dashboard.html not found"}, 404)
        else:
            self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path

        if path == "/api/start":
            self._send_json(start_bot())

        elif path == "/api/stop":
            self._send_json(stop_bot())

        elif path == "/api/shutdown":
            # Stop bot first if running, then kill the dashboard server
            stop_bot()
            self._send_json({"success": True, "message": "Shutting down"})
            import threading
            threading.Thread(target=lambda: (time.sleep(0.5), os._exit(0))).start()

        else:
            self._send_json({"error": "Not found"}, 404)

    def log_message(self, format, *args):
        """Suppress default request logging (too noisy with auto-refresh)."""
        pass


def main():
    print(f"PKM-SRS Dashboard Server starting on http://localhost:{PORT}")
    print(f"Project directory: {PROJECT_DIR}")
    print("Press Ctrl+C to stop.\n")

    server = http.server.HTTPServer(("127.0.0.1", PORT), DashboardHandler)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard server.")
        server.shutdown()


if __name__ == "__main__":
    main()

"""Expose Hermes scheduled job health and ticker heartbeat as Prometheus metrics."""
from __future__ import annotations

import json
import os
import signal
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA_DIR = Path(os.environ.get("HERMES_DATA_DIR", "/opt/data"))
CRON_DIR = Path(os.environ.get("HERMES_CRON_DIR", str(DATA_DIR / "cron")))
PORT = int(os.environ.get("METRICS_PORT", "9121"))


def escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def parse_iso_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def iter_cron_stores() -> list[tuple[str, Path]]:
    stores: list[tuple[str, Path]] = [("default", CRON_DIR / "jobs.json")]
    profiles_dir = DATA_DIR / "profiles"
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir()):
            jobs_path = entry / "cron" / "jobs.json"
            if entry.is_dir() and jobs_path.is_file():
                stores.append((entry.name, jobs_path))
    return stores


def render_metrics() -> str:
    now = time.time()
    lines = [
        "# HELP hermes_cron_jobs_loaded Whether jobs.json could be read and parsed.",
        "# TYPE hermes_cron_jobs_loaded gauge",
    ]

    profile_jobs: list[tuple[str, dict]] = []
    loaded = 1
    for profile, jobs_file in iter_cron_stores():
        try:
            raw = json.loads(jobs_file.read_text(encoding="utf-8"))
            jobs = raw.get("jobs", raw) if isinstance(raw, dict) else raw
            if isinstance(jobs, list):
                for job in jobs:
                    if isinstance(job, dict):
                        profile_jobs.append((profile, job))
            else:
                loaded = 0
        except OSError:
            if profile == "default":
                loaded = 0
        except ValueError:
            loaded = 0

    lines.append(f"hermes_cron_jobs_loaded {loaded}")

    hb_file = CRON_DIR / "ticker_heartbeat"
    try:
        # Format is "<unix_timestamp> <pid>".
        hb = float(hb_file.read_text(encoding="utf-8").split()[0])
        lines.extend([
            "# HELP hermes_cron_ticker_heartbeat_timestamp_seconds Unix time of the last cron ticker heartbeat.",
            "# TYPE hermes_cron_ticker_heartbeat_timestamp_seconds gauge",
            f"hermes_cron_ticker_heartbeat_timestamp_seconds {hb:.3f}",
        ])
    except (OSError, ValueError, IndexError):
        pass

    metric_specs = [
        ("hermes_cron_enabled", "Whether the scheduled job is enabled."),
        ("hermes_cron_paused", "Whether the scheduled job is paused."),
        ("hermes_cron_completed", "Whether a one-shot job has finished."),
        ("hermes_cron_last_status_ok", "1 if the last run succeeded, 0 if it failed."),
        ("hermes_cron_last_run_timestamp_seconds", "Unix time of the job's last run."),
        ("hermes_cron_delivery_failed", "1 if delivering the last job output failed."),
        ("hermes_cron_failure_streak", "Consecutive failed runs for this job."),
        ("hermes_cron_overdue_seconds", "Seconds past next_run_at for an enabled, unpaused job."),
    ]
    buckets: dict[str, list[str]] = {name: [] for name, _ in metric_specs}

    for profile, job in profile_jobs:
        prof = escape_label(profile)
        job_id = escape_label(str(job.get("id") or "unknown"))
        job_name = escape_label(str(job.get("name") or job_id))
        labels = f'profile="{prof}",id="{job_id}",name="{job_name}"'

        enabled = bool(job.get("enabled", False))
        paused = bool(job.get("paused_at")) or job.get("state") == "paused"
        completed = job.get("state") == "completed"
        last_status = job.get("last_status")
        last_run = parse_iso_timestamp(job.get("last_run_at"))
        next_run = parse_iso_timestamp(job.get("next_run_at"))
        delivery_failed = bool(job.get("last_delivery_error"))
        streak = int(job.get("failure_streak") or 0)
        overdue = max(0.0, now - next_run) if (enabled and not paused and next_run is not None) else 0.0

        buckets["hermes_cron_enabled"].append(f"hermes_cron_enabled{{{labels}}} {int(enabled)}")
        buckets["hermes_cron_paused"].append(f"hermes_cron_paused{{{labels}}} {int(paused)}")
        buckets["hermes_cron_completed"].append(f"hermes_cron_completed{{{labels}}} {int(completed)}")
        if last_status is not None:
            ok = 1 if str(last_status).lower() == "ok" else 0
            buckets["hermes_cron_last_status_ok"].append(f"hermes_cron_last_status_ok{{{labels}}} {ok}")
        if last_run is not None:
            buckets["hermes_cron_last_run_timestamp_seconds"].append(
                f"hermes_cron_last_run_timestamp_seconds{{{labels}}} {last_run:.3f}"
            )
        buckets["hermes_cron_delivery_failed"].append(
            f"hermes_cron_delivery_failed{{{labels}}} {int(delivery_failed)}"
        )
        buckets["hermes_cron_failure_streak"].append(f"hermes_cron_failure_streak{{{labels}}} {streak}")
        buckets["hermes_cron_overdue_seconds"].append(f"hermes_cron_overdue_seconds{{{labels}}} {overdue:.1f}")

    for name, help_text in metric_specs:
        if buckets[name]:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} gauge")
            lines.extend(buckets[name])

    return "\n".join(lines) + "\n"


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/metrics":
            body = render_metrics().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    # As PID 1, Linux ignores SIGTERM unless a handler is registered.
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: os._exit(0))
    server = ThreadingHTTPServer(("0.0.0.0", PORT), MetricsHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()

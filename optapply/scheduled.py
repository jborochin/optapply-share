"""What a Task Scheduler task runs: `pythonw -m optapply.scheduled hunt|scout|apply`.

pythonw has no console, so output goes to the same log files the app's Run now writes to.
"""
import sys
from datetime import datetime

from optapply import paths
from optapply.schedule import KINDS


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    kind = argv[0] if argv else ""
    if kind not in KINDS:
        return 2
    spec = KINDS[kind]
    log_path = paths.DATA / "logs" / spec["log"]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    saved = sys.stdout, sys.stderr
    with open(log_path, "a", encoding="utf-8", buffering=1) as log:
        sys.stdout = sys.stderr = log
        try:
            print(f"--- scheduled {spec['label'].lower()} · {datetime.now():%Y-%m-%d %H:%M}")
            from optapply.cli import app

            rc = app(args=[*spec["args"], "--notify-done"], standalone_mode=False)
            return rc if isinstance(rc, int) else 0  # click hands back typer.Exit's code here instead of raising
        except SystemExit as e:
            return int(e.code or 0)
        except Exception as e:  # noqa: BLE001 - the command records its own outcome; this is a last resort
            print(f"error: {type(e).__name__}: {e}")
            return 1
        finally:
            sys.stdout, sys.stderr = saved


if __name__ == "__main__":
    raise SystemExit(main())

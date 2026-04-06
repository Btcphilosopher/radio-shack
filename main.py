"""
Radio-Shack :: main.py
=======================
Entry point — parses CLI arguments and launches the platform.

Usage:
    python main.py                    # launch GUI (default)
    python main.py --headless         # headless broadcast (no GUI)
    python main.py --config path.yaml # custom config file
    python main.py --scan-dir /music  # scan a directory and build a playlist
    python main.py --demo             # run in demo mode (silence + mock data)
    python main.py --test             # run unit tests

Environment overrides (double-underscore for nesting):
    RS_STREAMING__HTTP_PORT=9000
    RS_AUDIO_PROCESSING__CODEC=mp3
    RS_MICROPAYMENTS__ENABLED=true
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from utils import configure_logging, get_logger, load_config, scan_audio_files

logger = get_logger(__name__)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="radio-shack",
        description="Radio-Shack — Internet Radio Broadcasting Platform",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--config", default="config/settings.yaml",
        help="Path to YAML or JSON config file (default: config/settings.yaml)"
    )
    p.add_argument(
        "--headless", action="store_true",
        help="Run without GUI (broadcast loop only)"
    )
    p.add_argument(
        "--demo", action="store_true",
        help="Demo mode: no real audio — uses silence and mock data"
    )
    p.add_argument(
        "--scan-dir", metavar="DIR",
        help="Scan a directory for audio files, create a playlist, then start"
    )
    p.add_argument(
        "--test", action="store_true",
        help="Run unit tests and exit"
    )
    p.add_argument(
        "--log-level", default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO)"
    )
    p.add_argument(
        "--port", type=int,
        help="HTTP stream server port (overrides config)"
    )
    return p


def run_tests() -> None:
    """Delegate to pytest or the stdlib unittest runner."""
    import subprocess, os
    test_dir = Path(__file__).parent / "tests"
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", str(test_dir), "-v"],
            check=False,
        )
        sys.exit(result.returncode)
    except FileNotFoundError:
        # pytest not installed — fall back to unittest
        import unittest
        loader = unittest.TestLoader()
        suite = loader.discover(str(test_dir))
        runner = unittest.TextTestRunner(verbosity=2)
        result = runner.run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)


def scan_and_create_playlist(directory: str, core) -> None:
    """Scan a directory and inject tracks into the default playlist."""
    logger.info("Scanning audio files in: %s", directory)
    files = scan_audio_files(directory)
    logger.info("Found %d audio files.", len(files))

    from audio_input import Track, InputType
    from utils import duration_from_file

    pm = core.playlist_manager
    if pm is None:
        logger.error("PlaylistManager not ready.")
        return

    pl = pm.get_playlist("default") or pm.create_playlist("default")
    for f in files:
        dur = duration_from_file(f["path"])
        track = Track(
            title=f["title"],
            source=f["path"],
            input_type=InputType.FILE,
            duration_s=dur,
        )
        pl.add_track(track)

    logger.info("Added %d tracks to default playlist.", len(files))
    pm.save_playlist("default")


def main() -> None:
    args = build_arg_parser().parse_args()

    # Configure logging first
    configure_logging(
        level=args.log_level,
        log_file="logs/radio_shack.log",
    )

    if args.test:
        run_tests()
        return

    logger.info("=" * 60)
    logger.info("  Radio-Shack  |  Internet Radio Broadcasting Platform")
    logger.info("=" * 60)

    # Load config
    cfg = load_config(args.config)

    # Port override from CLI
    if args.port:
        cfg.setdefault("streaming", {})["http_port"] = args.port

    # Demo mode: disable real I/O
    if args.demo:
        logger.info("DEMO MODE — all audio sources are silence.")
        cfg.setdefault("audio_processing", {})["codec"] = "pcm"
        cfg.setdefault("micropayments", {})["enabled"] = False
        cfg.setdefault("ai_automation", {})["enabled"] = False

    # Initialise core
    from core import RadioShackCore
    core = RadioShackCore.__new__(RadioShackCore)
    core.__init__.__func__(core, args.config)  # use parsed config path
    # Override with the merged config
    core.cfg = cfg

    # Scan directory if requested
    if args.scan_dir:
        # Boot sub-systems first so PlaylistManager is available
        core._boot_subsystems()
        scan_and_create_playlist(args.scan_dir, core)
        core._teardown_subsystems()

    if args.headless:
        # Headless: start core, block until Ctrl-C
        import signal, time
        ok = core.start()
        if not ok:
            logger.error("Core failed to start.")
            sys.exit(1)

        port = cfg.get("streaming", {}).get("http_port", 8000)
        host = cfg.get("streaming", {}).get("http_host", "0.0.0.0")
        logger.info("📻 Radio-Shack is ON AIR at http://%s:%d/live", host, port)
        logger.info("Press Ctrl-C to stop.")

        def _shutdown(sig, frame):
            logger.info("Shutting down…")
            core.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        while True:
            time.sleep(1)
    else:
        # GUI mode
        from gui import launch_gui
        launch_gui(core=core)


if __name__ == "__main__":
    main()

"""Polling daemon with ETag conditional polling and instant Unix socket poke wakeup."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import select
import signal
import socket

from .config import AppConfig
from .pipeline import Orchestrator

log = logging.getLogger("gh_agent_orch.daemon")


def poke_daemon(state_dir: Path, timeout_s: float = 2.0) -> bool:
    sock_path = state_dir / "poke.sock"
    if not sock_path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(str(sock_path))
            s.sendall(b"poke\n")
        return True
    except OSError:
        return False


def run_daemon(cfg: AppConfig) -> None:
    stop = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop
        log.info("Received signal %d; shutting down cleanly...", signum)
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    orch = Orchestrator(cfg)
    sock_path = cfg.globals.state_dir / "poke.sock"
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        try:
            sock_path.unlink()
        except OSError:
            pass

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    srv.listen(8)
    srv.setblocking(False)
    log.info(
        "gh-agent-orch daemon started (repos=%s, poll=%ds, max_jobs=%d, sock=%s)",
        [r.name for r in cfg.repos],
        cfg.globals.poll_interval_s,
        cfg.globals.max_concurrent_jobs,
        sock_path,
    )

    try:
        while not stop:
            try:
                count = orch.poll_and_dispatch(wait=False)
                if count:
                    log.info("Dispatched %d autonomous job(s)", count)
            except Exception as exc:
                log.exception("Poll cycle error: %s", exc)

            # Sleep up to poll_interval_s or wake immediately on poke socket
            try:
                readable, _, _ = select.select([srv], [], [], float(cfg.globals.poll_interval_s))
                if readable:
                    while True:
                        try:
                            conn, _ = srv.accept()
                            with conn:
                                _ = conn.recv(64)
                        except BlockingIOError:
                            break
                    log.info("Woken immediately by poke")
            except (InterruptedError, OSError):
                continue
    finally:
        try:
            srv.close()
        except OSError:
            pass
        if sock_path.exists():
            try:
                sock_path.unlink()
            except OSError:
                pass
        orch.shutdown()
        orch.db.close()
        log.info("gh-agent-orch daemon stopped")

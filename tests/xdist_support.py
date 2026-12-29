from __future__ import annotations

import atexit
import os
import re
import shutil
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkerConfig:
    data_dir: Path
    syslog_port: int


def worker_config(base_dir: Path, worker_id: str) -> WorkerConfig:
    match = re.fullmatch(r"gw(\d+)", worker_id)
    if match is None:
        raise ValueError(f"unexpected pytest-xdist worker id: {worker_id!r}")

    worker_index = int(match.group(1))
    data_dir = Path(base_dir).resolve() / worker_id
    first_port = 40_000 + worker_index * 32
    for port in range(first_port, first_port + 32):
        if _port_is_available(port):
            return WorkerConfig(data_dir=data_dir, syslog_port=port)

    raise RuntimeError(f"no free syslog port in worker range for {worker_id}")


def configure_worker_environment() -> None:
    worker_id = os.environ.get("PYTEST_XDIST_WORKER")
    if worker_id is None:
        return

    configured_data_dir = os.environ.get("DATA_DIR")
    if configured_data_dir:
        base_dir = Path(configured_data_dir)
    else:
        base_dir = Path(tempfile.mkdtemp(prefix="tikpilot-xdist-"))
        atexit.register(shutil.rmtree, base_dir, ignore_errors=True)

    worker = worker_config(base_dir, worker_id)
    worker.data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DATA_DIR"] = str(worker.data_dir)
    os.environ["SYSLOG_BIND"] = "127.0.0.1"
    os.environ["SYSLOG_UDP_PORT"] = str(worker.syslog_port)
    os.environ["SYSLOG_TCP_PORT"] = str(worker.syslog_port)


def _port_is_available(port: int) -> bool:
    sockets: list[socket.socket] = []
    try:
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            listener = socket.socket(socket.AF_INET, kind)
            sockets.append(listener)
            listener.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        for listener in sockets:
            listener.close()

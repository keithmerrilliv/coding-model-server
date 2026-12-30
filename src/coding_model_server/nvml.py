"""How much graphics memory is free, for code that just needs the number.

An AMD card answers from sysfs (coding_model_server.amdgpu). Otherwise this is
one NVML session per process.

NVML reads replace ``nvidia-smi`` subprocesses: a fork per reading is a
fresh driver session each time, and one of those sessions panicked the
host (DEV-925). A handle held here costs microseconds per call and spawns
nothing. The dashboard sampler in metrics.py keeps its own handle because
its retry and backoff policy is part of what it reports; everything else
goes through here.

Thread-safe: the watchdog, teardown and request threads share one handle
under a lock. A failed read drops the handle so the next call runs
nvmlInit again, which is how a late or reloaded driver self-heals.
"""
from __future__ import annotations

import logging
import threading
from typing import Optional, Tuple

# Soft dependency: without the bindings every reader returns None and the
# callers take their "GPU unreadable" branches, as they did when nvidia-smi
# was missing.
try:
    import pynvml
except ImportError:  # pragma: no cover - the tests patch this instead
    pynvml = None  # type: ignore[assignment]

from coding_model_server import amdgpu

logger = logging.getLogger(__name__)

_MIB = 1024 ** 2

_lock = threading.Lock()
_handle = None


def _attach_locked():
    """Return the device-0 handle, initialising NVML on first use."""
    global _handle
    if _handle is not None:
        return _handle
    if pynvml is None:
        return None
    try:
        pynvml.nvmlInit()
        _handle = pynvml.nvmlDeviceGetHandleByIndex(0)
    except (pynvml.NVMLError, OSError) as e:
        logger.debug("NVML init failed: %s", e)
        _detach_locked()
    return _handle


def _detach_locked() -> None:
    global _handle
    _handle = None
    if pynvml is None:
        return
    try:
        pynvml.nvmlShutdown()
    except (pynvml.NVMLError, OSError):
        # Never initialised, or already torn down with the driver.
        pass


# How long a caller waits for one reading. A healthy read takes microseconds;
# a driver wedged in the kernel (after an Xid, say) never returns, and the
# swap path reads VRAM while holding the swap lock, so an unbounded read there
# stops every model swap while /health stays green (DEV-920).
READ_TIMEOUT_S = 2.0

_stuck_logged = False


def memory_mib(timeout: float = READ_TIMEOUT_S) -> Optional[Tuple[int, int]]:
    """``(free, total)`` MiB for the card, or None when the GPU can't be read.
    An AMD card comes first; with none, it is NVML's device 0.

    ``free`` is what a new CUDA context can actually allocate, so reserved
    memory is excluded; this matches what ``nvidia-smi --query-gpu=memory.free``
    reported to the callers that were ported from it.

    Never blocks longer than *timeout*. The read runs on its own thread, since
    a call stuck in the driver cannot be interrupted; when it does not come
    back the caller gets None, the same answer as an unreadable GPU. The stuck
    thread keeps the lock, so later calls give up waiting for the lock after
    the same *timeout* and at most one thread is ever lost.
    """
    amd = amdgpu.memory_mib()
    if amd is not None:
        return amd
    global _stuck_logged
    box: list[Optional[Tuple[int, int]]] = []
    reader = threading.Thread(target=lambda: box.append(_read_memory(timeout)),
                              name="nvml-read", daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive() or not box:
        if not _stuck_logged:
            _stuck_logged = True
            logger.error("NVML did not answer within %.1fs — treating the GPU "
                         "as unreadable until it does (DEV-920)", timeout)
        return None
    if box[0] is not None:
        _stuck_logged = False
    return box[0]


def _read_memory(lock_timeout: float) -> Optional[Tuple[int, int]]:
    if not _lock.acquire(timeout=lock_timeout):
        return None  # an earlier read is still inside the driver
    try:
        h = _attach_locked()
        if h is None:
            return None
        try:
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        except (pynvml.NVMLError, OSError) as e:
            # The driver went away under us (reload, GPU lost). Drop the
            # handle so the next call re-initialises instead of failing on
            # a stale one forever.
            logger.debug("NVML memory read failed: %s", e)
            _detach_locked()
            return None
        return int(mem.free // _MIB), int(mem.total // _MIB)
    finally:
        _lock.release()

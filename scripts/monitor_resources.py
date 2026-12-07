#!/usr/bin/env python3
import time
import os
import csv
import shutil
from datetime import datetime

try:
    import pynvml
    HAS_PYNVML = True
except ImportError:
    HAS_PYNVML = False

# Configuration. Paths are env-driven with the same defaults the server
# uses (DEV-173): DB_PATH was a literal, so relocating the memory DB via
# CODING_MODEL_MEMORY_DB made the monitor report the wrong — or zero —
# rag_db_bytes while looking perfectly healthy.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE = os.getenv(
    "CODING_MODEL_STATS_CSV", os.path.join(_REPO_ROOT, "var", "server_stats.csv"))
DB_PATH = os.getenv(
    "CODING_MODEL_MEMORY_DB", os.path.join(_REPO_ROOT, "var", "memory_db"))
POWERCAP_PATH = os.getenv(
    "CODING_MODEL_POWERCAP_PATH",
    "/sys/class/powercap/intel-rapl:0/energy_uj")
INTERVAL = 5.0

# DEV-1034: the GPU's state beside its power, so a change to clocks, cooling
# or a model's offload can be compared before and after from the log on disk.
# The server samples the same fields for the dashboard, but only in memory.
GPU_STATE_COLUMNS = ["gpu_temp_c", "gpu_util_pct", "vram_used_mib",
                     "gpu_clock_mhz", "gpu_mem_clock_mhz"]
HEADER = ["timestamp", "gpu_watts", "cpu_watts", "rag_db_bytes", *GPU_STATE_COLUMNS]
MAX_LOG_SIZE_MB = 10  # Rotate when log exceeds this size
MAX_ROTATED_FILES = 3  # Keep this many rotated files

# NVML device handle, opened on first use and held across samples. None
# means "not attached": the next sample runs nvmlInit again, so a driver
# that comes up late or is reloaded under the monitor heals on its own.
# There is no nvidia-smi fallback: a subprocess per sample is a fresh
# driver session each time, and one of those sessions panicked the host
# (DEV-925). A GPU that NVML cannot read logs blank, like any other sensor.
_nvml_handle = None

# DEV-725: a sensor that cannot fail loudly writes its failure as a number.
# Both readers below used to return 0 on any exception, so "this component
# drew no power" and "I could not read the sensor" landed in the CSV as the
# same 0.00. CPU package energy has been root-only since the PLATYPUS
# mitigation (CVE-2020-8694), the unit runs unprivileged, and so every
# cpu_watts value ever logged — 829,903 samples over two months — was a
# permission error wearing a measurement's clothes.
#
# They return None now, which the writer renders as an EMPTY cell. Anyone
# integrating the column gets nothing instead of a confident zero.
_sensor_down: dict[str, str] = {}


def _sensor_failed(name: str, exc: object) -> None:
    """Warn the first time a sensor breaks, and once more when it recovers.

    Per-sample logging would be 17,280 lines a day, which is its own way of
    hiding the message.
    """
    reason = f"{type(exc).__name__}: {exc}"
    if _sensor_down.get(name) != reason:
        _sensor_down[name] = reason
        print(f"WARNING: {name} unreadable — {reason}. "
              f"Logging blank, NOT zero.", flush=True)


def _sensor_ok(name: str) -> None:
    if name in _sensor_down:
        del _sensor_down[name]
        print(f"{name} is readable again", flush=True)


def _nvml_attach():
    """Return the device-0 handle, initialising NVML on first use."""
    global _nvml_handle
    if _nvml_handle is not None:
        return _nvml_handle
    if not HAS_PYNVML:
        raise ImportError(
            "nvidia-ml-py is not installed; run the monitor with the project venv")
    try:
        pynvml.nvmlInit()
        _nvml_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
    except pynvml.NVMLError:
        _nvml_detach()
        raise
    return _nvml_handle


def _nvml_detach():
    global _nvml_handle
    _nvml_handle = None
    if not HAS_PYNVML:
        return
    try:
        pynvml.nvmlShutdown()
    except pynvml.NVMLError:
        # Never initialised, or already torn down with the driver.
        pass


def get_gpu_power():
    """GPU power draw in watts, or None when the sensor cannot be read."""
    try:
        handle = _nvml_attach()
        power_mw = pynvml.nvmlDeviceGetPowerUsage(handle)  # milliwatts
    except Exception as e:
        # A read error means the driver went away under us; drop the handle
        # so the next sample re-initialises instead of failing forever.
        if HAS_PYNVML and isinstance(e, pynvml.NVMLError):
            _nvml_detach()
        _sensor_failed("gpu", e)
        return None
    _sensor_ok("gpu")
    return power_mw / 1000.0


def _gpu_state_readers():
    """One NVML read per logged column, each returning a whole number."""
    mib = 1024 * 1024
    return {
        "gpu_temp_c": lambda h: pynvml.nvmlDeviceGetTemperature(
            h, pynvml.NVML_TEMPERATURE_GPU),
        "gpu_util_pct": lambda h: pynvml.nvmlDeviceGetUtilizationRates(h).gpu,
        "vram_used_mib": lambda h: pynvml.nvmlDeviceGetMemoryInfo(h).used // mib,
        "gpu_clock_mhz": lambda h: pynvml.nvmlDeviceGetClockInfo(
            h, pynvml.NVML_CLOCK_GRAPHICS),
        "gpu_mem_clock_mhz": lambda h: pynvml.nvmlDeviceGetClockInfo(
            h, pynvml.NVML_CLOCK_MEM),
    }


def get_gpu_state():
    """Temperature, utilisation, VRAM in use and clocks; None per field that
    cannot be read (DEV-1034).

    Reads through the handle get_gpu_power holds and never opens one: when
    the power read has just dropped the handle because the driver went away,
    every field is unknown for this sample, and the next sample's power read
    is the one attempt to re-initialise (DEV-925: no extra driver sessions).
    A field the driver does not support fails alone and leaves the handle and
    the other fields as they are.
    """
    state = dict.fromkeys(GPU_STATE_COLUMNS)
    handle = _nvml_handle
    if handle is None:
        return state
    for name, read in _gpu_state_readers().items():
        try:
            state[name] = int(read(handle))
        except Exception as e:
            _sensor_failed(name, e)
        else:
            _sensor_ok(name)
    return state


def get_cpu_energy():
    """Cumulative CPU package energy in microjoules, or None if unreadable.

    Needs read access to the RAPL counter, which is root-only by default.
    scripts/enable_rapl_reading.sh grants it to one group and explains the
    security trade that restriction exists for.
    """
    try:
        with open(POWERCAP_PATH, "r") as f:
            value = int(f.read().strip())
        _sensor_ok("cpu")
        return value
    except Exception as e:
        _sensor_failed("cpu", e)
        return None

def get_db_size():
    """Calculate total size of DB_PATH using os.walk (no subprocess)."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(DB_PATH):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total

def _write_header():
    with open(LOG_FILE, "w", newline="") as f:
        csv.writer(f).writerow(HEADER)


def init_log():
    """Create the log, or bring an older one up to the current columns."""
    if not os.path.exists(LOG_FILE):
        _write_header()
        return
    if os.path.getsize(LOG_FILE) == 0:
        _write_header()
        return
    with open(LOG_FILE, newline="") as f:
        first = f.readline()
    old = first.rstrip("\r\n").split(",") if first.strip() else []
    if old == HEADER:
        return
    if old and old == HEADER[:len(old)]:
        _pad_log(len(HEADER) - len(old))
    else:
        # Not a layout this script ever wrote: set it aside whole and start a
        # fresh file, so no row is read under the wrong column names.
        _rotate()
        print(f"Log header {old!r} not recognised; rotated it aside.", flush=True)


def _pad_log(extra: int) -> None:
    """Rewrite the log under HEADER, each existing row given `extra` blank
    cells: the columns it predates are unknown for it, not zero (DEV-725).

    Text, not csv: no cell this script writes is ever quoted, and a line torn
    by a crash should be carried over as it is, never dropped or re-parsed.
    The swap is one rename, so a reader sees the old file or the new one.
    """
    tmp = f"{LOG_FILE}.upgrade"
    pad = "," * extra
    rows = 0
    with open(LOG_FILE, newline="") as src, open(tmp, "w", newline="") as dst:
        src.readline()
        csv.writer(dst).writerow(HEADER)
        for line in src:
            body = line.rstrip("\r\n")
            if body:
                dst.write(body + pad + "\r\n")
                rows += 1
    os.replace(tmp, LOG_FILE)
    print(f"Log upgraded to {len(HEADER)} columns; {rows} earlier row(s) kept, "
          f"new columns blank.", flush=True)


def format_row(timestamp, gpu_watts, cpu_watts, db_size, gpu_state):
    """One CSV row in HEADER's order; an unknown value is an empty cell."""
    def cell(value, fmt="{}"):
        return "" if value is None else fmt.format(value)
    return [timestamp, cell(gpu_watts, "{:.2f}"), cell(cpu_watts, "{:.2f}"), db_size,
            *(cell(gpu_state.get(name)) for name in GPU_STATE_COLUMNS)]

def rotate_log():
    """Rotate log file when it exceeds MAX_LOG_SIZE_MB."""
    try:
        if not os.path.exists(LOG_FILE):
            return
        size_mb = os.path.getsize(LOG_FILE) / (1024 * 1024)
        if size_mb < MAX_LOG_SIZE_MB:
            return
        _rotate()
        print(f"Log rotated ({size_mb:.1f}MB). Kept {MAX_ROTATED_FILES} backups.")
    except Exception as e:
        print(f"Log rotation failed: {e}")


def _rotate():
    """Move the log to .1, shifting the older files up, and start a new one."""
    for i in range(MAX_ROTATED_FILES - 1, 0, -1):
        src = f"{LOG_FILE}.{i}"
        dst = f"{LOG_FILE}.{i + 1}"
        if os.path.exists(src):
            shutil.move(src, dst)
    shutil.move(LOG_FILE, f"{LOG_FILE}.1")
    _write_header()

def main():
    init_log()

    print(f"Monitoring started. Logging to {LOG_FILE}")

    last_energy = get_cpu_energy()
    last_time = time.time()
    rotation_check_counter = 0

    # Initial sleep to establish delta
    time.sleep(INTERVAL)

    try:
        while True:
            current_time = time.time()
            current_energy = get_cpu_energy()

            # Calculate CPU Power (Watts = Joules / Seconds)
            # energy_uj is in microjoules, so divide by 1,000,000 for Joules
            time_delta = current_time - last_time
            # None anywhere in the chain means "unknown", and it stays unknown
            # rather than collapsing to a number (DEV-725). A counter that went
            # backwards is a wrap or a reset, which is also not a measurement.
            cpu_watts = None
            if (current_energy is not None and last_energy is not None
                    and time_delta > 0):
                energy_delta = (current_energy - last_energy) / 1_000_000
                if energy_delta >= 0:
                    cpu_watts = energy_delta / time_delta

            gpu_watts = get_gpu_power()
            gpu_state = get_gpu_state()  # after the power read: it owns the handle
            db_size = get_db_size()
            timestamp = datetime.now().isoformat()

            with open(LOG_FILE, "a", newline="") as f:
                csv.writer(f).writerow(
                    format_row(timestamp, gpu_watts, cpu_watts, db_size, gpu_state))

            last_energy = current_energy
            last_time = current_time

            # Check rotation every ~5 minutes (60 iterations at 5s interval)
            rotation_check_counter += 1
            if rotation_check_counter >= 60:
                rotation_check_counter = 0
                rotate_log()

            # Sleep for the remaining time of the interval to keep logging regular
            elapsed = time.time() - current_time
            sleep_time = max(0, INTERVAL - elapsed)
            time.sleep(sleep_time)
    finally:
        _nvml_detach()

if __name__ == "__main__":
    main()

"""DEV-1034: the resource monitor logs the GPU's and the CPU's state beside
their power.

GPU temperature, utilisation, VRAM in use and the two clocks were sampled
only in memory, for the dashboard, and the CPU's temperature and frequency
not at all, so nothing on disk could say what either was doing before and
after a change to it. They are columns of ``var/server_stats.csv`` now: the
GPU's read through the monitor's one NVML session, the CPU's from sysfs,
blank when unknown, and an older log is brought up to the new columns
without losing a row.
"""
import csv
import importlib.util
import pathlib
import sys

import pytest

_SRC = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "monitor_resources.py"
_OLD_HEADER = ["timestamp", "gpu_watts", "cpu_watts", "rag_db_bytes"]


@pytest.fixture
def mon(tmp_path):
    spec = importlib.util.spec_from_file_location("monitor_resources", _SRC)
    module = importlib.util.module_from_spec(spec)
    sys.modules["monitor_resources"] = module
    spec.loader.exec_module(module)
    module.LOG_FILE = str(tmp_path / "stats.csv")
    module._sensor_down.clear()
    module._cpu_temp_path = None
    return module


class _Info:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _FakeNvml:
    NVML_TEMPERATURE_GPU = 0
    NVML_CLOCK_GRAPHICS = 0
    NVML_CLOCK_MEM = 2

    class NVMLError(Exception):
        pass

    def __init__(self):
        self.inits = 0
        self.down = False
        self.unsupported: set[str] = set()

    def _check(self, name=""):
        if self.down:
            raise self.NVMLError("Driver Not Loaded")
        if name in self.unsupported:
            raise self.NVMLError("Not Supported")

    def nvmlInit(self):  # noqa: N802
        self.inits += 1
        self._check()

    def nvmlShutdown(self):  # noqa: N802
        pass

    def nvmlDeviceGetHandleByIndex(self, i):  # noqa: N802
        self._check()
        return "gpu0"

    def nvmlDeviceGetPowerUsage(self, h):  # noqa: N802
        self._check()
        return 97_400

    def nvmlDeviceGetTemperature(self, h, sensor):  # noqa: N802
        self._check("temp")
        return 61

    def nvmlDeviceGetUtilizationRates(self, h):  # noqa: N802
        self._check("util")
        return _Info(gpu=0, memory=12)

    def nvmlDeviceGetMemoryInfo(self, h):  # noqa: N802
        self._check("mem")
        return _Info(used=14_141 * 1024 * 1024 + 4096, total=16_303 * 1024 * 1024)

    def nvmlDeviceGetClockInfo(self, h, which):  # noqa: N802
        self._check("clock")
        return 2707 if which == self.NVML_CLOCK_GRAPHICS else 14801


@pytest.fixture
def nvml(mon):
    fake = _FakeNvml()
    mon.pynvml = fake
    mon.HAS_PYNVML = True
    mon._nvml_handle = None
    return fake


# ── reading ──────────────────────────────────────────────────────────────────

def test_the_state_is_read_through_the_handle_the_power_read_opened(mon, nvml):
    assert mon.get_gpu_power() == pytest.approx(97.4)
    for _ in range(20):
        state = mon.get_gpu_state()
    assert state == {"gpu_temp_c": 61, "gpu_util_pct": 0, "vram_used_mib": 14141,
                     "gpu_clock_mhz": 2707, "gpu_mem_clock_mhz": 14801}
    assert nvml.inits == 1                      # DEV-925: one driver session


def test_without_a_handle_every_field_is_unknown_and_nothing_is_opened(mon, nvml):
    nvml.down = True
    assert mon.get_gpu_power() is None           # drops the handle
    inits = nvml.inits
    assert mon.get_gpu_state() == dict.fromkeys(mon.GPU_STATE_COLUMNS)
    assert nvml.inits == inits                   # the power read alone retries


def test_an_unsupported_field_fails_alone_and_keeps_the_session(mon, nvml, capsys):
    mon.get_gpu_power()
    nvml.unsupported = {"clock"}
    for _ in range(5):
        state = mon.get_gpu_state()
    assert state["gpu_clock_mhz"] is None and state["gpu_mem_clock_mhz"] is None
    assert state["gpu_temp_c"] == 61 and state["vram_used_mib"] == 14141
    assert mon.get_gpu_power() == pytest.approx(97.4) and nvml.inits == 1
    out = capsys.readouterr().out
    assert out.count("WARNING: gpu_clock_mhz unreadable") == 1      # once, not per sample
    nvml.unsupported = set()
    mon.get_gpu_state()
    assert "gpu_clock_mhz is readable again" in capsys.readouterr().out


# ── the CPU, from sysfs ──────────────────────────────────────────────────────

def _hwmon(root, index, name, sensors):
    d = root / f"hwmon{index}"
    d.mkdir(parents=True)
    (d / "name").write_text(name + "\n")
    for n, (label, value) in enumerate(sensors, 1):
        (d / f"temp{n}_label").write_text(label + "\n")
        (d / f"temp{n}_input").write_text(f"{value}\n")
    return d


def _cpufreq(root, khz):
    for i, value in enumerate(khz):
        d = root / f"policy{i}"
        d.mkdir(parents=True)
        (d / "scaling_cur_freq").write_text(f"{value}\n")


def test_the_package_temperature_is_found_by_driver_and_label_not_by_number(mon, tmp_path):
    root = tmp_path / "hwmon"
    _hwmon(root, 3, "nvme", [("Composite", 43850)])
    _hwmon(root, 4, "nct6799", [("CPUTIN", 34500)])
    _hwmon(root, 7, "coretemp", [("Core 0", 44000), ("Package id 0", 46400), ("Core 1", 45000)])
    mon.HWMON_ROOT = str(root)
    assert mon.get_cpu_temp() == 46
    # hwmon renumbers when a driver reloads: a failed read looks the sensor up again
    (root / "hwmon7").rename(root / "hwmon9")
    assert mon.get_cpu_temp() is None
    assert mon.get_cpu_temp() == 46


def test_no_package_sensor_is_unknown_and_says_so_once(mon, tmp_path, capsys):
    root = tmp_path / "hwmon"
    _hwmon(root, 3, "nvme", [("Composite", 43850)])
    mon.HWMON_ROOT = str(root)
    for _ in range(5):
        assert mon.get_cpu_temp() is None
    assert capsys.readouterr().out.count("WARNING: cpu_temp_c unreadable") == 1


def test_frequency_is_the_mean_and_the_fastest_core(mon, tmp_path):
    root = tmp_path / "cpufreq"
    _cpufreq(root, [5_400_000, 4_700_000, 4_700_000, 800_000])
    (root / "policy9").mkdir()                    # an offline core: no file to read
    mon.CPUFREQ_ROOT = str(root)
    assert mon.get_cpu_freq() == (3900, 5400)


def test_no_readable_frequency_is_unknown_not_zero(mon, tmp_path):
    mon.CPUFREQ_ROOT = str(tmp_path / "nope")
    assert mon.get_cpu_freq() == (None, None)
    mon.HWMON_ROOT = str(tmp_path / "nope")
    assert mon.get_cpu_state() == dict.fromkeys(mon.CPU_STATE_COLUMNS)


# ── the row ──────────────────────────────────────────────────────────────────

def test_a_row_follows_the_header_and_unknown_is_blank_not_zero(mon):
    state = {"gpu_temp_c": 61, "gpu_util_pct": 0, "vram_used_mib": None,
             "gpu_clock_mhz": 2707, "gpu_mem_clock_mhz": None,
             "cpu_temp_c": 46, "cpu_freq_mhz": None, "cpu_freq_max_mhz": 5400}
    row = dict(zip(mon.HEADER, mon.format_row("t", 97.4, None, 123, state)))
    assert row == {"timestamp": "t", "gpu_watts": "97.40", "cpu_watts": "",
                   "rag_db_bytes": 123, "gpu_temp_c": "61", "gpu_util_pct": "0",
                   "vram_used_mib": "", "gpu_clock_mhz": "2707", "gpu_mem_clock_mhz": "",
                   "cpu_temp_c": "46", "cpu_freq_mhz": "", "cpu_freq_max_mhz": "5400"}
    assert len(mon.format_row("t", 1.0, 1.0, 1, {})) == len(mon.HEADER)
    assert mon.HEADER[:4] == _OLD_HEADER         # spec_cost.py's columns keep their names


# ── the log on disk ──────────────────────────────────────────────────────────

def _write(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def test_a_new_log_starts_with_every_column(mon):
    mon.init_log()
    assert next(csv.reader(open(mon.LOG_FILE))) == mon.HEADER


def test_an_older_log_is_upgraded_in_place_and_keeps_every_row(mon, tmp_path):
    _write(mon.LOG_FILE, _OLD_HEADER, [["t1", "97.40", "", 5], ["t2", "", "31.50", 5]])
    with open(mon.LOG_FILE, "a", newline="") as f:
        f.write("t3,80.0")                       # a line torn by a crash
    mon.init_log()
    rows = list(csv.DictReader(open(mon.LOG_FILE)))
    assert [r["timestamp"] for r in rows] == ["t1", "t2", "t3"]
    assert rows[0]["gpu_watts"] == "97.40" and rows[0]["cpu_watts"] == ""
    assert rows[1]["cpu_watts"] == "31.50"
    assert all(rows[0][c] == "" for c in mon.STATE_COLUMNS)          # unknown, not zero
    assert not (tmp_path / "stats.csv.1").exists()                    # nothing set aside
    assert not (tmp_path / "stats.csv.upgrade").exists()
    # the next sample lines up under the new header
    with open(mon.LOG_FILE, "a", newline="") as f:
        csv.writer(f).writerow(mon.format_row(
            "t4", 1.0, 2.0, 5, dict.fromkeys(mon.STATE_COLUMNS, 7)))
    assert list(csv.DictReader(open(mon.LOG_FILE)))[-1]["cpu_freq_max_mhz"] == "7"


def test_an_up_to_date_log_is_left_alone(mon):
    mon.init_log()
    with open(mon.LOG_FILE, "a", newline="") as f:
        csv.writer(f).writerow(mon.format_row(
            "t1", 1.0, 2.0, 5, dict.fromkeys(mon.STATE_COLUMNS, 7)))
    before = open(mon.LOG_FILE, "rb").read()
    mon.init_log()
    assert open(mon.LOG_FILE, "rb").read() == before


def test_a_log_with_a_foreign_header_is_set_aside_whole(mon, tmp_path):
    _write(mon.LOG_FILE, ["when", "watts"], [["t1", "9"]])
    mon.init_log()
    assert next(csv.reader(open(mon.LOG_FILE))) == mon.HEADER
    assert list(csv.reader(open(tmp_path / "stats.csv.1"))) == [["when", "watts"], ["t1", "9"]]


def test_an_empty_log_just_gets_its_header(mon, tmp_path):
    open(mon.LOG_FILE, "w").close()
    mon.init_log()
    assert next(csv.reader(open(mon.LOG_FILE))) == mon.HEADER
    assert not (tmp_path / "stats.csv.1").exists()


def test_the_cost_report_still_reads_an_upgraded_log(mon, tmp_path):
    """spec_cost.py integrates gpu_watts and cpu_watts by column name."""
    _write(mon.LOG_FILE, _OLD_HEADER, [["2026-12-08T01:00:00", "100.00", "50.00", 5]])
    mon.init_log()
    with open(mon.LOG_FILE, "a", newline="") as f:
        csv.writer(f).writerow(mon.format_row(
            "2026-12-08T01:00:05", 120.0, 60.0, 5, dict.fromkeys(mon.STATE_COLUMNS, 7)))
    rows = list(csv.DictReader(open(mon.LOG_FILE)))
    assert [(r["gpu_watts"], r["cpu_watts"]) for r in rows] == [("100.00", "50.00"),
                                                                 ("120.00", "60.00")]

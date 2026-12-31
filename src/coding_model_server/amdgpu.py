"""What an AMD card reports about itself, read from sysfs.

The amdgpu kernel driver publishes memory, load, power and temperature as
small files. Reading one needs no library, no session and no privilege, and
cannot wedge in the driver the way an NVML call can, so nothing here is cached
beyond the card's path.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

_MIB = 1024 ** 2
_DRM = Path("/sys/class/drm")

# A processor's own AMD graphics uses the same driver; it carves out far less.
_MIN_VRAM_MIB = 4096


def _number(path: Path) -> Optional[int]:
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def device() -> Optional[Path]:
    """The sysfs folder of the AMD card with the most memory, or None."""
    best: tuple[int, Optional[Path]] = (_MIN_VRAM_MIB * _MIB - 1, None)
    for card in sorted(_DRM.glob("card[0-9]*")):
        if "-" in card.name:        # card2-DP-6 is a connector
            continue
        total = _number(card / "device" / "mem_info_vram_total")
        if total is not None and total > best[0]:
            best = (total, card / "device")
    return best[1]


def is_fitted(pci_id: str) -> bool:
    """Whether a graphics card with this ``vendor:device`` ID is in the machine."""
    def ids(card: Path) -> str:
        try:
            return ":".join((card / "device" / name).read_text().strip().removeprefix("0x")
                            for name in ("vendor", "device"))
        except OSError:
            return ""
    return any(ids(card) == pci_id for card in _DRM.glob("card[0-9]*") if "-" not in card.name)


def memory_mib() -> Optional[tuple[int, int]]:
    """``(free, total)`` MiB, or None when there is no AMD card.

    An allocation that does not fit is not refused: the driver moves it to
    system memory, and the model runs slowly instead of failing to load.
    """
    dev = device()
    if dev is None:
        return None
    total, used = _number(dev / "mem_info_vram_total"), _number(dev / "mem_info_vram_used")
    if total is None or used is None:
        return None
    return (total - used) // _MIB, total // _MIB


def sample() -> Optional[dict]:
    """The dashboard's GPU reading, in the units NVML gives it. A field the
    card does not report is None."""
    dev = device()
    mem = memory_mib()
    if dev is None or mem is None:
        return None
    hwmon = next(iter(sorted((dev / "hwmon").glob("hwmon*"))), dev)

    def scaled(name: str, by: float) -> Optional[float]:
        value = _number(hwmon / name)
        return None if value is None else value / by

    power = scaled("power1_average", 1e6)
    return {
        "util_gpu": float(_number(dev / "gpu_busy_percent") or 0),
        "util_mem": float(_number(dev / "mem_busy_percent") or 0),
        "vram_used_mib": float(mem[1] - mem[0]),
        "vram_total_mib": float(mem[1]),
        "power_w": power if power is not None else scaled("power1_input", 1e6),
        "power_limit_w": scaled("power1_cap", 1e6),
        "clock_gr_mhz": scaled("freq1_input", 1e6),
        "clock_mem_mhz": scaled("freq2_input", 1e6),
        # temp1 is the edge sensor, which is what NVML's GPU temperature is
        # nearest to; the hottest point (temp2) runs some 20 C above it.
        "temp_c": scaled("temp1_input", 1e3),
        "pstate": None,
    }

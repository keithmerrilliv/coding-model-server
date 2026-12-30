"""The server reads an AMD card from sysfs (DEV-1209), through the same calls
that read an NVIDIA one."""
import pytest

from coding_model_server import amdgpu, nvml
from coding_model_server.metrics import GpuSampler

MIB = 2 ** 20


@pytest.fixture
def card(monkeypatch, tmp_path):
    """card1: a processor's graphics without VRAM files; card2: the R9700."""
    monkeypatch.setattr(amdgpu, "_DRM", tmp_path)
    (tmp_path / "card1" / "device").mkdir(parents=True)
    (tmp_path / "card2-DP-6").mkdir()
    dev = tmp_path / "card2" / "device"
    hwmon = dev / "hwmon" / "hwmon5"
    hwmon.mkdir(parents=True)
    for name, value in {"mem_info_vram_total": 32624 * MIB, "mem_info_vram_used": 733 * MIB,
                        "gpu_busy_percent": 97, "mem_busy_percent": 41}.items():
        (dev / name).write_text(f"{value}\n")
    for name, value in {"power1_average": 299_000_000, "power1_cap": 300_000_000,
                        "freq1_input": 3_150_000_000, "temp1_input": 77_000}.items():
        (hwmon / name).write_text(f"{value}\n")
    return dev


def test_the_free_memory_is_the_cards(card):
    assert amdgpu.device() == card
    assert nvml.memory_mib() == (32624 - 733, 32624)


def test_a_new_reading_each_time(card):
    (card / "mem_info_vram_used").write_text(str(24_000 * MIB))
    assert nvml.memory_mib() == (8624, 32624)


def test_the_dashboard_gets_every_field_the_card_reports(card):
    sampler = GpuSampler()
    s = sampler._sample_once()
    assert (s["util_gpu"], s["util_mem"], s["vram_used_mib"]) == (97.0, 41.0, 733.0)
    assert (s["power_w"], s["power_limit_w"], s["clock_gr_mhz"], s["temp_c"]) == (299.0, 300.0, 3150.0, 77.0)
    assert s["clock_mem_mhz"] is None and s["pstate"] is None and s["t"]
    assert (sampler._static_power_limit, sampler._static_vram_total) == (300.0, 32624.0)


def test_a_processors_own_graphics_is_not_the_card(card):
    (card / "mem_info_vram_total").write_text(str(512 * MIB))
    assert amdgpu.device() is None and amdgpu.memory_mib() is None and amdgpu.sample() is None


def test_an_unreadable_card_is_no_reading(card):
    (card / "mem_info_vram_used").write_text("")
    assert amdgpu.memory_mib() is None and amdgpu.sample() is None


def test_no_card_at_all():
    assert amdgpu.device() is None and amdgpu.memory_mib() is None

"""With two graphics cards fitted, a model runs on the card its settings are
for (DEV-1209). llama.cpp would spread it over both."""
import json
import os
import subprocess
import sys

import pytest

from coding_model_server import amdgpu, nvml
from coding_model_server import llama_server as ls
from coding_model_server.config import Config

MIB = 2 ** 20


@pytest.fixture
def cards(monkeypatch, tmp_path):
    """card0: an RTX 5080, card1: the processor's graphics, card2: the R9700."""
    monkeypatch.setattr(amdgpu, "_DRM", tmp_path)
    for name, vendor, device in (("card0", "0x10de", "0x2c02"), ("card1", "0x8086", "0x7d67"),
                                 ("card2", "0x1002", "0x7551")):
        d = tmp_path / name / "device"
        d.mkdir(parents=True)
        (d / "vendor").write_text(vendor + "\n")
        (d / "device").write_text(device + "\n")
    (tmp_path / "card2-DP-6").mkdir()
    r9700 = tmp_path / "card2" / "device"
    (r9700 / "mem_info_vram_total").write_text(str(32624 * MIB))
    (r9700 / "mem_info_vram_used").write_text(str(700 * MIB))
    return tmp_path


def test_the_memory_check_reads_the_r9700_beside_a_5080(cards):
    assert nvml.memory_mib() == (31924, 32624)
    assert amdgpu.is_fitted("1002:7551") and amdgpu.is_fitted("10de:2c02")
    assert not amdgpu.is_fitted("1002:73bf")


def _start(monkeypatch, tmp_path):
    """Start a model with the process faked; returns the environment it was given."""
    given = {}

    def popen(cmd, env=None, **kw):
        given.update(env)
        raise OSError("not in a test")

    monkeypatch.setattr(ls.os.path, "isfile", lambda p: True)
    monkeypatch.setattr(ls.subprocess, "Popen", popen)
    manager = ls.LlamaServerManager()
    monkeypatch.setattr(manager, "_reap_orphan_llama_server", lambda: None)
    with pytest.raises(OSError, match="not in a test"):
        manager.start(Config.AGENTS["implementer"]["model_config"])
    return given


def _pin(monkeypatch):
    monkeypatch.setattr(Config, "CARD_PCI_ID", "1002:7551")
    monkeypatch.setattr(Config, "CARD_ENV", {"MESA_VK_DEVICE_SELECT": "1002:7551!"})


def test_the_model_is_shown_only_its_card(monkeypatch, tmp_path, cards):
    _pin(monkeypatch)
    monkeypatch.setenv("MESA_VK_DEVICE_SELECT", "10de:2c02")     # ours wins
    assert _start(monkeypatch, tmp_path)["MESA_VK_DEVICE_SELECT"] == "1002:7551!"


def test_without_its_card_no_model_starts(monkeypatch, tmp_path, cards):
    _pin(monkeypatch)
    (cards / "card2" / "device" / "device").write_text("0x73bf\n")
    monkeypatch.setattr(ls.os.path, "isfile", lambda p: True)
    with pytest.raises(RuntimeError, match="no such card is fitted"):
        ls.LlamaServerManager().start(Config.AGENTS["implementer"]["model_config"])


@pytest.mark.parametrize("card,want", [
    ("rtx5080", [None, {}]), ("r9700", ["1002:7551", {"MESA_VK_DEVICE_SELECT": "1002:7551!"}])])
def test_the_card_setting_decides(card, want):
    out = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", "import json; from coding_model_server.config import Config as C; "
         "print(json.dumps([C.CARD_PCI_ID, C.CARD_ENV]))"],
        env={**os.environ, "MODEL_CARD": card}, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == want

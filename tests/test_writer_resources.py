import io
import json
from unittest.mock import patch

import pytest

from src.writer import resources


@pytest.mark.parametrize("value,expected", [("1", "normal"), ("2", "warning"), ("4", "critical"),
                                           (None, "unknown"), ("3", "unknown")])
def test_mac_pressure_uses_dispatch_values(value, expected):
    with patch.object(resources, "_command", return_value=value):
        assert resources._mac_pressure()[0] == expected


def test_critical_local_pressure_pauses_before_generation_but_not_remote():
    with patch.object(resources.platform, "system", return_value="Darwin"), \
         patch.object(resources, "_mac_pressure", return_value=("critical", 4)):
        with pytest.raises(resources.MemoryPressurePause):
            resources.require_local_headroom("http://127.0.0.1:11434")
        resources.require_local_headroom("https://remote-model.example")


def test_unknown_pressure_is_not_a_false_assertion_of_available_ram():
    with patch.object(resources.platform, "system", return_value="Darwin"), \
         patch.object(resources, "_command", return_value=None):
        result = resources.host_snapshot()
    assert result["memory_pressure"] == "unknown"
    assert result["total_ram_bytes"] is None
    assert result["available_ram_bytes"] is None


def test_inventory_only_reads_ps_and_closes_every_response():
    streams = []

    def opened(url, timeout):
        assert url == "http://127.0.0.1:11434/api/ps"
        assert timeout == 3
        stream = io.BytesIO(json.dumps({"models": [{"name": "gemma", "size": 100,
                          "size_vram": 80, "context_length": 32768}]}).encode())
        streams.append(stream)
        return stream

    with patch.object(resources, "urlopen", side_effect=opened):
        for _ in range(40):
            result = resources.model_snapshot()
            assert result["available"] is True
            assert result["models"][0]["context_length"] == 32768
    assert all(stream.closed for stream in streams)


def test_oversized_inventory_is_bounded_and_closed():
    stream = io.BytesIO(b" " * 300000)
    with patch.object(resources, "urlopen", return_value=stream):
        assert resources.model_snapshot()["error"] == "ValueError"
    assert stream.closed

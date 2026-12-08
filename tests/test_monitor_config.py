import json

import pytest

from guanwei.monitoring.config import load_config


def test_reminder_defaults_and_dashboard_link(tmp_path, monkeypatch):
    config = tmp_path / "monitor.json"
    monkeypatch.setenv("GUANWEI_MONITOR_CONFIG", str(config))
    settings = {"targets": [{"name": "orders", "url": "http://localhost/health"}]}
    config.write_text(json.dumps(settings), encoding="utf-8")
    legacy, _ = load_config()
    assert legacy.reminder_after_seconds == 300 and legacy.monitor_url is None

    settings.update(monitor_url="https://ops.example.org/team/monitor/", reminder_after_seconds=0)
    config.write_text(json.dumps(settings), encoding="utf-8")
    current, _ = load_config()
    assert current.reminder_after_seconds == 0 and current.monitor_url == "https://ops.example.org/team/monitor"


@pytest.mark.parametrize("url", [
    "https://user:private@ops.example/monitor", "https://ops.example/monitor?token=private",
    "https://ops.example/monitor#incident-1", "https://ops.example/hook/private", "/monitor",
])
def test_reject_invalid_card_link_without_echoing_input(tmp_path, monkeypatch, url):
    config = tmp_path / "monitor.json"
    monkeypatch.setenv("GUANWEI_MONITOR_CONFIG", str(config))
    config.write_text(json.dumps({"monitor_url": url, "targets": [{"name": "api", "url": "http://localhost/"}]}))
    with pytest.raises(ValueError, match="monitor_url") as failure:
        load_config()
    assert url not in str(failure.value)

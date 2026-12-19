"""The direct Telegram alert templates retain their visible headline and routes."""
from pathlib import Path

import yaml


CONFIG = Path(__file__).resolve().parents[1] / "oci-gajaeway/infra/alertmanager.yml"


def test_alert_templates_are_wholly_bold_in_configured_topics():
    config = yaml.safe_load(CONFIG.read_text())
    receivers = {item["name"]: item for item in config["receivers"]}
    for name, tag, topic in (("health-loud", "Alert·critical", 612764),
                             ("health-quiet", "Alert", 612764),
                             ("trading-ovh", "Trading·OVH", 288789)):
        sender = receivers[name]["telegram_configs"][0]
        assert sender["parse_mode"] == "HTML"
        assert sender["chat_id"] == "@OWNER_CHAT_ID@"
        assert sender["message_thread_id"] == topic
        assert sender["send_resolved"] is True
        text = sender["message"]
        assert text.startswith(f"<b>[{tag}] {{{{ .Status | toUpper }}}}: ")
        assert text.endswith("{{ end }}</b>")
        assert text.count("<b>") == text.count("</b>") == 1
    assert receivers["health-quiet"]["telegram_configs"][0]["disable_notifications"] is True


def test_ops_guides_retain_current_routing_language():
    root = CONFIG.parents[2]
    research = (root / 'oci-gajaeway/ops/sources-research.md').read_text()
    inbox = (root / 'oci-gajaeway/ops/ops-inbox.md').read_text()
    assert 'monitor security가 확인해 owner DM에 [Exposure]로 보고한다' in research
    assert '단순 보고(리마인더, sync 성공, 컴파일 결과, 사용량 집계): 보내지 않는다' in inbox

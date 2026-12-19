import importlib.util
import sqlite3
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/health-page.py"
spec = importlib.util.spec_from_file_location("health_page", SRC)
hp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hp)

NOW = 1_796_300_000.0


def row(value, **labels):
    return {"metric": labels, "value": [NOW, str(value)]}


def alert(name, severity="warning", source="health", summary=None, **labels):
    return {"state": "firing", "activeAt": "2026-12-03T10:00:00Z",
            "annotations": {"summary": summary if summary is not None else f"{name} summary"},
            "labels": {"alertname": name, "severity": severity, **({"source": source} if source else {}), **labels}}


def data(**over):
    base = {
        "alerts": [],
        "services": [row(1, service="gajaeway-gateway")],
        "procs": [row(1, process="alertd")],
        "monitor_ok": [row(NOW - 3600, monitor="calendar-digest"), row(NOW - 60, monitor="ops-mail-gmail")],
        "disk": [row(48)],
        "up": [row(1, job="node")],
        "cpu": [10.0, 20.0, 30.0], "core": [15.0, 25.0, 40.0], "mem": [50.0, 55.0], "load": [0.3, 0.4],
        "monitors": {"calendar-digest": [""] * 23 + ["ok"], "ops-mail-gmail": [""] * 24},
        "models": {"openai-codex/gpt-6.2-sol:high": ["calendar-digest", "ops-mail-gmail"]},
        "presets": {},
        "agy_monitors": ["sources-stars"],
        "agy": {"signed_in": True, "login": ["Signed in as a@b (Google OAuth)."],
                "quota": [["Gemini Models", "Weekly Limit Remaining", "69%"]]},
        "versions": {"gajae-way": "0.5.3", "GJC": "0.22.0", "knowledge": "knowledge-x"},
    }
    base.update(over)
    return base


def test_all_good():
    page = hp.render(data(), NOW)
    assert "All systems operational" in page
    assert "Last success:" in page and "Alerts go to the owner DM" in page
    assert "<svg class=spark" in page
    assert "<div class=lead><h1>System health</h1>" in page
    assert "<div class=spread><div>" in page


def test_down_service_late_daily_and_critical_alert_need_action():
    page = hp.render(data(
        services=[row(0, service="gajaeway-gateway")],
        monitor_ok=[row(NOW - 30 * 3600, monitor="calendar-digest")],
        alerts=[alert("IdentityLineageLost", source=None, job="trading-node", host="trading"),
                alert("GajaewayUserServiceDown", severity="critical")],
    ), NOW)
    assert "Action required" in page and "down" in page and "CRITICAL" in page
    assert page.index("GajaewayUserServiceDown") < page.index("IdentityLineageLost")
    assert "<span class='badge source-badge'>Source: trading-node</span>" in page


def test_current_setup_shows_models_agy_lane_quota_and_versions():
    page = hp.render(data(), NOW)
    assert "Current setup" in page and "openai-codex/gpt-6.2-sol:high" in page
    assert "sources-stars" in page and "Weekly Limit Remaining" in page and "69%" in page and "0.22.0" in page
    signed_out = hp.render(data(agy={"signed_in": False, "login": [], "quota": []}), NOW)
    assert "<tr class=bad><td><b>Gemini (agy -p)</b></td><td>Not signed in" in signed_out


def test_monitor_models_and_preset_chain_read_from_gateway(tmp_path):
    db_path = tmp_path / "gateway.db"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
            CREATE TABLE monitors (name TEXT, enabled INT, model_json TEXT);
            INSERT INTO monitors VALUES
              ('x', 1, '{"preset": "sol-fallback"}'),
              ('y', 1, '"a/plain"'),
              ('off', 0, 'ignored');
        """)
    used = hp.models(db_path)
    assert used == {'{"preset": "sol-fallback"}': ["x"], "a/plain": ["y"]}
    yml = tmp_path / "models.yml"
    yml.write_text("profiles:\n  sol-fallback:\n    model_mapping:\n      default: [a/sol, b/claude, c/other]\n")
    chains = hp.presets(used, yml)
    assert chains == {"sol-fallback": ["a/sol", "b/claude", "c/other"]}
    page = hp.render(data(models=used, presets=chains), NOW)
    assert "a/sol → b/claude → c/other" in page


def test_agy_monitors_found_through_their_script(tmp_path):
    (tmp_path / "stars-agy.sh").write_text("timeout 300 ~/.local/agy/antigravity -p x")
    (tmp_path / "other.sh").write_text("echo hi")
    (tmp_path / "sources-stars.md").write_text("run `bash ops/stars-agy.sh <repo>`")
    (tmp_path / "plain.md").write_text("run `bash ops/other.sh`")
    assert hp.agy_monitors(tmp_path) == ["sources-stars"]


def test_warning_only_is_degraded():
    assert "Degraded" in hp.render(data(alerts=[alert("DailyMonitorSilent")]), NOW)


def test_failed_monitor_sorts_first_with_red_cells():
    page = hp.render(data(monitors={"a-ok": ["ok"] * 24, "z-bad": ["fail"] + [""] * 23}), NOW)
    assert page.index("z-bad") < page.index("a-ok")
    assert "class='fail'" in page


def test_no_emoji():
    assert not any(0x1F300 <= ord(c) <= 0x1FAFF or 0x2600 <= ord(c) <= 0x27BF for c in hp.render(data(), NOW))


def test_monitor_hours_skip_disabled_and_old_events(tmp_path):
    db_path = tmp_path / "gateway.db"
    now_text = hp.datetime.fromtimestamp(NOW - 60, hp.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    old = hp.datetime.fromtimestamp(NOW - 30 * 3600, hp.timezone.utc).isoformat()
    with sqlite3.connect(db_path) as c:
        c.executescript("""
            CREATE TABLE monitors (monitor_id TEXT, name TEXT, enabled INT);
            CREATE TABLE monitor_events (monitor_id TEXT, stage TEXT, fired_at TEXT);
            INSERT INTO monitors VALUES ('a','x',1),('b','off',0);
        """)
        c.executemany("INSERT INTO monitor_events VALUES (?,?,?)",
                      [("a", "delivered", now_text), ("a", "failed_no_retry", now_text),
                       ("a", "delivered", old), ("b", "delivered", now_text)])
    cells = hp.monitor_hours(NOW, db_path)
    assert set(cells) == {"x"} and cells["x"][-1] == "fail"


def test_three_times_weekly_stars_are_not_daily_late():
    page = hp.render(data(
        monitor_ok=[row(NOW - 30 * 3600, monitor="sources-stars")],
        monitors={"sources-stars": [""] * 24},
    ), NOW)
    assert "All systems operational" in page


def test_other_alerts_use_source_job_or_unknown_and_do_not_degrade():
    page = hp.render(data(alerts=[alert("a", severity="critical", source="trading", job="node"),
                                  alert("b", source=None, job="<node>"), alert("c", source=None)]), NOW)
    assert "All systems operational" in page and "3 other" in page
    assert "<span class='badge source-badge'>Source: trading</span>" in page
    assert "<span class='badge source-badge'>Source: &lt;node&gt;</span>" in page
    assert "<span class='badge source-badge'>Source: Unknown</span>" in page


def test_non_english_alert_summary_is_replaced_without_dropping_alert_fields():
    english = alert("DailyMonitorSilent", source="calendar", host="same-target", summary="Run did not finish.")
    localized = alert("DailyMonitorSilent", source="calendar", host="same-target", summary="실행이 완료되지 않았습니다.")
    page = hp.render(data(alerts=[english, localized]), NOW)
    assert page.count("<article class=alert-row>") == 2
    assert page.count("WARNING") == 2
    assert page.count("DailyMonitorSilent") == 2
    assert page.count("Source: calendar") == 2
    assert page.count("same-target") == 2
    assert page.count(hp.alert_duration(english, NOW)) == 2
    assert "Run did not finish." in page
    assert "Summary provided. English version unavailable." in page
    assert "실행이 완료되지 않았습니다." not in page


def test_missing_and_blank_alert_summaries_are_omitted():
    missing = alert("a", source="calendar")
    missing["annotations"].pop("summary")
    blank = alert("b", source="calendar", summary="  \t")
    page = hp.render(data(alerts=[missing, blank]), NOW)
    assert "class=annotation" not in page


def test_timeline_text_matches_all_buckets_and_rolling_times():
    cells = ["ok", "fail", ""] * 8
    output = hp.strip(cells, NOW)
    start = hp.datetime.fromtimestamp(NOW - 24 * 3600, hp.KST)
    end = hp.datetime.fromtimestamp(NOW, hp.KST)
    assert output.count("<li>") == 24
    assert hp.interval_label(start, start + hp.timedelta(hours=1)) in output
    assert f"{hp.interval_label(end - hp.timedelta(hours=1), end)}: Absent</li>" in output
    assert ": OK</li>" in output and ": Failed</li>" in output and ": Absent</li>" in output


def test_chart_values_and_report_sections_are_accessible():
    page = hp.render(data(alerts=[alert("warning", host="target")]), NOW)
    assert "10.0, 20.0, 30.0" in page
    assert "View chart values" in page
    assert "View hourly values" in page
    assert "id=active-alerts" in page and "id=monitor-runs" in page
    assert ".ai-page .health-report" in hp.STYLE


def test_missing_series_is_partial_and_does_not_invent_zero_samples():
    page = hp.render(data(cpu=[], core=[], mem=[], load=[]), NOW)
    assert "Partial data" in page
    assert "Unavailable" in page and "No samples" in page
    assert "<p class=metric-value>0<small>%</small></p>" not in page
    assert "View chart values" not in page


def test_context_uses_source_sample_time_and_generated_copy_is_english():
    observed = NOW - 600
    values = data()
    for key in hp.INSTANT:
        values[key] = [{**item, "value": [observed, item["value"][1]]} for item in values[key]]
    page = hp.render(values, NOW)
    stamp = hp.datetime.fromtimestamp(observed, hp.KST)
    expected = f"{hp.MONTHS[stamp.month - 1]} {stamp.day}, {stamp.year}, {stamp:%H:%M} KST"
    assert f"KST sample: {expected}" in page
    assert not any("\uac00" <= char <= "\ud7a3" for char in page)

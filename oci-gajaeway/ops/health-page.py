#!/usr/bin/env python3
"""Blog page /health/: OCI and gajae-way operations dashboard in the blog's own shell (owner 2026-12-03).

Sources, all local and read-only: the Prometheus API (127.0.0.1:9090) for host series, services and alerts; gateway.db for hourly monitor runs. The blog is tailnet-only, so the page carries operational detail; it never includes message text and uses no emoji. Cron runs it every 5 minutes.
"""

from __future__ import annotations

import html
import json
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blog_shell import wrap  # noqa: E402

PROM = "http://127.0.0.1:9090/api/v1"
OUT = Path("/home/ubuntu/quartz-site/health")
GATEWAY_DB = Path("/home/ubuntu/.gajaeway/gateway.db")
OPS = Path(__file__).resolve().parent
AGY_BIN = "~/.local/agy/antigravity"
BROKER_MODELS = Path("/home/ubuntu/.gajaeway/broker/agent/models.yml")
AGY_CACHE = Path("/home/ubuntu/.gajaeway/workspace/data/agy-status.json")   # outside the served directory
KST = timezone(timedelta(hours=9))
E = html.escape
HOURS = 24
DAILY = ("calendar-digest", "calendar-morning", "study-brief", "vault-compile")
OK_STAGES = {"delivered", "authored_no_delivery"}
FAIL_STAGES = {"failed", "failed_no_retry", "contract_unmet"}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
INSTANT = {
    "services": "gajaeway_health_user_service_active",
    "procs": "gajaeway_health_process_up",
    "monitor_ok": "gajaeway_health_monitor_last_ok_seconds",
    "disk": 'node_filesystem_avail_bytes{host="oci-monitor",mountpoint="/"} / node_filesystem_size_bytes{host="oci-monitor",mountpoint="/"} * 100',
    "up": "up",
}
RANGE = {
    "cpu": 'avg(100 - rate(node_cpu_seconds_total{host="oci-monitor",mode="idle"}[10m]) * 100)',
    "core": 'max(100 - rate(node_cpu_seconds_total{host="oci-monitor",mode="idle"}[10m]) * 100)',
    "mem": '100 - node_memory_MemAvailable_bytes{host="oci-monitor"} / node_memory_MemTotal_bytes{host="oci-monitor"} * 100',
    "load": 'node_load5{host="oci-monitor"}',
}


def prom(path: str, **params) -> dict:
    with urllib.request.urlopen(f"{PROM}/{path}?{urllib.parse.urlencode(params)}", timeout=15) as r:
        body = json.load(r)
    if body.get("status") != "success":
        raise RuntimeError(f"prometheus {path} {params}: {body.get('error')}")
    return body["data"]


def series(expr: str, now: float) -> list[float]:
    result = prom("query_range", query=expr, start=now - HOURS * 3600, end=now, step=900)["result"]
    return [float(v) for _, v in result[0]["values"]] if result else []


def monitor_hours(now: float, db: Path = GATEWAY_DB) -> dict[str, list[str]]:
    """Per enabled gajae-way monitor, one cell per hour: fail if any event failed, ok if one finished, else empty."""
    cutoff = datetime.fromtimestamp(now - HOURS * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5) as con:
        names = [name for (name,) in con.execute("SELECT name FROM monitors WHERE enabled=1")]
        rows = con.execute("SELECT m.name, e.stage, e.fired_at FROM monitor_events AS e JOIN monitors AS m "
                           "ON m.monitor_id=e.monitor_id WHERE m.enabled=1 AND e.fired_at>=?", (cutoff,)).fetchall()
    cells = {name: [""] * HOURS for name in names}
    for name, stage, fired in rows:
        ts = datetime.fromisoformat(fired.replace("Z", "+00:00")).timestamp()
        i = HOURS - 1 - int((now - ts) // 3600)
        if not 0 <= i < HOURS:
            continue
        if stage in FAIL_STAGES:
            cells[name][i] = "fail"
        elif stage in OK_STAGES and cells[name][i] != "fail":
            cells[name][i] = "ok"
    return cells


def models(db: Path = GATEWAY_DB) -> dict[str, list[str]]:
    """Enabled monitors grouped by their configured model."""
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5) as con:
        rows = con.execute("SELECT name, model_json FROM monitors WHERE enabled=1").fetchall()
    out: dict[str, list[str]] = {}
    for name, raw in rows:
        model = json.loads(raw) if raw else "default"
        out.setdefault(model if isinstance(model, str) else json.dumps(model), []).append(name)
    return {key: sorted(names) for key, names in sorted(out.items())}


def presets(used: dict[str, list[str]], models_yml: Path = BROKER_MODELS) -> dict[str, list[str]]:
    """Default model chain of each broker preset a monitor uses."""
    profiles = (yaml.safe_load(models_yml.read_text()) or {}).get("profiles", {})
    out = {}
    for key in used:
        name = json.loads(key).get("preset") if key.startswith("{") else None
        if name:
            chain = profiles.get(name, {}).get("model_mapping", {}).get("default", [])
            out[name] = [chain] if isinstance(chain, str) else list(chain)
    return out


def agy_monitors(ops: Path = OPS) -> list[str]:
    """Monitors whose procedure calls agy (owner 2026-12-11: Gemini only through `agy -p`)."""
    callers = {p.stem for p in ops.glob("*.sh") if AGY_BIN in p.read_text()}
    return sorted(p.stem for p in ops.glob("*.md") if any(f"ops/{c}.sh" in p.read_text() for c in callers))


def agy_status(now: float, cache: Path = AGY_CACHE) -> dict:
    """Login and quota from agy itself, cached for an hour so the 5-minute page does not poll Google."""
    try:
        cached = json.loads(cache.read_text())
        if now - cached["at"] < 3600:
            return cached
    except (OSError, ValueError, KeyError):
        pass
    run = lambda *a: subprocess.run([str(Path(AGY_BIN).expanduser()), *a], capture_output=True, text=True, timeout=60)  # noqa: E731
    login = run("login", "--status")
    usage = run("usage")
    quota = [line.split("\t")[:3] for line in usage.stdout.splitlines() if line.count("\t") >= 2]
    status = {"at": now, "signed_in": login.returncode == 0, "login": login.stdout.strip().splitlines()[:1],
              "quota": quota if usage.returncode == 0 else []}
    cache.write_text(json.dumps(status))
    return status


def versions() -> dict[str, str]:
    def read(path: Path) -> str:
        try:
            return path.read_text().strip()
        except OSError:
            return "unknown"
    gjc = Path.home() / ".gajaeway/gjc/current"
    release = read(Path("/workspace/opt/knowledge/state/release.json"))
    return {"gajae-way": read(Path.home() / "gajaeway/bin/.gajaeway-release"),
            "GJC": gjc.resolve().name if gjc.exists() else "unknown",
            "knowledge": json.loads(release).get("release", "unknown") if release.startswith("{") else release}


def collect(now: float) -> dict:
    data = {k: prom("query", query=q)["result"] for k, q in INSTANT.items()}
    data.update({k: series(q, now) for k, q in RANGE.items()})
    data["alerts"] = prom("alerts")["alerts"]
    data["monitors"] = monitor_hours(now)
    data["models"] = models()
    data["presets"] = presets(data["models"])
    data["agy_monitors"] = agy_monitors()
    data["agy"] = agy_status(now)
    data["versions"] = versions()
    return data


def by(rows: list[dict], label: str) -> dict[str, float]:
    return {r["metric"].get(label, ""): float(r["value"][1]) for r in rows}


def dur(seconds: float) -> str:
    s = max(0.0, seconds)
    if s < 3600:
        return f"{s / 60:.0f} min"
    if s < 86400:
        return f"{s / 3600:.1f} hr"
    return f"{s / 86400:.1f} days"


def kst_timestamp(ts: float) -> str:
    if ts <= 0:
        return "Never"
    value = datetime.fromtimestamp(ts, KST)
    return f"{MONTHS[value.month - 1]} {value.day}, {value.year}, {value:%H:%M} KST"


def interval_label(start: datetime, end: datetime) -> str:
    left = f"{MONTHS[start.month - 1]} {start.day}, {start:%H:%M}"
    if start.date() == end.date():
        right = f"{end:%H:%M}"
    else:
        right = f"{MONTHS[end.month - 1]} {end.day}, {end:%H:%M}"
    return f"{left} to {right} KST"


def spark(values: list[float], top: float | None = None) -> str:
    if not values:
        return ""
    if len(values) < 2:
        text = ", ".join(str(value) for value in values)
        return ("<svg class=spark aria-hidden=true></svg>" +
                f"<details class=chart-values><summary>View chart values</summary><p>{text}</p></details>")
    hi = top if top is not None else max(max(values), 1e-9)
    w, h = 120, 32
    pts = [(i * w / (len(values) - 1), h - min(v, hi) / hi * (h - 2) - 1) for i, v in enumerate(values)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    text = ", ".join(str(value) for value in values)
    return (f"<svg class=spark aria-hidden=true viewBox='0 0 {w} {h}' preserveAspectRatio=none>"
            f"<polygon points='0,{h} {line} {w},{h}'/><polyline points='{line}'/></svg>"
            f"<details class=chart-values><summary>View chart values</summary><p>{text}</p></details>")


def strip(cells: list, now: float) -> str:
    start = datetime.fromtimestamp(now - HOURS * 3600, KST)
    labels = {"ok": "OK", "fail": "Failed", "": "Absent"}
    values = "".join(
        f"<li>{interval_label(start + timedelta(hours=i), start + timedelta(hours=i + 1))}: "
        f"{labels.get(cell, E(str(cell)))}</li>"
        for i, cell in enumerate(cells)
    )
    visual = "".join(
        f"<i class='{cell if cell in ('ok', 'fail') else ('none' if cell == '' else 'unknown')}'></i>"
        for cell in cells
    )
    return (f"<div class=strip aria-hidden=true>{visual}</div>"
            f"<details class=hour-values><summary>View hourly values</summary><ol>{values}</ol></details>")


def stack(data: dict) -> str:
    """Current setup: models per monitor, the agy (Gemini) lane and component versions."""
    agy, ver = data["agy"], data["versions"]
    o = ["<section class='report-section setup' id=current-setup><h2>Current setup</h2>"
         "<p class=section-note>Models, versions, gateway.db and agy</p>"
         "<table class=setup-table><thead><tr><th scope=col>Type</th><th scope=col>Value</th>"
         "<th scope=col>Monitors</th></tr></thead><tbody>"]
    for model, names in data["models"].items():
        o.append(f"<tr><td><b>Model</b></td><td class=mono>{E(model)}</td><td>{len(names)}</td></tr>")
    if not data["models"]:
        o.append("<tr><td><b>Models</b></td><td colspan=2>No samples</td></tr>")
    for name, chain in data["presets"].items():
        o.append(f"<tr><td><b>Preset: {E(name)}</b></td><td class=mono>{' → '.join(E(model) for model in chain)}</td><td></td></tr>")
    lane = ", ".join(data["agy_monitors"]) or "None"
    tone = " class=bad" if not agy.get("signed_in") else ""
    login = E(agy["login"][0]) if agy.get("login") else "Not signed in"
    o.append(f"<tr{tone}><td><b>Gemini (agy -p)</b></td><td>{login}<div class=dim>Procedure: {E(lane)}</div></td>"
             f"<td>{len(data['agy_monitors'])}</td></tr>")
    for kind, window, left in agy.get("quota", []):
        o.append(f"<tr><td><b>agy quota</b></td><td>{E(kind)} · {E(window)}</td><td>{E(left)}</td></tr>")
    if not agy.get("quota"):
        o.append("<tr><td><b>agy quota</b></td><td colspan=2>Unavailable</td></tr>")
    for name, value in ver.items():
        o.append(f"<tr><td><b>Version</b></td><td>{E(name)}</td><td>{E(value)}</td></tr>")
    o.append("</tbody></table></section>")
    return "".join(o)


def badge(sev: str) -> str:
    severity = str(sev or "").lower()
    label = severity.upper() or "INFO"
    tone = {"critical": "critical", "warning": "warning"}.get(severity, "info")
    return f"<span class='severity {tone}'>{E(label)}</span>"


def annotation_summary(annotations: dict) -> str:
    """Replace unapproved non-ASCII annotation text without exposing its original value."""
    summary = annotations.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return ""
    summary = summary.strip()
    if not summary.isascii():
        summary = "Summary provided. English version unavailable."
    return f"<p class=annotation>{E(summary)}</p>"


def alert_duration(alert: dict, now: float) -> str:
    try:
        since = datetime.fromisoformat(alert["activeAt"].replace("Z", "+00:00")).timestamp()
    except (KeyError, TypeError, ValueError):
        return "Unknown"
    return dur(now - since)


ALERT_TITLES = {
    "InstanceDown": "Scrape target down",
    "DiskSpaceLow": "Low disk space",
    "MemoryHigh": "Low available memory",
    "CpuHigh": "High CPU usage",
    "GajaewayUserServiceDown": "User service down",
    "TelegramCollectorDown": "Telegram collector down",
    "TelegramAlertdDown": "Alert process down",
    "TelegramLogStale": "Telegram log stale",
    "ListingResearchFeedFailing": "Research feed failed",
    "TrendingReleaseHeld": "Release delayed",
    "TelegramWebhookFailures": "Telegram webhook failures",
    "GajaewayWebhookFailures": "Gateway webhook failures",
    "HealthMetricsExporterStale": "Health metrics unavailable",
    "OciRestartRequired": "Restart required",
    "OciCoreSaturated": "Core utilization high",
    "DailyMonitorSilent": "Monitor has not completed",
    "MonitorFailuresDay": "Monitor failures",
    "QuartzUpdateFailed": "Quartz update failed",
    "SurfsharkKillSwitchInactive": "Kill switch inactive",
    "AkamaiAppUnitNotActive": "Trading service down",
    "AkamaiAppRestartStorm": "Trading service restart storm",
    "AkamaiTailscaleDown": "Trading host connection down",
}


def render(data: dict, now: float) -> str:
    alerts = [a for a in data["alerts"] if a.get("state") == "firing"]
    ours = [a for a in alerts if a["labels"].get("source") == "health"]
    other = [a for a in alerts if a["labels"].get("source") != "health"]
    services = {**by(data["services"], "service"), **by(data["procs"], "process")}
    down = sorted(k for k, v in services.items() if v < 1)
    last_ok = by(data["monitor_ok"], "monitor")
    monitors = data["monitors"]
    fails = {n: sum(c == "fail" for c in cells) for n, cells in monitors.items()}
    late = sorted(n for n in DAILY if n in last_ok and now - last_ok[n] > 26 * 3600)
    disk_free = float(data["disk"][0]["value"][1]) if data["disk"] else None
    targets = sorted((r["metric"].get("job", ""), float(r["value"][1])) for r in data["up"])
    sample_timestamps = [float(row["value"][0]) for key in INSTANT for row in data[key] if row.get("value")]
    sample_ts = max(sample_timestamps) if sample_timestamps else None
    required_series_missing = (
        not data["services"] or not data["procs"] or not data["up"] or not data["disk"] or not monitors
        or any(not data[name] for name in ("cpu", "core", "mem", "load"))
        or sample_ts is None or sample_ts <= 0
    )
    critical = bool(down or late or any(a["labels"].get("severity") == "critical" for a in ours))
    state = "bad" if critical else ("warn" if ours else ("partial" if required_series_missing else "ok"))
    title = {"ok": "All systems operational", "warn": "Degraded", "bad": "Action required", "partial": "Partial data"}[state]
    if state == "bad":
        status_text = "A service is down, a daily monitor is overdue, or a critical alert is active."
    elif state == "warn":
        status_text = f"{len(ours)} health alert{'s' if len(ours) != 1 else ''} active."
    elif state == "partial":
        status_text = "Some samples are unavailable. Measured values remain visible."
    else:
        status_text = "All required samples are available and no health alerts are active."
    if required_series_missing and state in {"bad", "warn"}:
        status_text += " Some samples are unavailable."
    service_count = f"{len(services) - len(down)} of {len(services)}" if services else "Unavailable"
    monitor_count = str(len(monitors)) if monitors else "Unavailable"
    alert_count = f"{len(ours)} health · {len(other)} other"
    coverage = "Partial" if required_series_missing else "Complete"
    sample_label = kst_timestamp(sample_ts) if sample_ts is not None and sample_ts > 0 else "Unavailable"
    window_start = datetime.fromtimestamp(now - HOURS * 3600, KST)
    window_end = datetime.fromtimestamp(now, KST)

    o = ["<div class=health-report>",
         f"<div class=lead><h1>System health</h1><p>KST sample: {sample_label}</p></div>",
         "<div class=spread><div>",
         f"<aside class='status {state}'><div><b class=st>{title}</b><p>{status_text}</p></div>"
         f"<dl class=status-facts><div><dt>Services</dt><dd>{service_count}</dd></div>"
         f"<div><dt>Monitors</dt><dd>{monitor_count}</dd></div>"
         f"<div><dt>Active alerts</dt><dd>{alert_count}</dd></div>"
         f"<div><dt>Data coverage</dt><dd>{coverage}</dd></div></dl></aside>",
         "<section class=report-section id=active-alerts><h2>Active alerts</h2>"
         "<p class=section-note>Prometheus · Alertmanager</p>"]
    if not alerts:
        o.append("<p class=empty>No active alerts.</p>")
    else:
        order = sorted(ours, key=lambda a: a["labels"].get("severity") != "critical") + other
        for a in order:
            lb = a["labels"]
            raw_name = str(lb.get("alertname") or "Unknown alert")
            name = ALERT_TITLES.get(raw_name, raw_name)
            name_id = f"<span class=alert-id>{E(raw_name)}</span>" if name != raw_name else ""
            target = lb.get("monitor") or lb.get("service") or lb.get("host") or lb.get("instance") or "Unknown target"
            source = lb.get("source") or lb.get("job") or "Unknown"
            source_badge = "" if lb.get("source") == "health" else f"<span class='badge source-badge'>Source: {E(str(source))}</span>"
            annotations = a.get("annotations")
            summary = annotation_summary(annotations if isinstance(annotations, dict) else {})
            o.append("<article class=alert-row><div class=alert-main>"
                     f"<div class=alert-heading>{badge(lb.get('severity', ''))}<b>{E(name)}</b>{name_id}</div>"
                     f"{source_badge}{summary}<p class=alert-target><span>Target</span> <code>{E(str(target))}</code></p>"
                     f"</div><div class=duration><span>Active for</span><time>{alert_duration(a, now)}</time></div></article>")
    o.append("</section></div><div><section class=report-section id=monitor-runs><h2>Monitor runs</h2>"
             f"<p class=section-note>Past 24 hours · {interval_label(window_start, window_end)}</p>")
    if not monitors:
        o.append("<p class=empty>No monitor samples. <a href=/health/>Reload</a></p>")
    else:
        for name in sorted(monitors, key=lambda n: (-fails[n], n not in DAILY, n)):
            cells = monitors[name]
            ok_count = sum(cell == "ok" for cell in cells)
            fail_count = sum(cell == "fail" for cell in cells)
            absent_count = sum(cell == "" for cell in cells)
            unknown_count = len(cells) - ok_count - fail_count - absent_count
            daily = "<span class=tag>Daily</span>" if name in DAILY else ""
            last_success = kst_timestamp(last_ok.get(name, 0))
            o.append(f"<article class=monitor><div class=monitor-heading><h3>{E(name)}</h3>{daily}</div>"
                     f"<p class=last-success>Last success: {last_success}</p>")
            if cells:
                o.append(strip(cells, now))
                o.append("<div class=run-counts>"
                         f"<span>{ok_count} OK</span><span class=fail-count>{fail_count} failed</span>"
                         f"<span class=absent-count>{absent_count} absent</span>")
                if unknown_count:
                    o.append(f"<span>{unknown_count} unknown</span>")
                o.append("</div>")
            else:
                o.append("<p class=empty>No samples. <a href=/health/>Reload</a></p>")
            o.append("</article>")
    o.append("</section></div></div>")

    cpu, core, mem, load = data["cpu"], data["core"], data["mem"], data["load"]
    current = lambda values: values[-1] if values else None  # noqa: E731

    def metric(label: str, value: str | None, unit: str, note: str, chart: str, tone: str = "") -> str:
        value_html = "Unavailable" if value is None else f"{E(value)}<small>{unit}</small>"
        content = chart if value is not None else "<p class=empty>No samples</p>"
        return (f"<div class='metric {tone}'><p class=metric-label>{E(label)}</p>"
                f"<p class=metric-value>{value_html}</p>{content}<p class=metric-note>{note}</p></div>")

    core_now = current(core)
    cpu_tone = "bad" if core_now is not None and core_now > 95 else ("warn" if core_now is not None and core_now > 80 else "")
    mem_now = current(mem)
    load_now = current(load)
    core_note = f"Maximum core {core_now:.0f}% · 24-hour peak {max(core):.0f}%" if core else "Maximum core unavailable · 24-hour peak unavailable"
    mem_note = f"24-hour peak {max(mem):.0f}% · 11 GB total" if mem else "24-hour peak unavailable · 11 GB total"
    load_note = f"2 cores · 24-hour peak {max(load):.2f}" if load else "2 cores · 24-hour peak unavailable"
    disk_chart = ""
    disk_value = None
    disk_note = "No samples"
    disk_tone = ""
    if disk_free is not None:
        disk_value = f"{100 - disk_free:.0f}"
        disk_used = min(100.0, max(0.0, 100 - disk_free))
        disk_note = f"Free {disk_free:.0f}% · 45 GB total"
        disk_chart = f"<div class=meter><i style='width:{disk_used:.0f}%'></i></div>"
        disk_tone = "bad" if disk_free < 20 else ""
    o.append("<section class=report-section id=metrics><h2>Metrics</h2>"
             "<p class=section-note>Host samples over the past 24 hours</p><div class=metrics-grid>")
    o.append(metric("CPU", f"{current(cpu):.0f}" if cpu else None, "%", core_note, spark(cpu, 100), cpu_tone))
    o.append(metric("Memory", f"{mem_now:.0f}" if mem_now is not None else None, "%", mem_note, spark(mem, 100),
                    "bad" if mem_now is not None and mem_now > 90 else ""))
    o.append(metric("Load (5 min)", f"{load_now:.2f}" if load_now is not None else None, "", load_note, spark(load),
                    "warn" if load_now is not None and load_now > 2 else ""))
    o.append(metric("Disk used", disk_value, "%", disk_note, disk_chart, disk_tone))
    o.append("</div></section>")

    o.append("<div class=systems-grid><section class=report-section id=services><h2>Services</h2>"
             "<p class=section-note>systemd and process checks</p><ul class=service-list>")
    if not services:
        o.append("<li class=empty>No samples. <a href=/health/>Reload</a></li>")
    for name, v in sorted(services.items()):
        o.append(f"<li class={'ok' if v >= 1 else 'bad'}><i aria-hidden=true></i><span>{E(name)}</span><em>{'running' if v >= 1 else 'down'}</em></li>")
    o.append("</ul></section><section class=report-section id=scrape-targets><h2>Scrape targets</h2>"
             "<p class=section-note>Prometheus</p><ul class=service-list>")
    if not targets:
        o.append("<li class=empty>No samples. <a href=/health/>Reload</a></li>")
    for job, v in targets:
        o.append(f"<li class={'ok' if v >= 1 else 'bad'}><i aria-hidden=true></i><span>{E(job or 'Unknown target')}</span><em>{'up' if v >= 1 else 'down'}</em></li>")
    o.append("</ul></section></div>")
    o.append(stack(data))
    o.append("<p class=foot>Sources: OCI Prometheus, gateway.db · Rules: infra/rules/health.rules.yml · "
             "Alerts go to the owner DM · Regenerated every five minutes.</p>")
    o.append("</div>")
    return "".join(o)


STYLE = """
.ai-page .health-report{--row:4px;font-variant-numeric:tabular-nums;min-width:0}
.ai-page .health-report .status{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:var(--s3);align-items:start;
  margin:0 0 var(--s3);padding:var(--s2);border-left:3px solid var(--primary);background:var(--surface)}
.ai-page .health-report .status.warn,.ai-page .health-report .status.partial{border-color:var(--warn)}
.ai-page .health-report .status.bad{border-color:var(--danger)}
.ai-page .health-report .status .st{font-size:var(--brand)}
.ai-page .health-report .status p{margin:var(--s1) 0 0}
.ai-page .health-report .status-facts{display:grid;grid-template-columns:repeat(2,minmax(7rem,1fr));gap:var(--s1) var(--s2);margin:0}
.ai-page .health-report .status-facts div{border-top:1px solid var(--line);padding-top:var(--s1)}
.ai-page .health-report .status-facts dt,.ai-page .health-report .section-note{color:var(--muted);font-size:var(--small)}
.ai-page .health-report .status-facts dd{margin:0;font-weight:700;overflow-wrap:anywhere}
.ai-page .health-report .report-section{min-width:0;margin:0 0 var(--s4)}
.ai-page .health-report .report-section h2{margin-top:0}
.ai-page .health-report .section-note{margin:0 0 var(--s2)}
.ai-page .health-report .empty{color:var(--muted);margin:var(--s2) 0}
.ai-page .health-report .alert-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:var(--s2);
  align-items:start;padding:var(--s2) 0;border-top:1px solid var(--line);min-width:0}
.ai-page .health-report .alert-main{min-width:0}
.ai-page .health-report .alert-heading{display:flex;align-items:baseline;gap:var(--s1);flex-wrap:wrap}
.ai-page .health-report .severity{font-size:var(--small);font-weight:700}
.ai-page .health-report .severity.critical{color:var(--danger)}
.ai-page .health-report .severity.warning{color:var(--warn)}
.ai-page .health-report .severity.info{color:var(--muted)}
.ai-page .health-report .alert-id,.ai-page .health-report .source-badge{font-size:var(--small);color:var(--muted)}
.ai-page .health-report .dim{color:var(--muted);font-size:var(--small)}
.ai-page .health-report .source-badge{display:inline-block;border:1px solid var(--line);border-radius:var(--radius);padding:0 var(--s1);margin-top:var(--s1)}
.ai-page .health-report .annotation{margin:var(--s1) 0;color:var(--muted);font-size:var(--small)}
.ai-page .health-report .alert-target{margin:var(--s1) 0 0;font-size:var(--small);overflow-wrap:anywhere}
.ai-page .health-report .alert-target span,.ai-page .health-report .duration span{color:var(--muted)}
.ai-page .health-report code,.ai-page .health-report .mono{font-family:ui-monospace,monospace;overflow-wrap:anywhere}
.ai-page .health-report .duration{display:grid;justify-items:end;white-space:nowrap;font-size:var(--small)}
.ai-page .health-report .duration time{font-weight:700}
.ai-page .health-report .monitor{min-width:0;padding:var(--s2) 0;border-top:1px solid var(--line)}
.ai-page .health-report .monitor-heading{display:flex;align-items:baseline;gap:var(--s2);flex-wrap:wrap}
.ai-page .health-report .monitor h3{margin:0;overflow-wrap:anywhere}
.ai-page .health-report .last-success,.ai-page .health-report .metric-note{margin:var(--s1) 0;color:var(--muted);font-size:var(--small)}
.ai-page .health-report .tag{border:1px solid var(--line);border-radius:var(--radius);padding:0 var(--s1);color:var(--muted);font-size:var(--small)}
.ai-page .health-report .strip{display:grid;grid-template-columns:repeat(24,minmax(0,1fr));gap:2px;min-width:0;margin:var(--s2) 0}
.ai-page .health-report .strip i{height:16px;background:var(--line)}
.ai-page .health-report .strip i.ok{background:var(--primary)}
.ai-page .health-report .strip i.fail{background:var(--danger)}
.ai-page .health-report .strip i.none{background:var(--line);opacity:.6}
.ai-page .health-report .strip i.unknown{background:var(--surface);border:1px solid var(--control)}
.ai-page .health-report .run-counts{display:flex;gap:var(--s2);flex-wrap:wrap;font-size:var(--small)}
.ai-page .health-report .fail-count{color:var(--danger)}
.ai-page .health-report .absent-count{color:var(--muted)}
.ai-page .health-report details{margin-top:var(--s1);border-top:1px solid var(--line)}
.ai-page .health-report summary{min-height:var(--hit);padding:var(--s1) 0;color:var(--primary);cursor:pointer}
.ai-page .health-report .hour-values ol{columns:2;column-gap:var(--s4);margin:0;padding-left:var(--s3);color:var(--muted);font-size:var(--small)}
.ai-page .health-report .hour-values li{break-inside:avoid;padding:var(--row) 0;overflow-wrap:anywhere}
.ai-page .health-report .hour-values li:nth-child(odd){background:var(--surface)}
.ai-page .health-report .metrics-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:var(--s2)}
.ai-page .health-report .metric{min-width:0;padding:var(--s2) 0;border-top:1px solid var(--line)}
.ai-page .health-report .metric.warn{border-top:2px solid var(--warn)}
.ai-page .health-report .metric.bad{border-top:2px solid var(--danger)}
.ai-page .health-report .metric-label{margin:0;color:var(--muted);font-size:var(--small)}
.ai-page .health-report .metric-value{margin:var(--s1) 0;font-size:var(--section);font-weight:700;line-height:1.2;overflow-wrap:anywhere}
.ai-page .health-report .metric-value small{margin-left:.2rem;color:var(--muted);font-size:var(--small)}
.ai-page .health-report .metric-note{min-height:3em}
.ai-page .health-report .spark{display:block;width:100%;height:34px}
.ai-page .health-report .spark polyline{fill:none;stroke:var(--primary);stroke-width:1.5;vector-effect:non-scaling-stroke}
.ai-page .health-report .spark polygon{fill:color-mix(in srgb,var(--primary) 14%,transparent);stroke:none}
.ai-page .health-report .chart-values,.ai-page .health-report .hour-values{color:var(--muted);font-size:var(--small)}
.ai-page .health-report .chart-values p{overflow-wrap:anywhere}
.ai-page .health-report .meter{height:8px;margin:var(--s2) 0;background:var(--line)}
.ai-page .health-report .meter i{display:block;height:100%;background:var(--primary)}
.ai-page .health-report .systems-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--s4)}
.ai-page .health-report .service-list{margin:0;padding:0;list-style:none}
.ai-page .health-report .service-list li{display:flex;align-items:center;gap:var(--s2);padding:var(--s1) 0;border-top:1px solid var(--line);min-width:0}
.ai-page .health-report .service-list li span{flex:1;overflow-wrap:anywhere}
.ai-page .health-report .service-list li em{font-style:normal;color:var(--muted);font-size:var(--small)}
.ai-page .health-report .service-list i{flex:0 0 .65rem;height:.65rem;border-radius:50%;background:var(--primary)}
.ai-page .health-report .service-list li.bad i{background:var(--danger)}
.ai-page .health-report .service-list li.bad em{color:var(--danger)}
.ai-page .health-report .setup-table{width:100%;table-layout:fixed;border-collapse:collapse}
.ai-page .health-report .setup-table th,.ai-page .health-report .setup-table td{padding:var(--s1) var(--s1) var(--s1) 0;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;overflow-wrap:anywhere}
.ai-page .health-report .setup-table th{color:var(--muted);font-size:var(--small);font-weight:500}
.ai-page .health-report .setup-table th:first-child,.ai-page .health-report .setup-table td:first-child{width:8rem}
.ai-page .health-report .setup-table th:last-child,.ai-page .health-report .setup-table td:last-child{width:7rem}
.ai-page .health-report .setup-table tr.bad td:first-child{border-left:3px solid var(--danger);padding-left:var(--s1)}
.ai-page .health-report .setup-table tr:last-child td{border-bottom:0}
.ai-page .health-report .foot{margin:var(--s4) 0 0;color:var(--muted);font-size:var(--small)}
@media(max-width:900px){
  .ai-page .health-report .status{grid-template-columns:1fr}
  .ai-page .health-report .metrics-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .ai-page .health-report .hour-values ol{columns:1}
}
@media(max-width:600px){
  .ai-page .health-report .alert-row{grid-template-columns:minmax(0,1fr)}
  .ai-page .health-report .duration{grid-template-columns:auto auto;justify-content:start;justify-items:start;gap:var(--s1)}
  .ai-page .health-report .systems-grid{grid-template-columns:1fr;gap:0}
  .ai-page .health-report .setup-table th:first-child,.ai-page .health-report .setup-table td:first-child{width:6rem}
  .ai-page .health-report .setup-table th:last-child,.ai-page .health-report .setup-table td:last-child{width:5rem}
}
@media(max-width:380px){.ai-page .health-report .metrics-grid{grid-template-columns:1fr}}
"""


def main() -> None:
    now = time.time()
    page = wrap("System health", "health/index", STYLE, render(collect(now), now))
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = OUT / ".index.html.tmp"
    tmp.write_text(page)
    tmp.chmod(0o644)
    tmp.replace(OUT / "index.html")


if __name__ == "__main__":
    main()

import importlib.util
import stat
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "status.py"
_SPEC = importlib.util.spec_from_file_location("seoyu_site_status", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
status = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(status)


@pytest.fixture
def metrics():
    return {
        "usage": {
            "runner_minutes": 12.5,
            "repositories_checked": 3,
            "workflow_runs": 8,
        },
        "health": {"healthy": 2, "degraded": 1, "unavailable": 0},
    }


def test_renders_only_approved_aggregate_values_and_fixed_labels(metrics):
    page = status.render_status(metrics)

    assert "12.50" in page
    assert "Repositories checked</dt><dd>3" in page
    assert "Workflow runs observed</dt><dd>8" in page
    assert 'Overall state: <span class="state">Degraded</span>' in page
    assert "<script" not in page.lower()
    assert "http://" not in page
    assert "https://" not in page
    assert "<title>Service status</title>" in page


def test_renders_an_empty_health_aggregate_as_no_service_data(metrics):
    metrics["health"] = {"healthy": 0, "degraded": 0, "unavailable": 0}

    page = status.render_status(metrics)
    assert 'Overall state: <span class="state">No service data</span>' in page


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update({"api_token": "synthetic-secret"}),
        lambda value: value["usage"].update({"account_id": 123}),
        lambda value: value["health"].update({"service_name": "private-label"}),
        lambda value: value["usage"].update({"filename": "private-report.html"}),
        lambda value: value["usage"].update({"runner_minutes": "synthetic-secret"}),
    ],
)
def test_rejects_unknown_fields_and_non_numeric_values_without_echoing(metrics, mutate):
    mutate(metrics)

    with pytest.raises(status.StatusInputError) as error:
        status.render_status(metrics)

    assert "synthetic-secret" not in str(error.value)
    assert "private-label" not in str(error.value)
    assert "private-report.html" not in str(error.value)


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("usage", "runner_minutes", -0.01),
        ("usage", "runner_minutes", -0.0),
        ("usage", "repositories_checked", -1),
        ("usage", "workflow_runs", True),
        ("usage", "workflow_runs", 1.0),
        ("usage", "runner_minutes", float("nan")),
        ("usage", "runner_minutes", float("inf")),
        ("usage", "runner_minutes", 1 << 54),
        ("health", "healthy", -1),
        ("health", "degraded", False),
    ],
)
def test_rejects_negative_non_finite_or_wrong_numeric_types(
    metrics, section, field, value
):
    metrics[section][field] = value

    with pytest.raises(status.StatusInputError):
        status.validate_metrics(metrics)


def test_requires_exact_nested_schema(metrics):
    metrics["usage"]["extra"] = 0

    with pytest.raises(status.StatusInputError):
        status.validate_metrics(metrics)


def test_rejects_aggregate_service_total_above_safe_integer(metrics):
    metrics["health"] = {
        "healthy": (1 << 53) - 1,
        "degraded": 1,
        "unavailable": 0,
    }

    with pytest.raises(status.StatusInputError):
        status.validate_metrics(metrics)


def _private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


@pytest.fixture(autouse=True)
def synthetic_source(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "_SOURCE_ROOT", _private_directory(tmp_path / "checkout"))


def test_stages_static_output_privately_outside_live_and_source_roots(
    tmp_path, metrics
):
    staging = _private_directory(tmp_path / "staging")
    live = tmp_path / "public"
    live.mkdir(mode=0o755)

    output = status.stage_status(metrics, staging, live)

    assert output == staging.resolve() / "index.html"
    assert output.is_file()
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert "12.50" in output.read_text(encoding="utf-8")
    assert not (live / "index.html").exists()


def test_refuses_path_traversal_without_writing_outside_stage(tmp_path, metrics):
    staging = _private_directory(tmp_path / "staging")
    live = tmp_path / "public"
    live.mkdir()
    escaped = staging / ".." / "outside"

    with pytest.raises(status.StatusStagingError):
        status.stage_status(metrics, escaped, live)

    assert not (tmp_path / "outside" / "index.html").exists()


def test_refuses_a_symlink_as_the_staging_directory(tmp_path, metrics):
    live = _private_directory(tmp_path / "public")
    staging_link = tmp_path / "staging-link"
    staging_link.symlink_to(live, target_is_directory=True)

    with pytest.raises(status.StatusStagingError):
        status.stage_status(metrics, staging_link, live)

    assert not (live / "index.html").exists()


def test_refuses_staging_inside_the_live_document_root(tmp_path, metrics):
    live = _private_directory(tmp_path / "public")

    with pytest.raises(status.StatusStagingError):
        status.stage_status(metrics, live, live)

    assert not (live / "index.html").exists()


def test_refuses_staging_with_group_or_other_permissions(tmp_path, metrics):
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o755)
    staging.chmod(0o755)
    live = tmp_path / "public"
    live.mkdir()

    with pytest.raises(status.StatusStagingError):
        status.stage_status(metrics, staging, live)

    assert list(staging.iterdir()) == []


def test_refuses_to_overwrite_an_existing_staged_page(tmp_path, metrics):
    staging = _private_directory(tmp_path / "staging")
    live = tmp_path / "public"
    live.mkdir()
    output = staging / "index.html"
    output.write_text("synthetic existing content", encoding="utf-8")

    with pytest.raises(status.StatusStagingError):
        status.stage_status(metrics, staging, live)

    assert output.read_text(encoding="utf-8") == "synthetic existing content"

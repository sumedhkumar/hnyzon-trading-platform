"""FR-M12-04: alert rules and the Grafana dashboard only reference metrics that really exist, and the dashboard is in sync with its generator."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

from app.platform.db.session import Database
from tests.stack_rig import make_rig

ROOT = Path(__file__).resolve().parents[2]
MONITORING = ROOT / "deploy" / "monitoring"
METRIC = re.compile(r"\bhnyzon_[a-z0-9_]+")
SUFFIXES = ("_bucket", "_count", "_sum", "_total", "_created")


def base(name: str) -> str:
    for suffix in SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


async def exposed_names(sqlite_db: Database, tmp_path: Path) -> set[str]:
    async with make_rig(sqlite_db, tmp_path) as rig:
        await rig.get("/api/v1/overview")  # touch a route so the HTTP series exist
        return {base(m.name) for m in rig.stack.metrics.registry.collect()}


async def test_every_alert_expression_uses_a_metric_the_application_exposes(
    sqlite_db: Database, tmp_path: Path
) -> None:
    known = await exposed_names(sqlite_db, tmp_path)
    rules = yaml.safe_load((MONITORING / "alerts.yml").read_text(encoding="utf-8"))
    alerts = [r for g in rules["groups"] for r in g["rules"]]
    assert len(alerts) >= 12 and all(
        a["labels"]["severity"] in ("warning", "critical") and a["annotations"]["summary"]
        for a in alerts
    )
    for alert in alerts:
        used = {base(n) for n in METRIC.findall(alert["expr"])}
        assert used and used <= known, f"{alert['alert']} uses unknown metric(s) {used - known}"
    names = {a["alert"] for a in alerts}
    assert {
        "OrderOutsideLimits",
        "KillSwitchSweepIncomplete",
        "ReconciliationNotClean",
        "ReasonChainsIncomplete",
        "CalibrationDrifting",
        "DecisionLatencyHigh",
    } <= names  # one per PRD KPI


async def test_every_dashboard_query_uses_a_metric_the_application_exposes(
    sqlite_db: Database, tmp_path: Path
) -> None:
    known = await exposed_names(sqlite_db, tmp_path)
    dashboard = json.loads(
        (MONITORING / "grafana" / "dashboards" / "hnyzon-safety.json").read_text(encoding="utf-8")
    )
    assert dashboard["uid"] == "hnyzon-safety" and len(dashboard["panels"]) >= 12
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            used = {base(n) for n in METRIC.findall(target["expr"])}
            assert used and used <= known, (
                f"panel '{panel['title']}' uses unknown metric(s) {used - known}"
            )
        assert panel["datasource"]["uid"] == "hnyzon-prom"


def test_the_dashboard_file_is_exactly_what_the_generator_produces() -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    import gen_dashboard

    on_disk = (MONITORING / "grafana" / "dashboards" / "hnyzon-safety.json").read_text(
        encoding="utf-8"
    )
    assert on_disk == gen_dashboard.render(), "run: uv run python scripts/gen_dashboard.py"


def test_prometheus_loads_the_rules_and_scrapes_the_api() -> None:
    config = yaml.safe_load((MONITORING / "prometheus.yml").read_text(encoding="utf-8"))
    assert config["rule_files"] == ["/etc/prometheus/alerts.yml"]
    assert config["scrape_configs"][0]["static_configs"][0]["targets"] == ["api:8000"]

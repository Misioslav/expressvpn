#!/usr/bin/env python3
"""Static validation tests for example/expressvpn-grafana-dashboard.json.

The tests use only the Python standard library and verify dashboard structure,
portability, PromQL hygiene, metric existence against files/metrics.cgi, layout
packing and the required Grafana variables/panels.
"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DASHBOARD_PATH = REPO_ROOT / "example" / "expressvpn-grafana-dashboard.json"
METRICS_CGI_PATH = REPO_ROOT / "files" / "metrics.cgi"

DASHBOARD = json.loads(DASHBOARD_PATH.read_text(encoding="utf-8"))
RAW_DASHBOARD = DASHBOARD_PATH.read_text(encoding="utf-8")
METRICS_CGI = METRICS_CGI_PATH.read_text(encoding="utf-8")

GRID_COLUMNS = 24
REQUIRED_NEW_METRICS = {
    "expressvpn_connection_state",
    "expressvpn_last_state_change_timestamp_seconds",
    "expressvpn_vpn_interface_mtu_bytes",
}


def iter_panels(panels=None):
    """Yield every panel, including panels nested inside collapsed rows."""
    for panel in DASHBOARD["panels"] if panels is None else panels:
        yield panel
        nested = panel.get("panels") or []
        if nested:
            yield from iter_panels(nested)


def data_panels():
    return [panel for panel in DASHBOARD["panels"] if panel.get("type") != "row"]


def all_targets():
    for panel in iter_panels():
        for target in panel.get("targets", []):
            yield panel, target


def exported_metrics():
    """Extract metric names emitted by files/metrics.cgi.

    Handles plain strings, f-strings, percent formatting and label-based lines
    by collecting every expressvpn_* identifier token in the script.
    """
    return set(re.findall(r"(?<![A-Za-z0-9_])expressvpn_[a-z0-9_]+", METRICS_CGI))


def referenced_metrics():
    names = set()
    for _panel, target in all_targets():
        names.update(re.findall(r"(?<![A-Za-z0-9_])expressvpn_[a-z0-9_]+", target.get("expr", "")))
    return names


def find_panel(title):
    for panel in iter_panels():
        if panel.get("title") == title:
            return panel
    raise AssertionError(f"panel not found: {title}")


def variable(name):
    for item in DASHBOARD["templating"]["list"]:
        if item.get("name") == name:
            return item
    raise AssertionError(f"template variable not found: {name}")


class DashboardValidationTests(unittest.TestCase):
    def test_valid_json_and_dashboard_metadata(self):
        self.assertIsInstance(DASHBOARD, dict)
        self.assertIsNone(DASHBOARD.get("id"), "dashboard id must be null for portable import")
        self.assertEqual(DASHBOARD.get("uid"), "expressvpn-overview")
        self.assertEqual(DASHBOARD.get("schemaVersion"), 42)
        self.assertEqual(DASHBOARD.get("graphTooltip"), 1)
        self.assertTrue(DASHBOARD.get("description"))
        self.assertTrue(DASHBOARD.get("title"))

    def test_panel_ids_are_unique_and_non_null(self):
        ids = [panel.get("id") for panel in iter_panels()]
        self.assertTrue(all(pid is not None for pid in ids), "all panels need an id")
        self.assertEqual(len(ids), len(set(ids)), f"duplicate panel ids: {ids}")
        self.assertTrue(all(isinstance(pid, int) and pid > 0 for pid in ids))

    def test_layout_is_valid_complete_and_has_no_overlaps(self):
        occupied = {}
        max_y = 0
        for panel in DASHBOARD["panels"]:
            pos = panel.get("gridPos")
            self.assertIsInstance(pos, dict, f"missing gridPos on {panel.get('title')}")
            x, y, w, h = (pos.get(key) for key in ("x", "y", "w", "h"))
            self.assertTrue(all(isinstance(v, int) for v in (x, y, w, h)), pos)
            self.assertGreater(w, 0)
            self.assertGreater(h, 0)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x + w, GRID_COLUMNS, f"panel exceeds grid: {panel.get('title')}")
            if panel.get("type") == "row" and panel.get("collapsed"):
                self.assertEqual(w, GRID_COLUMNS, "collapsed row must span the dashboard")
                continue
            for gy in range(y, y + h):
                for gx in range(x, x + w):
                    cell = (gx, gy)
                    self.assertNotIn(
                        cell, occupied,
                        f"overlap at {cell} between {occupied.get(cell)} and {panel.get('title')}",
                    )
                    occupied[cell] = panel.get("title")
            max_y = max(max_y, y + h)
        self.assertGreater(max_y, 0)
        holes = [
            (x, y)
            for y in range(max_y)
            for x in range(GRID_COLUMNS)
            if (x, y) not in occupied
        ]
        self.assertEqual(holes[:10], [], f"layout contains {len(holes)} empty grid cells")

    def test_datasource_variable_is_portable_without_hardcoded_uid(self):
        var = variable("datasource")
        self.assertEqual(var.get("type"), "datasource")
        self.assertEqual(var.get("query"), "prometheus")
        current = var.get("current") or {}
        self.assertFalse(current.get("value"), "datasource current value must not be hardcoded")
        self.assertNotIn("bewlx0aj5nsaoa", RAW_DASHBOARD)
        self.assertIsNone(
            re.search(r'"type"\s*:\s*"datasource"[^}]*"value"\s*:\s*"[A-Za-z0-9_-]{8,}"', RAW_DASHBOARD),
            "hardcoded datasource UID found in templating",
        )
        for panel, target in all_targets():
            self.assertEqual(target.get("datasource", {}).get("uid"), "$datasource")
            self.assertEqual(panel.get("datasource", {}).get("uid"), "$datasource")

    def test_job_and_instance_variables_exist_and_filter_all_queries(self):
        for name in ("job", "instance"):
            var = variable(name)
            self.assertEqual(var.get("type"), "query")
            self.assertEqual(var.get("datasource", {}).get("uid"), "$datasource")
            query = var.get("query")
            query_text = query.get("query") if isinstance(query, dict) else str(query)
            self.assertIn("label_values(expressvpn_connection_status", query_text)
            self.assertIn(name, query_text)
        instance_query = variable("instance")["query"]
        instance_query_text = (
            instance_query.get("query") if isinstance(instance_query, dict) else str(instance_query)
        )
        self.assertIn('job="$job"', instance_query_text)
        for panel, target in all_targets():
            expr = target.get("expr", "")
            self.assertIn('job="$job"', expr, f"{panel.get('title')} target lacks job filter")
            self.assertIn('instance="$instance"', expr, f"{panel.get('title')} target lacks instance filter")

    def test_referenced_metrics_exist_in_exporter(self):
        exported = exported_metrics()
        self.assertGreaterEqual(len(exported), 20)
        referenced = referenced_metrics()
        missing = sorted(referenced - exported)
        self.assertEqual(missing, [], f"dashboard references metrics not exported: {missing}")
        self.assertTrue(
            REQUIRED_NEW_METRICS.issubset(referenced),
            f"missing newly used metrics: {sorted(REQUIRED_NEW_METRICS - referenced)}",
        )
        self.assertNotIn("expressvpn_network_rx_bytes_per_second", referenced)
        self.assertNotIn("expressvpn_network_tx_bytes_per_second", referenced)

    def test_queries_avoid_irate_and_fixed_windows(self):
        for panel, target in all_targets():
            expr = target.get("expr", "")
            self.assertNotIn("irate(", expr, f"irate() used in {panel.get('title')}")
            self.assertIsNone(
                re.search(r"\[\s*1h\s*\]", expr),
                f"fixed [1h] window used in {panel.get('title')}",
            )
            if "rate(" in expr:
                self.assertIn("$__rate_interval", expr, f"rate() without $__rate_interval in {panel.get('title')}")
            if panel.get("title") in {"State Changes", "Connect Attempts", "Connect Failures"}:
                self.assertIn("$__range", expr)
                self.assertIn("round(increase(", expr)

    def test_instant_queries_for_info_and_stat_panels(self):
        for panel, target in all_targets():
            expr = target.get("expr", "")
            if panel.get("type") == "stat" or "_info" in expr:
                self.assertIs(
                    target.get("instant"), True,
                    f"{panel.get('title')} target should set instant:true",
                )
            if panel.get("type") == "timeseries":
                self.assertIsNot(target.get("instant"), True, f"timeseries {panel.get('title')} should be ranged")

    def test_required_rows_descriptions_and_panel_count(self):
        rows = [panel for panel in DASHBOARD["panels"] if panel.get("type") == "row"]
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            [row["title"] for row in rows],
            ["Overview & Status", "Connection & Interface Details", "Traffic", "Stability & Errors"],
        )
        for panel in iter_panels():
            description = panel.get("description")
            self.assertTrue(isinstance(description, str) and description.strip(),
                            f"panel missing description: {panel.get('title')}")
        self.assertGreaterEqual(len(data_panels()), 13)
        self.assertLessEqual(len(data_panels()), 16)
        self.assertEqual(
            {panel.get("type") for panel in data_panels()},
            {"stat", "table", "timeseries", "state-timeline"},
        )

    def test_visual_thresholds_mappings_and_units(self):
        status = find_panel("Connection Status")
        mapping = status["fieldConfig"]["defaults"]["mappings"][0]["options"]
        self.assertEqual(mapping["0"]["color"], "red")
        self.assertEqual(mapping["1"]["color"], "green")
        self.assertEqual(
            [(step["value"], step["color"]) for step in status["fieldConfig"]["defaults"]["thresholds"]["steps"]],
            [(0, "red"), (1, "green")],
        )

        failures = find_panel("Connect Failures")
        failure_steps = failures["fieldConfig"]["defaults"]["thresholds"]["steps"]
        self.assertIn({"color": "red", "value": 1}, failure_steps)
        for title in ("State Changes", "Connect Attempts", "Connect Failures"):
            panel = find_panel(title)
            self.assertEqual(panel["fieldConfig"]["defaults"].get("decimals"), 0)
            self.assertEqual(panel["targets"][0]["instant"], True)

        for title in ("VPN IP", "Public IP"):
            panel = find_panel(title)
            # The exported sample value is always 1, so label-derived field names
            # must be colored via field overrides rather than value mappings.
            overrides = panel["fieldConfig"].get("overrides", [])
            self.assertTrue(
                any(override.get("matcher", {}).get("options") == "Unknown" for override in overrides),
                f"{title} lacks Unknown label color override",
            )
            self.assertTrue(
                any(override.get("matcher", {}).get("id") == "byRegexp" for override in overrides),
                f"{title} lacks empty label color override",
            )
            self.assertEqual(panel["options"].get("textMode"), "name")
            self.assertTrue(panel["targets"][0].get("legendFormat"))

        for title, unit in (
            ("VPN Bandwidth", "Bps"),
            ("VPN Packet Rate", "pps"),
            ("Transfer Volume", "bytes"),
            ("VPN Uptime", "dtdurations"),
            ("Last State Change", "dtdurations"),
            ("Errors & Drops Rate", "pps"),
        ):
            self.assertEqual(find_panel(title)["fieldConfig"]["defaults"].get("unit"), unit)

        errors = find_panel("Errors & Drops Rate")
        self.assertEqual(errors["fieldConfig"]["defaults"]["custom"]["lineInterpolation"], "linear")
        self.assertEqual(errors["options"]["tooltip"]["mode"], "multi")
        self.assertGreaterEqual(len(errors["targets"]), 4)

        interface = find_panel("VPN Interface")
        self.assertEqual(len(interface["targets"]), 3)
        interface_exprs = " ".join(target["expr"] for target in interface["targets"])
        for metric in ("expressvpn_vpn_interface_up", "expressvpn_vpn_interface_info",
                       "expressvpn_vpn_interface_mtu_bytes"):
            self.assertIn(metric, interface_exprs)


if __name__ == "__main__":
    unittest.main()

"""Example tests for the AST Boundary_Check rules (Requirement 20).

Fixture modules with deliberate violations are string literals written into a
temporary tree, never ``.py`` files in the repository (steering: boneyard-testing).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from core_engine.boundary.check import Violation, run_boundary_check

GATE_BASE = (
    "from typing import final\n"
    "def core_rule(f):\n"
    "    return f\n"
    "class BasePolicyGate:\n"
    "    @final\n"
    "    def validate_action(self, a, w): ...\n"
    "    @core_rule\n"
    "    def _rule_edge_locked(self, a, w): ...\n"
    "    def check_domain_rules(self, a, w): ...\n"
)

BASE_TREE = {
    "skeleton-core/core_engine/__init__.py": "",
    "skeleton-core/core_engine/gate/__init__.py": "from .base_policy_gate import BasePolicyGate\n",
    "skeleton-core/core_engine/gate/base_policy_gate.py": GATE_BASE,
    "skeleton-core/core_engine/scenarios/__init__.py": "",
    "skeleton-core/edge_nodes/mavlink_bridge/__init__.py": "",
    "app1-yard-dispatcher/yard_dispatcher/__init__.py": "",
    "app2-drone-dfr-utm/drone_dfr_utm/__init__.py": "",
}


def _check(tmp_path: Path, extra: dict[str, str]) -> list[Violation]:
    for rel, text in {**BASE_TREE, **extra}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return run_boundary_check(tmp_path)


def _summary(violations: list[Violation]) -> set[tuple[str, str, int]]:
    return {(v.rule, v.path, v.line) for v in violations}


def test_clean_tree_has_no_violations(tmp_path: Path) -> None:
    assert _check(tmp_path, {}) == []


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("import aiomqtt\n", 1),
        ("x = 1\nfrom paho.mqtt import client\n", 2),
        ("from core_engine import mqtt\n", 1),
        ("import importlib\nimportlib.import_module('gmqtt')\n", 2),
        ("TOPIC = 'fleet/units/unit1/cmd'\n", 1),
        ("def t(u):\n    return f'fleet/sectors/{u}/cmd'\n", 2),
        ("def t(u):\n    return 'fleet/units/' + u + '/cmd'\n", 2),
    ],
)
def test_app_mqtt(tmp_path: Path, source: str, line: int) -> None:
    rel = "app1-yard-dispatcher/yard_dispatcher/bad.py"
    violations = _check(tmp_path, {rel: source})
    assert ("APP_MQTT", rel, line) in _summary(violations)


def test_app_mqtt_publish_call_through_client(tmp_path: Path) -> None:
    rel = "app2-drone-dfr-utm/drone_dfr_utm/bad.py"
    source = (
        "import aiomqtt\n"
        "async def go():\n"
        "    async with aiomqtt.Client('h') as client:\n"
        "        await client.publish('t', b'')\n"
    )
    assert ("APP_MQTT", rel, 4) in _summary(_check(tmp_path, {rel: source}))


def test_app_telemetry_topic_is_allowed(tmp_path: Path) -> None:
    rel = "app1-yard-dispatcher/yard_dispatcher/ok.py"
    source = "T = 'fleet/units/unit1/telemetry'\nbus = object()\nbus.publish = print\n"
    assert _check(tmp_path, {rel: source}) == []


def test_core_imports_app(tmp_path: Path) -> None:
    rel = "skeleton-core/core_engine/plugin.py"
    source = (
        "import importlib\n"
        "def load():\n"
        "    from yard_dispatcher.plugin import P\n"
        "    return importlib.import_module('drone_dfr_utm.plugin')\n"
    )
    assert _summary(_check(tmp_path, {rel: source})) == {
        ("CORE_IMPORTS_APP", rel, 3),
        ("CORE_IMPORTS_APP", rel, 4),
    }


def test_cross_app_import(tmp_path: Path) -> None:
    rel1 = "app1-yard-dispatcher/yard_dispatcher/a.py"
    rel2 = "app2-drone-dfr-utm/drone_dfr_utm/b.py"
    violations = _check(
        tmp_path, {rel1: "import drone_dfr_utm.gate\n", rel2: "from yard_dispatcher import x\n"}
    )
    assert _summary(violations) == {("APP_CROSS_IMPORT", rel1, 1), ("APP_CROSS_IMPORT", rel2, 1)}


def test_gate_override_direct_and_through_intermediate(tmp_path: Path) -> None:
    rel = "app1-yard-dispatcher/yard_dispatcher/gate.py"
    source = (
        "from core_engine.gate import BasePolicyGate as B\n"
        "class Mid(B):\n"
        "    def check_domain_rules(self, a, w): ...\n"
        "class PTC(Mid):\n"
        "    def _rule_edge_locked(self, a, w): ...\n"
        "class Other(B):\n"
        "    validate_action = None\n"
    )
    violations = _check(tmp_path, {rel: source})
    assert _summary(violations) == {("GATE_OVERRIDE", rel, 5), ("GATE_OVERRIDE", rel, 7)}
    details = {v.detail for v in violations}
    assert "PTC overrides BasePolicyGate._rule_edge_locked" in details
    assert "Other overrides BasePolicyGate.validate_action" in details


def test_gate_override_through_other_app_module(tmp_path: Path) -> None:
    files = {
        "app2-drone-dfr-utm/drone_dfr_utm/base.py": (
            "import core_engine.gate.base_policy_gate as bpg\n"
            "class Mid(bpg.BasePolicyGate):\n"
            "    pass\n"
        ),
        "app2-drone-dfr-utm/drone_dfr_utm/gate.py": (
            "from .base import Mid\nclass UTM(Mid):\n    def _result(self): ...\n"
        ),
    }
    violations = _check(tmp_path, files)
    assert _summary(violations) == {
        ("GATE_OVERRIDE", "app2-drone-dfr-utm/drone_dfr_utm/gate.py", 3)
    }


def test_publisher_private(tmp_path: Path) -> None:
    rel = "app1-yard-dispatcher/yard_dispatcher/p.py"
    source = (
        "from core_engine.publishing.command_publisher import _digest\n"
        "from core_engine.publishing import command_publisher as cp\n"
        "from core_engine.publishing.command_publisher import CommandPublisher\n"
        "x = cp._published\n"
        "pub = CommandPublisher()\n"
        "y = pub._lock\n"
        "z = CommandPublisher.__name__\n"
    )
    assert _summary(_check(tmp_path, {rel: source})) == {
        ("PUBLISHER_PRIVATE", rel, 1),
        ("PUBLISHER_PRIVATE", rel, 4),
        ("PUBLISHER_PRIVATE", rel, 6),
    }


def test_bridge_publish(tmp_path: Path) -> None:
    pub = "skeleton-core/edge_nodes/mavlink_bridge/publisher.py"
    link = "skeleton-core/edge_nodes/mavlink_bridge/unit_link.py"
    files = {
        pub: (
            "class BridgeTelemetryEventPublisher:\n"
            "    def publish_event(self, c, uid, p):\n"
            "        c.publish(f'fleet/units/{uid}/event', p)\n"
            "    def bad(self, c, uid, p):\n"
            "        c.publish(topic=f'fleet/units/{uid}/cmd', payload=p)\n"
            "def outside(c):\n"
            "    c.publish('fleet/units/unit1/event', b'')\n"
        ),
        link: "def go(c, pub):\n    pub.publish_telemetry(1)\n    c.publish('t', b'')\n",
    }
    assert _summary(_check(tmp_path, files)) == {
        ("BRIDGE_PUBLISH", pub, 5),
        ("BRIDGE_PUBLISH", pub, 7),
        ("BRIDGE_PUBLISH", link, 3),
    }


def test_runner_isolation(tmp_path: Path) -> None:
    rel = "skeleton-core/core_engine/scenarios/runner.py"
    source = (
        "from .actions import Reset\n"
        "from core_engine.scenarios import actions\n"
        "from core_engine import clock, world_state\n"
        "from ..actions import ToolSpec\n"
        "from .. import agent\n"
        "import core_engine.publishing.command_publisher\n"
        "import paho.mqtt.client\n"
        "def f(t):\n"
        "    t.publish('x', b'')\n"
    )
    assert _summary(_check(tmp_path, {rel: source})) == {
        ("RUNNER_ISOLATION", rel, 4),
        ("RUNNER_ISOLATION", rel, 5),
        ("RUNNER_ISOLATION", rel, 6),
        ("RUNNER_ISOLATION", rel, 7),
        ("RUNNER_ISOLATION", rel, 9),
    }


def test_unparseable_module_is_reported(tmp_path: Path) -> None:
    rel = "skeleton-core/core_engine/broken.py"
    violations = _check(tmp_path, {rel: "def broken(:\n"})
    assert [(v.rule, v.path) for v in violations] == [("PARSE_ERROR", rel)]


def test_excluded_directories_are_skipped(tmp_path: Path) -> None:
    files = {
        "app1-yard-dispatcher/.venv/lib/x.py": "import aiomqtt\n",
        "app1-yard-dispatcher/build/x.py": "import aiomqtt\n",
        "skeleton-core/ui_components/web/node_modules/x.py": "import yard_dispatcher\n",
    }
    assert _check(tmp_path, files) == []

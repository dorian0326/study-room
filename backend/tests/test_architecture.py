"""架构测试（ADR-11）：依赖规则自动检查，进入 CI。

以 import 扫描强制模块边界：纪律处罚唯一入口、booking 只发布事件、
门禁经防腐层、平台层不依赖业务、报表只读、服务层无循环依赖。
API 层直连 ORM 为历史基线，采用棘轮（ratchet）方式：存量文件列入
基线清单，新增文件不得再直连 ORM，存量逐步清零。
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

# 存量 API 文件直连 ORM 的基线清单（棘轮：只许减少，不许新增）。
API_ORM_BASELINE = {
    "admin_config.py",
    "admin_seats.py",
    "admin_users.py",
    "admin_violations.py",
    "auth.py",
    "gate.py",
    "ops_logs.py",
    "ops_system.py",
    "reports.py",
    "reservations.py",
    "waitlist.py",
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _source(relative: str) -> str:
    return (APP / relative).read_text(encoding="utf-8")


def test_discipline_penalty_only_in_violations_module():
    """纪律累计与处罚计算只允许出现在 discipline 入口（ADR-12）。"""
    for relative in ("services/reservations.py", "services/waitlist.py", "services/gate.py"):
        source = _source(relative)
        assert "penalty_base_threshold" not in source, relative
        assert "penalty_days_per_tier" not in source, relative


def test_booking_publishes_events_not_notification_rows():
    """booking 不得直接写 Notification 表，只能发布 Outbox 事件（ADR-13）。"""
    for relative in ("services/reservations.py", "services/waitlist.py"):
        imports = _imports(APP / relative)
        assert not any(name.endswith(".Notification") for name in imports), relative


def test_gate_adapters_do_not_depend_on_booking():
    """门禁适配器不得依赖预约服务，业务核心只消费到达证据（ADR-14）。"""
    imports = _imports(APP / "services/gate_port.py")
    assert not any("reservations" in name or "waitlist" in name for name in imports)
    assert "ArrivalEvidence" in _source("services/gate.py")


def test_platform_outbox_has_no_business_dependency():
    imports = _imports(APP / "services/outbox.py")
    business = ("reservations", "violations", "waitlist", "gate")
    assert not any(any(word in name for word in business) for name in imports)


def test_reporting_is_read_only():
    source = _source("api/reports.py")
    for forbidden in ("session.add(", "session.delete(", ".commit()"):
        assert forbidden not in source


def test_api_orm_access_does_not_grow():
    offenders = {
        path.name
        for path in (APP / "api").glob("*.py")
        if any(name.startswith("app.models") for name in _imports(path))
    }
    assert offenders <= API_ORM_BASELINE, f"新增 API 直连 ORM：{offenders - API_ORM_BASELINE}"


def test_service_layer_has_no_cycles():
    graph: dict[str, set[str]] = {}
    for path in (APP / "services").glob("*.py"):
        deps = set()
        for name in _imports(path):
            if name.startswith("app.services."):
                dep = name.split(".")[2]
                if dep != path.stem:
                    deps.add(dep)
        graph[path.stem] = deps
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(node: str, trail: list[str]) -> None:
        assert node not in visiting, f"服务层循环依赖：{' -> '.join(trail + [node])}"
        if node in done:
            return
        visiting.add(node)
        for dep in graph.get(node, set()):
            visit(dep, trail + [node])
        visiting.discard(node)
        done.add(node)

    for node in graph:
        visit(node, [])

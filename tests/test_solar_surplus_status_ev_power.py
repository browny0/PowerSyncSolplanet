"""Status/recommendation views must add the EV's own draw back into surplus."""

import ast
import asyncio
import copy
import logging
from pathlib import Path
from types import SimpleNamespace

INIT = Path(__file__).parents[1] / "custom_components/power_sync/__init__.py"


def test_no_view_computes_surplus_with_a_hardcoded_zero_ev_draw():
    calls = [
        node for node in ast.walk(ast.parse(INIT.read_text()))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "_calculate_solar_surplus"
    ]
    assert calls
    for call in calls:
        ev_arg = call.args[1] if len(call.args) > 1 else None
        assert not (isinstance(ev_arg, ast.Constant) and ev_arg.value == 0), ast.unparse(call)


def test_views_keep_the_coordinator_home_load_basis():
    """Adding the car's draw back is only right when load includes it.

    Tesla/Sigenergy coordinators publish ``home_load_basis="excludes_ev"``;
    dropping it made the direct method subtract the car twice (8 kW solar,
    1 kW house, 7 kW car read 13.5 kW available instead of 6.5 kW). Both
    views read the site through the shared builder, which keeps the basis.
    """
    import importlib.util

    tree = ast.parse(INIT.read_text())
    for name in ("SolarSurplusStatusView", "PriceRecommendationView"):
        view = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
        dicts = [
            value
            for node in ast.walk(view)
            if isinstance(node, ast.Assign)
            and any(getattr(t, "id", None) == "live_status" for t in node.targets)
            for value in ast.walk(node.value)
            if isinstance(value, ast.Dict)
        ]
        assert dicts, name
        for value in dicts:
            keys = {k.value for k in value.keys if isinstance(k, ast.Constant)}
            assert "home_load_basis" in keys, name
        reads = [

            node for node in ast.walk(view)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_surplus_view_site"
        ]
        assert len(reads) == 4, name  # tesla, sigenergy, sungrow, foxess

    path = INIT.parent / "automations" / "live_status.py"
    spec = importlib.util.spec_from_file_location("live_status_basis_test", path)
    live_status_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live_status_module)
    for basis in ("excludes_ev", "includes_ev"):
        status = live_status_module.coordinator_data_to_ev_live_status({
            "solar_power": 8.0, "load_power": 1.0, "grid_power": 0.0,
            "battery_power": 0.0, "ev_power": 7.0, "home_load_basis": basis,
        })
        assert status["home_load_basis"] == basis


def test_solar_status_uses_normalized_solplanet_telemetry_and_ev_power():
    import importlib.util
    from datetime import datetime, timezone

    tree = ast.parse(INIT.read_text())
    view = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SolarSurplusStatusView"
    )
    method = copy.deepcopy(next(
        node for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
    ))
    method.returns = None
    for arg in method.args.args:
        arg.annotation = None

    class StripImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return None

    method = StripImports().visit(method)
    module = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    entry = SimpleNamespace(entry_id="entry")
    coordinator = SimpleNamespace(
        last_update_success=True,
        last_update_success_time=datetime.now(timezone.utc),
        update_interval=None,
        data={
            "telemetry_ready": True,
            "solar_power": 7.3,
            "grid_power": -0.5,
            "battery_power": -0.5,
            "load_power": 1.0,
            "battery_level": 37.0,
            "home_load_basis": "excludes_ev",
        },
    )
    entry_data = {"solplanet_coordinator": coordinator}
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda _: [entry]),
        data={"power_sync": {"entry": entry_data}},
    )
    path = INIT.parent / "automations" / "live_status.py"
    spec = importlib.util.spec_from_file_location("solplanet_live_status_test", path)
    live_status_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live_status_module)
    live_status, configured = live_status_module.site_live_status(entry_data)
    assert configured is True
    assert live_status is not None
    actions_path = INIT.parent / "automations" / "actions.py"
    actions_tree = ast.parse(actions_path.read_text())
    get_live_status = copy.deepcopy(next(
        node for node in actions_tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_get_tesla_live_status"
    ))
    get_live_status.returns = None
    for arg in get_live_status.args.args:
        arg.annotation = None
    get_live_status = StripImports().visit(get_live_status)
    live_namespace = {
        "DOMAIN": "power_sync",
        "dt_util": SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
        "site_live_status": live_status_module.site_live_status,
    }
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[get_live_status], type_ignores=[])),
            str(actions_path),
            "exec",
        ),
        live_namespace,
    )
    calculations = []

    def calculate(status, ev_power, config):
        calculations.append((status, ev_power, config))
        return 1.0

    namespace = {
        "DOMAIN": "power_sync",
        "_dynamic_ev_state": {},
        "_calculate_solar_surplus": calculate,
        "_get_tesla_live_status": live_namespace["_get_tesla_live_status"],
        "get_stored_solar_surplus_config": lambda _: {"surplus_calculation": "direct"},
        "_get_ev_vehicle_status": lambda *_: {"ev_power_kw": 2.0, "ev_soc": 70},
        "web": SimpleNamespace(json_response=lambda data, **_: data),
    }
    exec(compile(module, str(INIT), "exec"), namespace)
    result = asyncio.run(namespace["get"](SimpleNamespace(_hass=hass), None))

    assert result["success"] is True
    assert result["solar_power_kw"] == 7.3
    assert result["battery_soc"] == 37.0
    assert calculations == [(live_status, 2.0, {"surplus_calculation": "direct"})]


def test_price_recommendation_uses_solplanet_site_and_rejects_missing_telemetry():
    import importlib.util

    tree = ast.parse(INIT.read_text())
    view = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "PriceRecommendationView"
    )
    method = copy.deepcopy(next(
        node for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
    ))

    class StripImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return None

    method = StripImports().visit(method)
    path = INIT.parent / "automations" / "live_status.py"
    spec = importlib.util.spec_from_file_location("price_live_status_test", path)
    live_status_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live_status_module)
    coordinator = SimpleNamespace(
        last_update_success=True,
        data={
            "telemetry_ready": True, "solar_power": 7.3, "grid_power": -2.0,
            "battery_power": -3.0, "load_power": 2.3, "battery_level": 75,
            "home_load_basis": "excludes_ev",
        },
    )
    entry_data = {"solplanet_coordinator": coordinator}
    entry = SimpleNamespace(entry_id="entry", options={}, data={})
    hass = SimpleNamespace(
        data={"power_sync": {"entry": entry_data}},
        config_entries=SimpleNamespace(async_domains=lambda: []),
    )
    calculations = []

    async def get_live_status(_hass, _entry):
        return live_status_module.site_live_status(entry_data)[0]

    def calculate(status, ev_power, config):
        calculations.append((status, ev_power, config))
        return 4.5

    namespace = {
        "DOMAIN": "power_sync",
        "CONF_ELECTRICITY_PROVIDER": "electricity_provider",
        "BYD_INTEGRATION": "byd",
        "_LOGGER": logging.getLogger(__name__),
        "_get_tesla_live_status": get_live_status,
        "known_home_battery_soc": live_status_module.known_home_battery_soc,
        "get_stored_solar_surplus_config": lambda _: {"method": "direct"},
        "get_solar_surplus_min_battery_soc": lambda _: 50,
        "_get_ev_vehicle_status": lambda *_: {"ev_power_kw": 2.0},
        "_calculate_solar_surplus": calculate,
        "get_price_recommendation": lambda **kwargs: {"surplus_kw": kwargs["surplus_kw"]},
        "web": SimpleNamespace(
            json_response=lambda data, **kwargs: (data, kwargs.get("status", 200))
        ),
    }
    exec(
        compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), str(INIT), "exec"),
        namespace,
    )
    obj = SimpleNamespace(_hass=hass, _config_entry=entry)
    result, status = asyncio.run(namespace["get"](obj, None))
    assert status == 200
    assert result["surplus_kw"] == 4.5
    assert result["battery_soc"] == 75
    assert calculations[0][0]["solar_power"] == 7300
    assert calculations[0][0]["home_load_basis"] == "excludes_ev"
    assert calculations[0][1] == 2.0

    coordinator.last_update_success = False
    result, status = asyncio.run(namespace["get"](obj, None))
    assert status == 503
    assert result["success"] is False
    coordinator.last_update_success = True
    coordinator.data["battery_level"] = None
    result, status = asyncio.run(namespace["get"](obj, None))
    assert status == 503
    assert result["success"] is False

# MCX & Stock Options Trading — Node Map
Generated: 2026-12-18 15:35 IST | Active Python modules: 42

## Authoritative Runtime
- LaunchAgent: `gui/501/com.titanium.mcx.paper` (`ops/com.titanium.mcx.paper.plist`)
- Unified Bot + Dashboard Entrypoint: `daemon.py` (`ExpansionDaemon` -> `dashboard/paper_dashboard.py` on `127.0.0.1:8501`)
- Dynamic Protobuf Load: `feed/v3_feed.py:_load_pb2_readonly()` -> `feed/MarketDataFeed_pb2.py`

## Module Inventory & Local Dependencies
- **`core/__init__.py`** — deps: none | top-level defs: 0
- **`core/clock.py`** — deps: `core` | top-level defs: 14
- **`core/config.py`** — deps: `trading_params` | top-level defs: 17
- **`core/io_utils.py`** — deps: none | top-level defs: 13
- **`core/models.py`** — deps: none | top-level defs: 17
- **`daemon.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics`, `dashboard.paper_dashboard`, `execution.execution_engine`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `feed.upstox_broker_api`, `feed.v3_feed`, `shadow.shadow_evaluator`, `shadow.shadow_lab`, `strategy`, `strategy.strategy_engine` | top-level defs: 8
- **`dashboard/__init__.py`** — deps: none | top-level defs: 0
- **`dashboard/analytics.py`** — deps: `core` | top-level defs: 29
- **`dashboard/filter_governance.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics` | top-level defs: 29
- **`dashboard/paper_dashboard.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics`, `dashboard.filter_governance`, `execution.execution_engine`, `execution.risk_manager`, `shadow.shadow_lab`, `strategy` | top-level defs: 106
- **`execution/__init__.py`** — deps: none | top-level defs: 0
- **`execution/execution_engine.py`** — deps: `core`, `core.io_utils` | top-level defs: 5
- **`execution/position_manager.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `strategy` | top-level defs: 5
- **`execution/risk_manager.py`** — deps: `core`, `execution.execution_engine`, `strategy` | top-level defs: 1
- **`feed/MarketDataFeed_pb2.py`** — deps: none | top-level defs: 1
- **`feed/__init__.py`** — deps: none | top-level defs: 0
- **`feed/instrument_resolver.py`** — deps: `core`, `core.clock`, `core.io_utils` | top-level defs: 4
- **`feed/market_data.py`** — deps: `core` | top-level defs: 10
- **`feed/upstox_broker_api.py`** — deps: `core`, `core.io_utils`, `feed.v3_feed` | top-level defs: 4
- **`feed/v3_feed.py`** — deps: `core`, `core.clock`, `core.io_utils` | top-level defs: 4
- **`shadow/__init__.py`** — deps: none | top-level defs: 0
- **`shadow/shadow_evaluator.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `strategy` | top-level defs: 2
- **`shadow/shadow_lab.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `feed.market_data`, `strategy` | top-level defs: 8
- **`strategy/__init__.py`** — deps: none | top-level defs: 0
- **`strategy/exits.py`** — deps: `core`, `execution.execution_engine` | top-level defs: 22
- **`strategy/strategy_engine.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `shadow.shadow_lab` | top-level defs: 1
- **`tests/test_audit_2026_12_15_repro.py`** — deps: `core`, `daemon`, `dashboard.analytics`, `dashboard.filter_governance`, `dashboard.paper_dashboard`, `execution.execution_engine`, `execution.position_manager`, `feed.instrument_resolver`, `feed.market_data`, `feed.upstox_broker_api`, `feed.v3_feed`, `shadow.shadow_evaluator`, `shadow.shadow_lab` | top-level defs: 3
- **`tests/test_audit_fixes.py`** — deps: `core`, `daemon`, `dashboard.paper_dashboard`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `shadow.shadow_evaluator`, `shadow.shadow_lab`, `strategy`, `strategy.strategy_engine` | top-level defs: 3
- **`tests/test_dashboard_realtime_standby.py`** — deps: `dashboard` | top-level defs: 1
- **`tests/test_feed_execution_audit.py`** — deps: `core`, `core.clock`, `daemon`, `execution.execution_engine`, `feed.market_data`, `feed.v3_feed`, `shadow.shadow_lab` | top-level defs: 1
- **`tests/test_filter_governance.py`** — deps: `core.clock`, `dashboard.filter_governance`, `dashboard.paper_dashboard` | top-level defs: 5
- **`tests/test_full_pipeline.py`** — deps: `core`, `execution.execution_engine`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `shadow.shadow_evaluator`, `strategy.strategy_engine` | top-level defs: 1
- **`tests/test_neon_hardening.py`** — deps: `core`, `core.io_utils`, `dashboard`, `feed.upstox_broker_api`, `shadow.shadow_lab` | top-level defs: 1
- **`tests/test_ops_hardening.py`** — deps: `core`, `dashboard.paper_dashboard` | top-level defs: 1
- **`tests/test_phase1_purge_and_routing.py`** — deps: `core`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `strategy`, `strategy.strategy_engine` | top-level defs: 2
- **`tests/test_phase2_oi_and_broker_api.py`** — deps: `core`, `daemon`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `strategy.strategy_engine` | top-level defs: 2
- **`tests/test_redteam_ssot_hygiene.py`** — deps: `core`, `dashboard`, `shadow.shadow_evaluator` | top-level defs: 7
- **`tests/test_stage1_contracts.py`** — deps: `core` | top-level defs: 1
- **`tests/test_titanium_parity.py`** — deps: `core`, `daemon`, `dashboard.analytics`, `dashboard.paper_dashboard`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `shadow.shadow_evaluator`, `strategy` | top-level defs: 1
- **`tests/test_trade_flow_audit.py`** — deps: `core`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `shadow.shadow_lab`, `strategy`, `strategy.strategy_engine` | top-level defs: 2
- **`tests/test_v4_elevation.py`** — deps: `core`, `daemon`, `dashboard.paper_dashboard`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `feed.v3_feed`, `shadow.shadow_lab` | top-level defs: 1
- **`trading_params.py`** — deps: none | top-level defs: 0

"""Plug-and-Play Shadow Challenger Cartridge Registry.

Any standalone `challenger_*.py` module placed in `shadow/cartridges/` exposing
a `create_cartridge() -> BaseShadowCartridge` factory (or `CARTRIDGE` instance)
is auto-discovered without editing core strategy or daemon files. Deleting any
cartridge file cleanly removes it with zero broken imports (Delete-File Isolation).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, runtime_checkable

log = logging.getLogger("expansion.shadow_cartridges")


@dataclass(frozen=True)
class ShadowCartridgeDecision:
    """Normalized decision emitted by a plug-and-play Shadow Challenger cartridge."""

    action: str  # "HOLD", "ENTER_CE", "ENTER_PE", "EXIT"
    confidence: float = 0.0
    reason: str = ""
    risk_mult: float = 1.0
    hazard_score: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class BaseShadowCartridge(Protocol):
    """Contract every 1-file plug-and-play Shadow Challenger cartridge must satisfy."""

    name: str
    version: str
    lanes: Sequence[str]

    def evaluate_entry(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        ...

    def evaluate_exit(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        ...

    def record_outcome(self, net_r: float) -> None:
        ...


def discover_cartridges(cartridges_dir: Optional[Path] = None) -> List[BaseShadowCartridge]:
    """Auto-discovers all `challenger_*.py` files in `shadow/cartridges/` with fault isolation."""
    base_dir = Path(cartridges_dir) if cartridges_dir is not None else Path(__file__).resolve().parent
    if not base_dir.is_dir():
        return []

    found: List[BaseShadowCartridge] = []
    for fp in sorted(base_dir.glob("challenger_*.py")):
        mod_name = f"shadow_cartridge_{fp.stem}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, fp)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            import sys
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            factory = getattr(mod, "create_cartridge", None)
            instance = factory() if callable(factory) else getattr(mod, "CARTRIDGE", None)
            if instance is not None and isinstance(instance, BaseShadowCartridge):
                found.append(instance)
            else:
                log.warning("Skipping %s: missing valid BaseShadowCartridge factory", fp.name)
        except Exception as exc:
            log.warning("Fault-isolated shadow cartridge load failure (%s): %s", fp.name, exc)
    return found

"""Provider registry for ClawMetry data backends."""

from __future__ import annotations
import logging
import os

from clawmetry.providers.base import ClawMetryDataProvider

logger = logging.getLogger("clawmetry.providers")

_registry: dict[str, type[ClawMetryDataProvider]] = {}
_active_provider: ClawMetryDataProvider | None = None


def register_provider(name: str, cls: type[ClawMetryDataProvider]) -> None:
    _registry[name] = cls


def get_provider(name: str, **kwargs) -> ClawMetryDataProvider:
    if name not in _registry:
        raise ValueError(f"Unknown provider: {name!r}. Available: {list(_registry)}")
    return _registry[name](**kwargs)


def get_active_provider() -> ClawMetryDataProvider | None:
    return _active_provider


def set_active_provider(provider: ClawMetryDataProvider) -> None:
    global _active_provider
    _active_provider = provider


def init_providers(
    sessions_dir: str = "",
    log_dir: str = "",
    workspace: str = "",
    metrics_file: str = "",
    fleet_db: str = "",
) -> ClawMetryDataProvider:
    """
    Initialize the local provider and set it active.
    Called once at dashboard startup after path detection.

    Local-only: no Turso/cloud provider and no third-party entry-point
    discovery. The only storage backend is the local disk.
    """
    from clawmetry.providers.local import LocalDataProvider

    register_provider("local", LocalDataProvider)

    provider = LocalDataProvider(
        sessions_dir=sessions_dir,
        log_dir=log_dir,
        workspace=workspace,
        metrics_file=metrics_file,
        fleet_db=fleet_db,
    )
    set_active_provider(provider)
    return provider

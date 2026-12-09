"""Driver registry: factory registry for named AgentDriver implementations."""

from __future__ import annotations

from typing import Any, Callable

from .types import DriverCapabilities, DriverError


class DriverRegistry:
    """A simple factory registry mapping driver names to constructor callables.

    The CLI's ``build_driver_registry`` registers the four platform drivers
    (hermes, claude, codex, deepseek) plus the inert ``fake`` placeholder.
    """

    def __init__(self) -> None:
        self._factories: dict[str, Callable[[], Any]] = {}

    def register(self, name: str, factory: Callable[[], Any]) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("driver name must be a non-empty string")
        if name in self._factories:
            raise ValueError(f"driver {name!r} is already registered")
        self._factories[name] = factory

    def create(self, name: str) -> Any:
        if name not in self._factories:
            raise DriverError(f"unknown driver {name!r}")
        return self._factories[name]()

    def capabilities(self, name: str) -> DriverCapabilities:
        """Return capabilities by probing a freshly-built driver instance."""
        driver = self.create(name)
        return driver.probe()

    def names(self) -> list[str]:
        return sorted(self._factories)

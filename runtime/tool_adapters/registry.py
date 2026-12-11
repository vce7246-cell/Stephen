"""Explicit adapter bindings; not the frozen Tool Registry or an authorization store."""

from dataclasses import dataclass

from runtime.tool_adapters.base import (
    AdapterDescriptor, ProviderAdapter, ToolSemanticAdapter,
)


class AdapterRegistryError(ValueError):
    pass


@dataclass(frozen=True)
class AdapterResolution:
    descriptor: AdapterDescriptor
    semantic: ToolSemanticAdapter
    provider: ProviderAdapter


class ToolAdapterRegistry:
    def __init__(self) -> None:
        self._by_tool: dict[str, AdapterResolution] = {}
        self._by_capability: dict[str, AdapterResolution] = {}

    def register(self, descriptor: AdapterDescriptor, semantic: ToolSemanticAdapter,
                 provider: ProviderAdapter) -> None:
        if not isinstance(descriptor, AdapterDescriptor):
            raise TypeError("AdapterDescriptor required")
        if not isinstance(semantic, ToolSemanticAdapter) or not isinstance(provider, ProviderAdapter):
            raise TypeError("semantic and provider adapters are required")
        if descriptor.tool_id in self._by_tool or descriptor.capability in self._by_capability:
            raise AdapterRegistryError("duplicate tool or capability binding")
        resolution = AdapterResolution(descriptor, semantic, provider)
        self._by_tool[descriptor.tool_id] = resolution
        self._by_capability[descriptor.capability] = resolution

    def lookup(self, capability: str, tool_version: str) -> AdapterResolution:
        resolution = self._by_capability.get(capability)
        if resolution is None or tool_version not in resolution.descriptor.tool_versions:
            raise AdapterRegistryError("unregistered or incompatible capability")
        return resolution

    def resolve(self, tool_id: str, capability: str, tool_version: str) -> AdapterResolution:
        resolution = self.lookup(capability, tool_version)
        if resolution.descriptor.tool_id != tool_id:
            raise AdapterRegistryError("tool and capability binding differ")
        return resolution

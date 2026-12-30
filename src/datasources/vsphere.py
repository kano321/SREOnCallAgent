"""Strictly read-only VMware vSphere adapter (pyvmomi).

Design constraints:
- Read-only inventory inspection ONLY (list VMs, hosts, datastores, cluster summary).
- NO power-off, reset, delete, reconfigure, snapshot, or migration methods exist.
- Optional dependency: `pyvmomi` is imported lazily so default runtime & CI do not
  require it.
- Tool exposure is gated by `ENABLE_VSPHERE_TOOL=false` by default.
"""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional


class VSphereAdapterError(RuntimeError):
    pass


def is_vsphere_tool_enabled() -> bool:
    return os.getenv("ENABLE_VSPHERE_TOOL", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


@dataclass(frozen=True)
class VSphereConfig:
    host: str
    username: str
    password: str
    port: int = 443
    verify_tls: bool = True

    @classmethod
    def from_env(cls) -> "VSphereConfig":
        host = os.getenv("VSPHERE_HOST", "").strip()
        username = os.getenv("VSPHERE_USER", "").strip()
        password = os.getenv("VSPHERE_PASSWORD", "")
        if not host or not username or not password:
            raise VSphereAdapterError(
                "VSPHERE_HOST, VSPHERE_USER, and VSPHERE_PASSWORD are required."
            )
        verify_raw = os.getenv("VSPHERE_VERIFY_TLS", "true").strip().lower()
        return cls(
            host=host,
            username=username,
            password=password,
            port=int(os.getenv("VSPHERE_PORT", "443")),
            verify_tls=verify_raw not in {"0", "false", "no", "off"},
        )


def _default_connector(config: VSphereConfig) -> Any:
    try:
        from pyVim import connect  # type: ignore[import-not-found]
    except ImportError as exc:
        raise VSphereAdapterError(
            "pyvmomi is not installed. Install it explicitly for vSphere inspection."
        ) from exc

    context = ssl.create_default_context()
    if not config.verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    return connect.SmartConnect(
        host=config.host,
        user=config.username,
        pwd=config.password,
        port=config.port,
        sslContext=context,
    )


def _default_disconnector(si: Any) -> None:
    try:
        from pyVim import connect  # type: ignore[import-not-found]
        connect.Disconnect(si)
    except Exception:
        pass


class ReadOnlyVSphereClient:
    """Read-only vSphere inventory client (no mutating operations)."""

    def __init__(
        self,
        config: VSphereConfig,
        *,
        connector: Optional[Callable[[VSphereConfig], Any]] = None,
        disconnector: Optional[Callable[[Any], None]] = None,
    ):
        self.config = config
        self._connector = connector or _default_connector
        self._disconnector = disconnector or _default_disconnector

    def _collect(self, vim_type_name: str, mapper: Callable[[Any], Dict[str, Any]]) -> List[Dict[str, Any]]:
        si = self._connector(self.config)
        try:
            content = si.RetrieveContent()
            items = self._find_objects(content, vim_type_name)
            return [mapper(item) for item in items]
        finally:
            self._disconnector(si)

    @staticmethod
    def _find_objects(content: Any, vim_type_name: str) -> List[Any]:
        # Supports both real pyvmomi ContainerView and simple mock objects in tests.
        view_manager = getattr(content, "viewManager", None)
        if view_manager is not None and hasattr(view_manager, "CreateContainerView"):
            try:
                from pyVmomi import vim  # type: ignore[import-not-found]
                vim_type = getattr(vim, vim_type_name)
                view = view_manager.CreateContainerView(content.rootFolder, [vim_type], True)
                try:
                    return list(view.view)
                finally:
                    view.Destroy()
            except ImportError:
                pass
        mock_map = getattr(content, "objects", None)
        if isinstance(mock_map, dict):
            return list(mock_map.get(vim_type_name, []))
        return []

    def list_vms(self) -> List[Dict[str, Any]]:
        def _map(vm: Any) -> Dict[str, Any]:
            summary = getattr(vm, "summary", None)
            runtime = getattr(summary, "runtime", None)
            config = getattr(summary, "config", None)
            return {
                "name": getattr(vm, "name", ""),
                "power_state": str(getattr(runtime, "powerState", "unknown")),
                "num_cpu": getattr(config, "numCpu", None),
                "memory_mb": getattr(config, "memorySizeMB", None),
                "guest_os": getattr(config, "guestFullName", ""),
            }

        return self._collect("VirtualMachine", _map)

    def list_hosts(self) -> List[Dict[str, Any]]:
        def _map(host: Any) -> Dict[str, Any]:
            summary = getattr(host, "summary", None)
            runtime = getattr(summary, "runtime", None)
            hardware = getattr(summary, "hardware", None)
            return {
                "name": getattr(host, "name", ""),
                "connection_state": str(getattr(runtime, "connectionState", "unknown")),
                "cpu_cores": getattr(hardware, "numCpuCores", None),
                "memory_bytes": getattr(hardware, "memorySize", None),
            }

        return self._collect("HostSystem", _map)

    def list_datastores(self) -> List[Dict[str, Any]]:
        def _map(ds: Any) -> Dict[str, Any]:
            summary = getattr(ds, "summary", None)
            capacity = getattr(summary, "capacity", None)
            free_space = getattr(summary, "freeSpace", None)
            return {
                "name": getattr(ds, "name", ""),
                "type": getattr(summary, "type", ""),
                "capacity_bytes": capacity,
                "free_bytes": free_space,
                "accessible": getattr(summary, "accessible", None),
            }

        return self._collect("Datastore", _map)

    def get_cluster_summary(self) -> Dict[str, Any]:
        vms = self.list_vms()
        hosts = self.list_hosts()
        datastores = self.list_datastores()
        return {
            "host": self.config.host,
            "vm_count": len(vms),
            "powered_on_vms": sum(1 for vm in vms if vm["power_state"] == "poweredOn"),
            "host_count": len(hosts),
            "datastore_count": len(datastores),
            "read_only": True,
        }

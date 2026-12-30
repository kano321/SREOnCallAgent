"""Unit tests for read-only vSphere adapter and controlled Ansible playbook runner."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts import run_playbook
from src.datasources.vsphere import (
    ReadOnlyVSphereClient,
    VSphereAdapterError,
    VSphereConfig,
    is_vsphere_tool_enabled,
)


# ---------------------------------------------------------------------------
# Read-only vSphere adapter tests (mocked, no real vCenter required)
# ---------------------------------------------------------------------------


def _mock_si():
    vm_on = SimpleNamespace(
        name="web-01",
        summary=SimpleNamespace(
            runtime=SimpleNamespace(powerState="poweredOn"),
            config=SimpleNamespace(numCpu=4, memorySizeMB=8192, guestFullName="Ubuntu Linux"),
        ),
    )
    vm_off = SimpleNamespace(
        name="batch-02",
        summary=SimpleNamespace(
            runtime=SimpleNamespace(powerState="poweredOff"),
            config=SimpleNamespace(numCpu=2, memorySizeMB=4096, guestFullName="Rocky Linux"),
        ),
    )
    host = SimpleNamespace(
        name="esxi-01.local",
        summary=SimpleNamespace(
            runtime=SimpleNamespace(connectionState="connected"),
            hardware=SimpleNamespace(numCpuCores=16, memorySize=68719476736),
        ),
    )
    ds = SimpleNamespace(
        name="datastore1",
        summary=SimpleNamespace(
            type="VMFS",
            capacity=1099511627776,
            freeSpace=322122547200,
            accessible=True,
        ),
    )
    content = SimpleNamespace(
        objects={
            "VirtualMachine": [vm_on, vm_off],
            "HostSystem": [host],
            "Datastore": [ds],
        }
    )
    return SimpleNamespace(RetrieveContent=lambda: content)


def test_vsphere_tool_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_VSPHERE_TOOL", raising=False)
    assert is_vsphere_tool_enabled() is False


def test_vsphere_config_from_env_requires_credentials(monkeypatch):
    monkeypatch.delenv("VSPHERE_HOST", raising=False)
    monkeypatch.delenv("VSPHERE_USER", raising=False)
    monkeypatch.delenv("VSPHERE_PASSWORD", raising=False)

    with pytest.raises(VSphereAdapterError):
        VSphereConfig.from_env()


def test_vsphere_read_only_inventory_queries():
    disconnected = []
    client = ReadOnlyVSphereClient(
        VSphereConfig(host="vcenter.local", username="ro-user", password="secret"),
        connector=lambda cfg: _mock_si(),
        disconnector=lambda si: disconnected.append(True),
    )

    vms = client.list_vms()
    hosts = client.list_hosts()
    datastores = client.list_datastores()
    summary = client.get_cluster_summary()

    assert len(vms) == 2
    assert vms[0]["name"] == "web-01"
    assert vms[0]["power_state"] == "poweredOn"
    assert hosts[0]["connection_state"] == "connected"
    assert datastores[0]["accessible"] is True
    assert summary["powered_on_vms"] == 1
    assert summary["read_only"] is True
    assert len(disconnected) == 6  # each query disconnects cleanly


# ---------------------------------------------------------------------------
# Controlled Ansible playbook runner tests
# ---------------------------------------------------------------------------


def test_run_playbook_rejects_unlisted_playbook():
    with pytest.raises(run_playbook.PlaybookError):
        run_playbook.build_command("../../etc/evil")


def test_run_playbook_requires_confirm_for_apply():
    with pytest.raises(run_playbook.PlaybookError):
        run_playbook.build_command("site", apply=True, confirm=False)


def test_run_playbook_defaults_to_check_and_writes_audit_log(tmp_path):
    audit_log = tmp_path / "ansible_audit.log"
    captured = {}

    def fake_runner(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["shell"] = kwargs.get("shell")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    rc = run_playbook.run_playbook(
        "site",
        apply=False,
        confirm=False,
        audit_log_path=audit_log,
        runner=fake_runner,
    )

    assert rc == 0
    assert "--check" in captured["cmd"]
    assert captured["shell"] is False
    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["mode"] == "check"
    assert entry["status"] == "ok"


def test_run_playbook_apply_with_confirm_omits_check(tmp_path):
    audit_log = tmp_path / "ansible_audit.log"
    captured = {}

    def fake_runner(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="changed", stderr="")

    rc = run_playbook.run_playbook(
        "site",
        apply=True,
        confirm=True,
        audit_log_path=audit_log,
        runner=fake_runner,
    )

    assert rc == 0
    assert "--check" not in captured["cmd"]
    entry = json.loads(audit_log.read_text(encoding="utf-8").strip())
    assert entry["mode"] == "apply"

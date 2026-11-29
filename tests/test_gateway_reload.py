"""Tests for the live ``gateway.reload`` device-table command.

The gateway's serial bus and TCP listener are process-lifetime resources, but
the per-device routing table is swapped live. These tests exercise the swap
against a real `ModbusGateway`: add, remove, rebuild, no-op, a per-device
construction failure, and serialization against the bus lock used by the
request path.
"""

import asyncio
import logging
import socket
from types import SimpleNamespace
from uuid import uuid4

import msgspec
import pytest
from scietex.service import TaskProcessor, ValkeyWorkerConfig
from scietex.service.task_handler import TaskCapabilities, TaskData, TaskHandlerContext

from scietex.modbus_service.config import (
    ModbusDeviceSettings,
    ModbusSerialSettings,
    ModbusServiceSettings,
    to_gateway_config,
)
from scietex.modbus_service.modbus_worker import ModbusWorker
from scietex.modbus_service.task_handlers import (
    GATEWAY_RELOAD_TASK_NAME,
    GatewayReloadHandler,
    GatewayReloadResult,
)


def _make_worker(tmp_path) -> ModbusWorker:
    """Build a worker with a real conf_dir and no remote-config handlers."""
    return ModbusWorker(
        ValkeyWorkerConfig(
            service_name="test",
            conf_dir=str(tmp_path),
            remote_config_enabled=False,
        )
    )


def _free_port() -> int:
    """Pick a free unprivileged TCP port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _settings(devices: dict[int, ModbusDeviceSettings], *, port: int | None = None) -> ModbusServiceSettings:
    """Build settings on an unopenable serial port with the given device table."""
    return ModbusServiceSettings(
        host="127.0.0.1",
        port=port or _free_port(),
        serial=ModbusSerialSettings(port="/dev/nonexistent-port-xyz"),
        devices=devices,
    )


async def _started_worker(tmp_path, settings: ModbusServiceSettings) -> ModbusWorker:
    """Build and start a gateway from ``settings`` and record it as desired."""
    worker = _make_worker(tmp_path)
    worker._settings = settings
    assert await worker._build_and_start_gateway(settings) is True
    return worker


def _devices(worker: ModbusWorker) -> dict[int, object]:
    """Snapshot the live per-device runtime table."""
    assert worker.gateway is not None
    return dict(worker.gateway._devices)


@pytest.mark.asyncio
async def test_reload_adds_a_device_and_keeps_the_unchanged_one(tmp_path) -> None:
    """An added device is constructed; an unchanged device keeps its runtime."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        new_settings = msgspec.structs.replace(
            settings,
            devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="ASCII")},
        )
        # The production path: a remote apply stores the desired settings first.
        worker._apply_modbus_settings(new_settings)

        result = await worker.reload_gateway()

        assert result.applied is True
        assert result.added == 1
        assert result.added_devices == [2]
        assert result.unchanged == 1
        assert result.unchanged_devices == [1]
        assert result.errors == []
        assert result.restart_required == []
        assert 2 in worker.gateway._devices
        assert 2 in worker.gateway.config.devices
        assert worker.gateway._devices[1] is before[1]
        assert worker.modbus_settings is new_settings
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_removes_a_device_and_closes_its_runtime_once(tmp_path) -> None:
    """A removed device is dropped; its runtime is released exactly once."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)

    class _ClosableRuntime:
        """Stand-in for a runtime that owns a releasable resource."""

        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    fake = _ClosableRuntime()
    worker.gateway._devices[2] = fake
    try:
        worker._settings = msgspec.structs.replace(settings, devices={1: ModbusDeviceSettings(framer="RTU")})

        result = await worker.reload_gateway()

        assert result.applied is True
        assert result.removed == 1
        assert result.removed_devices == [2]
        assert 2 not in worker.gateway._devices
        assert 2 not in worker.gateway.config.devices
        assert fake.close_calls == 1
        assert 1 in worker.gateway._devices
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_rebuilds_only_the_changed_device(tmp_path) -> None:
    """A changed entry gets a new runtime; the others keep the same object."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        worker._settings = msgspec.structs.replace(
            settings,
            devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="ASCII")},
        )

        result = await worker.reload_gateway()

        assert result.applied is True
        assert result.rebuilt == 1
        assert result.rebuilt_devices == [2]
        assert result.added == 0
        assert result.removed == 0
        assert result.unchanged == 1
        assert result.unchanged_devices == [1]
        assert worker.gateway._devices[2] is not before[2]
        assert worker.gateway._devices[1] is before[1]
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_without_changes_is_a_noop_logged_once(tmp_path, caplog) -> None:
    """An unchanged reload touches nothing and logs a single DEBUG line."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)

        with caplog.at_level(logging.DEBUG):
            result = await worker.reload_gateway()

        assert result.applied is True
        assert result.added == 0
        assert result.removed == 0
        assert result.rebuilt == 0
        assert result.unchanged == 2
        assert result.unchanged_devices == [1, 2]
        assert _devices(worker) == before
        no_change_logs = [record for record in caplog.records if "no changes" in record.message]
        assert len(no_change_logs) == 1
        assert no_change_logs[0].levelno == logging.DEBUG
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_reports_a_construction_failure_and_keeps_serving(tmp_path) -> None:
    """A device whose runtime fails to build is reported; the others stay up."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        original_build = worker.gateway._build_device_runtime

        def flaky_build(device):
            if device.device_id == 3:
                raise RuntimeError("plugin constructor exploded")
            return original_build(device)

        worker.gateway._build_device_runtime = flaky_build
        worker._settings = msgspec.structs.replace(
            settings,
            devices={
                1: ModbusDeviceSettings(framer="RTU"),
                3: ModbusDeviceSettings(framer="RTU"),
            },
        )

        result = await worker.reload_gateway()

        assert result.applied is True
        assert result.added == 0
        assert len(result.errors) == 1
        assert result.errors[0].device_id == 3
        assert "plugin constructor exploded" in result.errors[0].error
        assert 3 not in worker.gateway._devices
        assert worker.gateway._devices[1] is before[1]
        # The unapplied entry is reported as still differing, not silently lost.
        assert "devices" in result.restart_required
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_keeps_a_live_device_whose_new_config_is_invalid(tmp_path) -> None:
    """An invalid new entry for a live device keeps it serving, not removed."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        worker._settings = msgspec.structs.replace(
            settings,
            devices={
                1: ModbusDeviceSettings(
                    framer="RTU",
                    # Importable but not a GatewayTranslator: validation fails
                    # before any runtime is built.
                    translator="scietex.modbus_service.version.__version__",
                )
            },
        )

        result = await worker.reload_gateway()

        assert [error.device_id for error in result.errors] == [1]
        assert 1 in worker.gateway._devices
        assert 1 in worker.gateway.config.devices
        assert worker.gateway._devices[1] is before[1]
        assert result.removed == 0
        assert result.removed_devices == []
        assert result.unchanged == 1
        assert result.unchanged_devices == [1]
        assert "devices" in result.restart_required
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_waits_for_the_bus_lock(tmp_path) -> None:
    """A reload cannot interleave with a request holding the gateway bus lock."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        worker._settings = msgspec.structs.replace(
            settings,
            devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")},
        )

        # Stand in for a slow in-flight request: it holds the same lock the
        # request path takes for its bus transaction.
        await worker.gateway._lock.acquire()
        reload_task = asyncio.ensure_future(worker.reload_gateway())
        await asyncio.sleep(0.01)
        try:
            assert reload_task.done() is False
            assert 2 not in worker.gateway._devices
        finally:
            worker.gateway._lock.release()

        result = await reload_task
        assert result.applied is True
        assert result.added_devices == [2]
        assert 2 in worker.gateway._devices
        assert worker.gateway._devices[1] is before[1]
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_reload_handler_is_registered_on_the_control_lane(tmp_path) -> None:
    """The worker registers the gateway.reload handler as a control handler."""
    worker = _make_worker(tmp_path)

    assert await TaskProcessor.initialize(worker) is True
    assert "GatewayReloadHandler" in worker.control_task_handlers
    assert "GatewayReloadHandler" not in worker.task_handlers


@pytest.mark.asyncio
async def test_reload_handler_reports_counts_and_errors(tmp_path) -> None:
    """The handler JSON-encodes the structured reload result."""

    async def fake_reload() -> GatewayReloadResult:
        return GatewayReloadResult(applied=True, added=1, added_devices=[7], unchanged=2)

    context = TaskHandlerContext(service_name="test", instance_id="inst", logger=logging.getLogger("test"))
    handler = GatewayReloadHandler("gateway-reload", context, reload=fake_reload)

    assert handler.supported_tasks == [GATEWAY_RELOAD_TASK_NAME, "gateway:reload"]

    task = TaskData(task_id=str(uuid4()), task=GATEWAY_RELOAD_TASK_NAME, payload=b"")

    async def _noop(_task_id, _value) -> None:
        return None

    result = await handler.handle(task, capabilities=TaskCapabilities(task_id=uuid4(), _write_progress=_noop))

    assert result.status == "success"
    decoded = msgspec.json.decode(result.payload, type=GatewayReloadResult)
    assert decoded.added == 1
    assert decoded.added_devices == [7]


@pytest.mark.asyncio
async def test_settings_apply_adds_a_device_without_a_control_task(tmp_path, caplog) -> None:
    """A device-table change reaches the live table from the apply hook alone."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        new_settings = msgspec.structs.replace(
            settings,
            devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="ASCII")},
        )

        with caplog.at_level(logging.INFO):
            worker._apply_modbus_settings(new_settings)
            assert worker._reload_task is not None
            result = await worker._reload_task

        assert result is not None
        assert result.added_devices == [2]
        assert 2 in worker.gateway._devices
        assert worker.gateway._devices[1] is before[1]
        reload_logs = [record for record in caplog.records if "Gateway device table reloaded" in record.message]
        assert len(reload_logs) == 1
        assert reload_logs[0].levelno == logging.INFO
        assert "added=1" in reload_logs[0].message
        assert "unchanged=1" in reload_logs[0].message
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_settings_apply_with_only_endpoint_changes_schedules_nothing(tmp_path, caplog) -> None:
    """An apply that only changes restart-required fields does not schedule a reload."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        new_settings = msgspec.structs.replace(settings, port=_free_port())

        with caplog.at_level(logging.WARNING):
            worker._apply_modbus_settings(new_settings)

        assert worker._reload_task is None
        assert worker.gateway.config.devices.keys() == {1}
        assert any("restart required for: port" in record.message for record in caplog.records)
    finally:
        await worker.cleanup()


@pytest.mark.asyncio
async def test_second_apply_reverting_the_map_supersedes_the_pending_reload(tmp_path, caplog) -> None:
    """The superseded reload does no work and the newest apply wins."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        before = _devices(worker)
        disposed: list[int] = []
        worker._dispose_runtime = lambda device_id, runtime: disposed.append(device_id)

        with caplog.at_level(logging.DEBUG):
            # Hold the bus lock so both applies land while neither reload has
            # started; the second apply is what decides the outcome.
            await worker.gateway._lock.acquire()
            try:
                worker._apply_modbus_settings(
                    msgspec.structs.replace(
                        settings,
                        devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")},
                    )
                )
                first = worker._reload_task
                assert first is not None
                worker._apply_modbus_settings(settings)  # reverts to the live table
            finally:
                worker.gateway._lock.release()
            await first

        assert set(worker.gateway._devices) == {1}
        assert worker.gateway._devices[1] is before[1]
        assert disposed == []
        superseded = [record for record in caplog.records if "superseded" in record.message]
        assert len(superseded) == 1
        assert superseded[0].levelno == logging.DEBUG
    finally:
        await worker.cleanup()


def test_settings_apply_before_startup_only_stores(tmp_path) -> None:
    """An apply before the gateway is running keeps today's store-only behaviour."""
    worker = _make_worker(tmp_path)
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})

    worker._apply_modbus_settings(settings)

    assert worker.modbus_settings is settings
    assert worker.gateway is None
    assert worker._reload_task is None


def test_settings_apply_without_a_running_loop_does_not_raise(tmp_path, caplog) -> None:
    """A direct synchronous call stores the settings and reports the fallback."""
    live = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = _make_worker(tmp_path)
    worker._settings = live
    worker._gateway = SimpleNamespace(config=to_gateway_config(live))
    new_settings = msgspec.structs.replace(
        live,
        devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")},
    )

    with caplog.at_level(logging.WARNING):
        worker._apply_modbus_settings(new_settings)

    assert worker.modbus_settings is new_settings
    assert worker._reload_task is None
    assert any("no running event loop" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_automatic_reload_still_reports_non_device_restart_fields(tmp_path) -> None:
    """After the automatic swap, endpoint changes are still named."""
    settings = _settings({1: ModbusDeviceSettings(framer="RTU")})
    worker = await _started_worker(tmp_path, settings)
    try:
        new_settings = msgspec.structs.replace(
            settings,
            host="127.0.0.2",
            devices={1: ModbusDeviceSettings(framer="RTU"), 2: ModbusDeviceSettings(framer="RTU")},
        )

        worker._apply_modbus_settings(new_settings)
        result = await worker._reload_task

        assert result is not None
        assert result.added_devices == [2]
        assert result.restart_required == ["host"]
    finally:
        await worker.cleanup()

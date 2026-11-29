"""Tests for the ModbusWorker gateway lifecycle and config apply hook."""

import logging
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import msgspec
import pytest
from pymodbus.datastore import ModbusDeviceContext
from pymodbus.pdu import ExceptionResponse
from pymodbus.pdu.register_message import (
    ReadHoldingRegistersRequest,
    ReadHoldingRegistersResponse,
)
from scietex.hal.serial.config import ModbusSerialConnectionConfig
from scietex.hal.serial.server.rs485_server import (
    ReactiveSequentialDataBlock,
    RS485Server,
)
from scietex.hal.serial.virtual import VirtualSerialPair
from scietex.service import TaskProcessor, ValkeyWorker, ValkeyWorkerConfig
from scietex.service.config_reload import (
    CONFIG_SOURCE_UNAVAILABLE,
    ConfigApplyOutcome,
    DeclarativeSections,
    write_local_config,
)

from scietex.modbus_service.config import (
    MODBUS_CONFIG_FILE,
    MODBUS_CONFIG_SUBDIR,
    MODBUS_SECTION,
    MODBUS_SETTINGS_DEFAULTS,
    ModbusDeviceSettings,
    ModbusSerialSettings,
    ModbusServiceSettings,
    to_gateway_config,
)
from scietex.modbus_service.modbus_worker import ModbusWorker


def _make_worker(tmp_path) -> ModbusWorker:
    """Build a worker with a real conf_dir and no remote-config handlers."""
    return ModbusWorker(
        ValkeyWorkerConfig(
            service_name="test",
            conf_dir=str(tmp_path),
            remote_config_enabled=False,
        )
    )


def _make_remote_worker(tmp_path) -> ModbusWorker:
    """Build a worker with remote config enabled and a namespaced snapshot file."""
    return ModbusWorker(
        ValkeyWorkerConfig(
            service_name="test",
            conf_dir=str(tmp_path),
            remote_config_enabled=True,
            config_file=f"{MODBUS_CONFIG_SUBDIR}/config.yml",
        )
    )


def _free_port() -> int:
    """Pick a free unprivileged TCP port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_config(tmp_path, *, serial_port: str, devices: dict) -> None:
    """Write a modbus.yml with an unprivileged TCP port and the given devices."""
    config_path = tmp_path / MODBUS_CONFIG_SUBDIR / MODBUS_CONFIG_FILE
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_bytes(
        msgspec.yaml.encode(
            ModbusServiceSettings(
                host="127.0.0.1",
                port=_free_port(),
                serial=ModbusSerialSettings(port=serial_port),
                devices=devices,
            )
        )
    )


@pytest.fixture
def vsp():
    """A virtual serial pair, stopped on teardown."""
    pair = VirtualSerialPair()
    pair.start()
    yield pair
    pair.stop()


@pytest.fixture
def bus_server(vsp):
    """An RS485 server on one end of the virtual pair."""
    block = ReactiveSequentialDataBlock(0x01, list(range(1, 101)))
    store = ModbusDeviceContext(di=block, co=block, hr=block, ir=block)
    serial = ModbusSerialConnectionConfig(vsp.serial_ports[0], timeout=0.5)
    return RS485Server(serial, devices={1: store})


@pytest.mark.asyncio
async def test_cleanup_safe_when_never_started(tmp_path) -> None:
    """cleanup() is a no-op when the gateway was never constructed or started."""
    worker = _make_worker(tmp_path)

    await worker.cleanup()

    assert worker.gateway is None
    assert worker.tcp_server is None


@pytest.mark.asyncio
async def test_initialize_succeeds_when_serial_port_unopenable(tmp_path, monkeypatch, caplog) -> None:
    """A missing serial port does not fail startup; the gateway stays up.

    The gateway tolerates an unopenable bus (it reconnects on the next request),
    so initialization succeeds and both the gateway and TCP server are built.
    The TCP port is unprivileged so the serial port is the only failure.
    """

    async def fake_initialize(self) -> bool:
        # Skip the live Valkey connect; seed L0+L1 so the merged settings resolve.
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)

    _write_config(
        tmp_path,
        serial_port="/dev/nonexistent-port-xyz",
        devices={1: ModbusDeviceSettings(framer="RTU")},
    )
    worker = _make_worker(tmp_path)

    with caplog.at_level(logging.WARNING):
        assert await worker.initialize() is True

    assert worker.gateway is not None
    assert worker.tcp_server is not None
    assert any("could not be opened" in record.message for record in caplog.records)
    await worker.cleanup()


@pytest.mark.asyncio
async def test_gateway_recovers_when_port_appears_after_start(tmp_path, monkeypatch, vsp, bus_server) -> None:
    """The worker's gateway recovers once a port missing at startup appears.

    The worker is pointed at a symlink that does not exist yet, so startup
    succeeds with the bus down. Creating the symlink to a live bus port must let
    the next request through the worker's gateway reconnect and succeed.
    """

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)

    await bus_server.start()
    late_port = Path(tmp_path) / "late-port"
    _write_config(
        tmp_path,
        serial_port=str(late_port),
        devices={1: ModbusDeviceSettings(framer="RTU")},
    )
    worker = _make_worker(tmp_path)
    assert await worker.initialize() is True
    try:
        request = ReadHoldingRegistersRequest(address=0, count=2, dev_id=1)
        before = await worker.gateway.handle_request(1, request)
        assert isinstance(before, ExceptionResponse)
        assert before.exception_code == 0x0B

        os.symlink(vsp.serial_ports[1], late_port)
        after = await worker.gateway.handle_request(1, ReadHoldingRegistersRequest(address=0, count=2, dev_id=1))
        assert isinstance(after, ReadHoldingRegistersResponse)
        assert after.registers == [1, 2]
    finally:
        await worker.cleanup()
        await bus_server.stop()


@pytest.mark.asyncio
async def test_gateway_recovers_when_port_returns_after_loss(tmp_path, monkeypatch, vsp, bus_server) -> None:
    """The worker's gateway recovers once a port lost after startup returns."""

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)

    await bus_server.start()
    _write_config(
        tmp_path,
        serial_port=vsp.serial_ports[1],
        devices={1: ModbusDeviceSettings(framer="RTU")},
    )
    worker = _make_worker(tmp_path)
    assert await worker.initialize() is True
    try:
        request = ReadHoldingRegistersRequest(address=0, count=2, dev_id=1)
        healthy = await worker.gateway.handle_request(1, request)
        assert isinstance(healthy, ReadHoldingRegistersResponse)

        await bus_server.stop()
        gone = await worker.gateway.handle_request(1, ReadHoldingRegistersRequest(address=0, count=2, dev_id=1))
        assert isinstance(gone, ExceptionResponse)
        assert gone.exception_code == 0x0B

        block = ReactiveSequentialDataBlock(0x01, list(range(1, 101)))
        store = ModbusDeviceContext(di=block, co=block, hr=block, ir=block)
        serial = ModbusSerialConnectionConfig(vsp.serial_ports[0], timeout=0.5)
        bus_server = RS485Server(serial, devices={1: store})
        await bus_server.start()
        back = await worker.gateway.handle_request(1, ReadHoldingRegistersRequest(address=0, count=2, dev_id=1))
        assert isinstance(back, ReadHoldingRegistersResponse)
        assert back.registers == [1, 2]
    finally:
        await worker.cleanup()
        await bus_server.stop()


@pytest.mark.asyncio
async def test_gateway_recovers_when_permissions_restored(tmp_path, monkeypatch, vsp, bus_server) -> None:
    """The worker's gateway recovers once port permissions are restored.

    The port is unreadable at startup (EACCES), so the initial connect fails and
    the request yields 0x0B. Restoring the permissions lets the next request
    reconnect and succeed.
    """

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)

    await bus_server.start()
    gateway_port = vsp.serial_ports[1]
    os.chmod(gateway_port, 0o000)
    _write_config(
        tmp_path,
        serial_port=gateway_port,
        devices={1: ModbusDeviceSettings(framer="RTU")},
    )
    worker = _make_worker(tmp_path)
    try:
        assert await worker.initialize() is True
        denied = await worker.gateway.handle_request(1, ReadHoldingRegistersRequest(address=0, count=2, dev_id=1))
        assert isinstance(denied, ExceptionResponse)
        assert denied.exception_code == 0x0B

        os.chmod(gateway_port, 0o600)
        restored = await worker.gateway.handle_request(1, ReadHoldingRegistersRequest(address=0, count=2, dev_id=1))
        assert isinstance(restored, ReadHoldingRegistersResponse)
        assert restored.registers == [1, 2]
    finally:
        os.chmod(gateway_port, 0o600)
        await worker.cleanup()
        await bus_server.stop()


def test_apply_hook_updates_settings_and_warns_on_running_gateway(tmp_path, caplog) -> None:
    """The apply hook stores settings and names the restart-required fields."""
    worker = _make_worker(tmp_path)
    live_settings = ModbusServiceSettings(port=5020)
    worker._gateway = SimpleNamespace(config=to_gateway_config(live_settings))
    settings = ModbusServiceSettings(port=5020, host="10.0.0.1")

    worker._apply_modbus_settings(settings)

    assert worker.modbus_settings is settings
    assert any("restart required for: host" in record.message for record in caplog.records)


def test_apply_hook_logs_waiting_when_port_unset(tmp_path, caplog) -> None:
    """An unconfigured delivery is stored and logged as waiting."""
    worker = _make_worker(tmp_path)
    settings = ModbusServiceSettings()

    with caplog.at_level(logging.INFO):
        worker._apply_modbus_settings(settings)

    assert worker.modbus_settings is settings
    assert any("waiting for remote configuration" in record.message for record in caplog.records)


def test_apply_hook_stores_settings_before_startup(tmp_path, caplog) -> None:
    """Before startup the apply hook stores settings without live-building."""
    worker = _make_worker(tmp_path)
    settings = ModbusServiceSettings(port=5020)

    with caplog.at_level(logging.INFO):
        worker._apply_modbus_settings(settings)

    assert worker.modbus_settings is settings
    assert worker.gateway is None
    assert worker._pending_build is None
    assert any("Stored Modbus settings" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_initialize_waits_when_unconfigured(tmp_path, monkeypatch, caplog) -> None:
    """Without a delivered port, initialize returns True with no gateway built."""

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)
    worker = _make_worker(tmp_path)

    with caplog.at_level(logging.INFO):
        assert await worker.initialize() is True

    assert worker.gateway is None
    assert worker.tcp_server is None
    assert worker.modbus_settings is not None
    assert worker.modbus_settings.port is None
    assert any("waiting for remote configuration" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_serial_list_handler_registered_after_initialize(tmp_path) -> None:
    """The worker registers the serial:list data-lane handler on startup.

    Runs the base ``TaskProcessor.initialize`` (which starts every registered
    handler) rather than the Valkey override, so no live client is needed.
    """
    worker = _make_worker(tmp_path)

    assert await TaskProcessor.initialize(worker) is True
    assert "SerialListHandler" in worker.task_handlers
    assert "SerialListHandler" not in worker.control_task_handlers


@pytest.mark.asyncio
async def test_drivers_list_handler_registered_after_initialize(tmp_path) -> None:
    """The worker registers the drivers:list control-lane handler on startup."""
    worker = _make_worker(tmp_path)

    assert await TaskProcessor.initialize(worker) is True
    assert "DriversListHandler" in worker.control_task_handlers
    assert "DriversListHandler" not in worker.task_handlers


@pytest.mark.asyncio
async def test_initialize_does_not_build_gateway_when_unconfigured(tmp_path, monkeypatch) -> None:
    """to_gateway_config is never called while the port is unset."""

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    def boom(settings):
        raise AssertionError("to_gateway_config must not be called when port is None")

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)
    monkeypatch.setattr("scietex.modbus_service.modbus_worker.to_gateway_config", boom)
    worker = _make_worker(tmp_path)

    assert await worker.initialize() is True
    assert worker.gateway is None


@pytest.mark.asyncio
async def test_apply_hook_live_builds_waiting_worker(tmp_path, monkeypatch, caplog) -> None:
    """A config delivery on a waiting worker live-builds the gateway.

    The worker starts unconfigured (the bootstrap leaves ``port`` unset), so
    ``initialize`` returns with no gateway. Applying a configured ``modbus``
    section then schedules the live build, which the test awaits.
    """

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)
    worker = _make_worker(tmp_path)

    assert await worker.initialize() is True
    assert worker.gateway is None

    settings = ModbusServiceSettings(
        host="127.0.0.1",
        port=_free_port(),
        serial=ModbusSerialSettings(port="/dev/nonexistent-port-xyz"),
        devices={1: ModbusDeviceSettings(framer="RTU")},
    )
    with caplog.at_level(logging.INFO):
        worker._apply_modbus_settings(settings)

    assert worker._pending_build is not None
    assert await worker._pending_build is True

    assert worker.gateway is not None
    assert worker.tcp_server is not None
    assert any("starting the gateway" in record.message for record in caplog.records)
    await worker.cleanup()


@pytest.mark.asyncio
async def test_remote_apply_persists_config_yml(tmp_path, monkeypatch) -> None:
    """A successful remote apply mirrors the config to the namespaced config.yml."""

    async def fake_remote_outcome(self) -> ConfigApplyOutcome:
        return ConfigApplyOutcome(applied=True, revision=1, hash="abc123", changed=[])

    monkeypatch.setattr(ValkeyWorker, "_read_remote_outcome", fake_remote_outcome)
    worker = _make_remote_worker(tmp_path)

    await worker._reload_remote_config()

    snapshot = tmp_path / MODBUS_CONFIG_SUBDIR / "config.yml"
    assert snapshot.is_file()
    assert snapshot.read_bytes()


@pytest.mark.asyncio
async def test_remote_unavailable_does_not_write_config_yml(tmp_path, monkeypatch) -> None:
    """An unavailable remote source does not create a config.yml snapshot."""

    async def fake_remote_outcome(self) -> ConfigApplyOutcome:
        return ConfigApplyOutcome(applied=False, error_code=CONFIG_SOURCE_UNAVAILABLE)

    monkeypatch.setattr(ValkeyWorker, "_read_remote_outcome", fake_remote_outcome)
    worker = _make_remote_worker(tmp_path)

    await worker._reload_remote_config()

    assert not (tmp_path / MODBUS_CONFIG_SUBDIR / "config.yml").exists()


@pytest.mark.asyncio
async def test_modbus_yml_is_not_rewritten_by_remote_apply(tmp_path, monkeypatch) -> None:
    """A remote apply writes only config.yml; modbus.yml stays a pure bootstrap."""

    async def fake_remote_outcome(self) -> ConfigApplyOutcome:
        return ConfigApplyOutcome(applied=True, revision=1, hash="abc123", changed=[])

    monkeypatch.setattr(ValkeyWorker, "_read_remote_outcome", fake_remote_outcome)
    _write_config(tmp_path, serial_port="/dev/ttyS0", devices={1: ModbusDeviceSettings(framer="RTU")})
    modbus_yml = tmp_path / MODBUS_CONFIG_SUBDIR / MODBUS_CONFIG_FILE
    before = modbus_yml.read_bytes()
    worker = _make_remote_worker(tmp_path)

    await worker._reload_remote_config()

    assert modbus_yml.read_bytes() == before


@pytest.mark.asyncio
async def test_config_yml_applied_instead_of_bootstrap_on_restart(tmp_path) -> None:
    """A persisted config.yml overrides the modbus.yml bootstrap on the next start.

    The startup pipeline seeds L0+L1 from modbus.yml, then applies the framework's
    config.yml snapshot ahead of the remote read, so the snapshot's modbus
    section must win over the bootstrap value.
    """
    _write_config(tmp_path, serial_port="/dev/ttyS0", devices={1: ModbusDeviceSettings(framer="RTU")})
    snapshot = DeclarativeSections(services={MODBUS_SECTION: {"serial": {"port": "/dev/ttyS1"}}})
    write_local_config(tmp_path / MODBUS_CONFIG_SUBDIR / "config.yml", snapshot)
    worker = _make_remote_worker(tmp_path)
    # Reproduce ModbusWorker.initialize's first step: seed L0+L1, before the framework apply.
    worker.seed_config_bootstrap()
    worker._settings = worker.current_config_settings(MODBUS_SECTION)
    assert worker.modbus_settings.serial.port == "/dev/ttyS0"

    await worker._apply_local_config()

    assert worker.modbus_settings.serial.port == "/dev/ttyS1"


@pytest.mark.asyncio
async def test_initialize_fails_on_bad_config(tmp_path, monkeypatch, caplog) -> None:
    """A bootstrap failure leaves the section unresolved and initialize returns False."""

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    def bad_loader(conf_dir, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)
    monkeypatch.setattr("scietex.modbus_service.modbus_worker.read_modbus_config", bad_loader)
    worker = _make_worker(tmp_path)

    with caplog.at_level(logging.ERROR):
        assert await worker.initialize() is False

    assert worker.gateway is None
    assert any("were not resolved" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_initialize_uses_merged_settings(tmp_path, monkeypatch) -> None:
    """initialize() reads the merged struct: the bootstrap patch overlays L0."""

    async def fake_initialize(self) -> bool:
        self.seed_config_bootstrap()
        return True

    monkeypatch.setattr(ValkeyWorker, "initialize", fake_initialize)
    monkeypatch.setattr("scietex.modbus_service.modbus_worker.read_modbus_config", lambda conf_dir, **kw: {"port": 5020})
    worker = _make_worker(tmp_path)

    assert await worker.initialize() is True

    assert worker.modbus_settings.port == 5020
    assert worker.modbus_settings.host == "0.0.0.0"
    await worker.cleanup()


def test_bootstrap_provider_returns_patch_dict(tmp_path, monkeypatch) -> None:
    """The registered bootstrap provider yields a dict that merges onto the L0 base."""
    monkeypatch.setattr("scietex.modbus_service.modbus_worker.read_modbus_config", lambda conf_dir, **kw: {"port": 5020})
    worker = _make_worker(tmp_path)

    worker.seed_config_bootstrap()

    resolved = worker.current_config_settings(MODBUS_SECTION)
    assert isinstance(resolved, ModbusServiceSettings)
    assert resolved.port == 5020
    assert resolved.host == "0.0.0.0"
    assert MODBUS_SETTINGS_DEFAULTS.port is None

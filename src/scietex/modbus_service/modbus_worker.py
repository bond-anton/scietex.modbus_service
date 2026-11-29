"""Modbus gateway worker: a Valkey-backed service that owns a Modbus gateway.

`ModbusWorker` extends `ValkeyWorker` and fronts a serial Modbus bus with a TCP
listener. Because the TCP ``port`` is unset by default, a worker that has not
yet received a configuration starts with no gateway and keeps its heartbeat
alive (discoverable, ``configured=false``); the first remote-config ``modbus``
delivery with a configured port then live-builds the gateway. A later delivery
stores the settings and, when the device table changed, schedules a live swap
of that table in the running gateway; endpoint changes (serial bus, TCP
listener) stay restart-required. The ``gateway.reload`` control task re-applies
the table on demand for diagnostics. A ``Telemetry`` manager publishes a
gateway snapshot every 2 s so the UI can observe the configured/live state.
"""

import asyncio
import logging
from typing import cast

import msgspec
from glide import (
    ConnectionError as GlideConnectionError,
)
from glide import (
    ExpirySet,
    ExpiryType,
    RequestError,
)
from glide import (
    TimeoutError as GlideTimeoutError,
)
from scietex.hal.serial import GatewayConfigError, GatewayTcpServer, ModbusGateway
from scietex.hal.serial.config import SerialConnectionConfigError
from scietex.service import Manager, ValkeyWorker, ValkeyWorkerConfig

from .config import (
    MODBUS_SECTION,
    MODBUS_SETTINGS_DEFAULTS,
    ModbusServiceSettings,
    build_device_configs,
    pending_restart_fields,
    read_modbus_config,
    to_gateway_config,
)
from .task_handlers import (
    DriversListHandler,
    GatewayReloadDeviceError,
    GatewayReloadHandler,
    GatewayReloadResult,
    SerialListHandler,
)
from .telemetry import TELEMETRY_INTERVAL, TELEMETRY_TTL, build_telemetry

#: Operator-facing names for restart-required fields whose gateway config key
#: does not say what an operator actually restarts. The rest (``host``,
#: ``port``, ``default_framer``, ...) are already descriptive.
_RESTART_FIELD_LABELS = {"serial": "serial parameters"}


class ModbusWorker(ValkeyWorker):
    """A `ValkeyWorker` that runs a serial<->TCP Modbus gateway.

    Settings resolve through the framework's four-layer merge: constructor
    default (L0) < ``modbus.yml`` bootstrap patch (L1) < framework ``config.yml``
    snapshot (L2) < remote ``modbus`` section (L3). Each layer is a field-level
    patch — a key absent from a layer inherits the layer below, ``null`` clears
    it back to the L0 default, and a value sets it.

    Because ``port`` defaults to ``None``, the gateway is built lazily: if the
    merged settings leave the port unset, the worker starts without a gateway
    and waits for a remote delivery. The first delivery with a configured port
    (whether at startup through L2/L3, or at runtime through the ``config:*``
    channel) builds and starts the gateway. Once built, the bus and listener are
    process-lifetime resources, but a settings apply re-applies the device table
    live; `reload_gateway` (exposed as the ``gateway.reload`` control task) does
    the same on demand.
    """

    def __init__(self, config: ValkeyWorkerConfig | None = None, *, client_factory=None, theme=None) -> None:
        super().__init__(config, client_factory=client_factory, theme=theme)
        self._settings: ModbusServiceSettings | None = None
        self._gateway: ModbusGateway | None = None
        self._tcp_server: GatewayTcpServer | None = None
        # Startup guard: the config apply hook runs both during
        # ``super().initialize()`` (L2/L3 delivery, where ``initialize`` itself
        # builds the gateway) and at runtime (where the hook must live-build).
        # False until ``initialize`` returns, so the hook knows which phase it
        # is in.
        self._startup_complete: bool = False
        # Runtime live-build task scheduled by the sync apply hook, awaited by
        # tests and reused on a restart to avoid a double build.
        self._pending_build: asyncio.Task[bool] | None = None
        # Newest live device-table reload scheduled by the sync apply hook. A
        # later apply replaces it, which is how a superseded reload is detected.
        self._reload_task: asyncio.Task[GatewayReloadResult | None] | None = None
        # Telemetry encoding is done with an encoder owned here (the framework's
        # ``__encoder`` is private), and the key is resolved once at
        # construction.
        self._telemetry_encoder = msgspec.msgpack.Encoder()
        self._telemetry_key = f"scietex:{self.service_name}:{self.instance_id}:telemetry"
        self.register_config_settings(
            MODBUS_SECTION,
            ModbusServiceSettings,
            apply=self._apply_modbus_settings,
            defaults=MODBUS_SETTINGS_DEFAULTS,
            bootstrap=lambda: read_modbus_config(self.conf_dir),
        )
        # Data-lane handler for on-demand serial-port enumeration; the UI
        # submits ``serial:list`` when the operator opens the port picker.
        self.add_task_handler(SerialListHandler)
        # Control-lane handler reporting which drivers this worker can resolve;
        # the API asks when the operator opens the driver picker.
        self.add_task_handler(DriversListHandler)
        # Control-lane handler that re-applies the device table live. The
        # callback is the worker's own method, injected so the handler needs no
        # reference to the gateway internals.
        self.add_task_handler(GatewayReloadHandler, reload=self.reload_gateway)

    @property
    def gateway(self) -> ModbusGateway | None:
        """The running `ModbusGateway`, or `None` before startup."""
        return self._gateway

    @property
    def tcp_server(self) -> GatewayTcpServer | None:
        """The running `GatewayTcpServer`, or `None` before startup."""
        return self._tcp_server

    @property
    def modbus_settings(self) -> ModbusServiceSettings | None:
        """The effective Modbus settings, or `None` before startup."""
        return self._settings

    async def initialize(self) -> bool:
        """Initialize the framework, then build the gateway when configured.

        `super().initialize()` seeds the L0+L1 layers (running the ``modbus.yml``
        bootstrap provider) and applies the L2/L3 layers, so the merged settings
        are read back via `current_config_settings` afterwards. A bootstrap
        failure is swallowed by the framework's seeder and surfaces only as an
        unresolved section, so the ``None`` guard below is the failure path. When
        the merged settings leave ``port`` unset, the worker returns `True` with
        no gateway — it stays up and waits for a remote configuration delivery.

        Returns:
            `True` if the framework initialized and the gateway is either built
            or deliberately deferred; `False` on any configuration or startup
            failure.
        """
        self._startup_complete = False
        if not await super().initialize():
            return False

        resolved = self.current_config_settings(MODBUS_SECTION)
        if resolved is None:
            self.logger.error("Modbus settings were not resolved before gateway startup")
            return False
        settings = cast(ModbusServiceSettings, resolved)
        self._settings = settings

        self._startup_complete = True
        if settings.port is None:
            self.logger.info("No Modbus configuration delivered; waiting for remote configuration")
            return True

        return await self._build_and_start_gateway(settings)

    async def cleanup(self) -> None:
        """Tear down the gateway, then the framework resources."""
        reload_task, self._reload_task = self._reload_task, None
        if reload_task is not None and not reload_task.done():
            reload_task.cancel()
            try:
                await reload_task
            except asyncio.CancelledError:
                pass
        await self._stop_gateway()
        await super().cleanup()

    async def _build_and_start_gateway(self, settings: ModbusServiceSettings) -> bool:
        """Build and start the gateway + TCP server from merged settings.

        Shared by `initialize` and the runtime live-build path. Both the gateway
        and TCP server references are assigned before either is started, so a
        mid-start failure still leaves them reachable by `_stop_gateway`. A
        config-conversion failure is logged and reported as `False`; a start
        failure tears the gateway back down via `_stop_gateway` and reports
        `False`.
        """
        try:
            gw_config = to_gateway_config(settings)
        except (GatewayConfigError, SerialConnectionConfigError) as exc:
            self.logger.error("Invalid Modbus gateway configuration: %s", exc)
            return False

        self._gateway = ModbusGateway(gw_config, logger=self.logger)
        self._tcp_server = GatewayTcpServer(gw_config, self._gateway, logger=self.logger)
        try:
            await self._gateway.start()
            await self._tcp_server.start()
        except Exception as exc:
            self.logger.error("Failed to start the Modbus gateway: %s", exc)
            await self._stop_gateway()
            return False
        return True

    async def _stop_gateway(self) -> None:
        """Stop the TCP server and gateway, nulling refs before awaiting.

        Nulling each reference before awaiting its ``stop()`` makes this
        idempotent even when ``start()`` failed midway, and guards against a
        concurrent second cleanup. ``stop()`` errors are logged and swallowed so
        a teardown failure never aborts shutdown.
        """
        tcp_server, self._tcp_server = self._tcp_server, None
        gateway, self._gateway = self._gateway, None
        if tcp_server is not None:
            try:
                await tcp_server.stop()
            except Exception as exc:
                self.logger.warning("Failed to stop the Modbus TCP server: %s", exc)
        if gateway is not None:
            try:
                await gateway.stop()
            except Exception as exc:
                self.logger.warning("Failed to stop the Modbus gateway: %s", exc)

    async def reload_gateway(self) -> GatewayReloadResult:
        """Re-apply the device table of the running gateway without a restart.

        Manual escape hatch, exposed as the ``gateway.reload`` control task; a
        settings apply reconciles the table through the same
        `_apply_device_table`. Both paths hold the bus lock while they diff and
        swap, the same lock every request holds for its transaction, so a reload
        cannot drop a runtime while a request is using it.

        The idle half of the gateway — the serial bus and the TCP listener — is
        a process-lifetime resource and stays untouched.

        Returns:
            A `GatewayReloadResult` with per-action counts, the affected device
            ids, per-device construction errors, and the settings that still
            need a restart.
        """
        gateway = self._gateway
        if gateway is None:
            return GatewayReloadResult(applied=False, error="No running gateway to reload")
        async with gateway._lock:
            settings = self._desired_settings()
            if settings is None:
                return GatewayReloadResult(applied=False, error="No configured Modbus settings to reload")
            return self._apply_device_table(gateway, settings)

    async def _reload_devices(self) -> GatewayReloadResult | None:
        """Apply the newest stored device table after a settings apply.

        Scheduled from the synchronous config hook, so the gateway may be gone
        by the time it runs. Inside the bus lock it reads ``self._settings``
        rather than the settings captured at scheduling time: two rapid applies
        replace the task handle, the older coroutine sees it is no longer
        current and returns without touching the table, and the newer one
        applies whatever was stored last. `_apply_device_table` no-ops when that
        already matches the live table.
        """
        gateway = self._gateway
        if gateway is None:
            return None
        current = asyncio.current_task()
        async with gateway._lock:
            if self._reload_task is not current:
                self.logger.debug("Scheduled device-table reload superseded; nothing applied")
                return None
            settings = self._settings
            if settings is None or settings.port is None:
                return None
            return self._apply_device_table(gateway, settings)

    def _schedule_device_reload(self) -> None:
        """Schedule a live device-table reload from the synchronous config hook.

        The hook runs inside the framework's config-reload path and must return
        without waiting for the bus, so the swap runs as a task on the worker's
        loop. Keeping only the newest handle is the supersession mechanism: a
        later apply replaces the handle, or clears it when its table already
        matches the live one, and a reload seeing itself no longer current
        returns without touching the table.

        Raises:
            RuntimeError: When no loop is running (a direct call from a
                synchronous test); the hook then falls back to storing only.
        """
        self._reload_task = asyncio.get_running_loop().create_task(self._reload_devices())

    def _desired_settings(self) -> ModbusServiceSettings | None:
        """Settings a manual reload should apply, or `None` when unusable.

        `current_config_settings` is the same merged accessor `initialize`
        builds from; a bare worker (tests, or a section that never resolved)
        falls back to the stored copy.
        """
        resolved = self.current_config_settings(MODBUS_SECTION)
        settings = cast(ModbusServiceSettings, resolved) if resolved is not None else self._settings
        if settings is None or settings.port is None:
            return None
        return settings

    def _apply_device_table(self, gateway: ModbusGateway, settings: ModbusServiceSettings) -> GatewayReloadResult:
        """Diff the desired device table against the live one and swap it.

        The caller must hold ``gateway._lock`` so the diff and the swap are one
        atomic step against the request path. Device entries are built tolerantly
        (`build_device_configs`), so one entry whose plugin fails to construct is
        reported and the rest are still applied: added devices get a fresh
        runtime, removed devices are released, changed entries are replaced, and
        an unchanged entry keeps the exact runtime object it was serving with.
        """
        desired_devices, build_errors = build_device_configs(settings)
        errors = [GatewayReloadDeviceError(device_id=device_id, error=reason) for device_id, reason in build_errors]
        try:
            desired_config = to_gateway_config(settings, devices=desired_devices)
        except (GatewayConfigError, SerialConnectionConfigError) as exc:
            return GatewayReloadResult(applied=False, errors=errors, error=str(exc))

        live_devices = dict(gateway.config.devices)
        live_ids = set(live_devices)
        desired_ids = set(desired_devices)
        # A device whose new entry failed validation is not a removal: it keeps
        # whatever runtime it already serves with, so a config typo cannot take
        # a working device off the bus.
        failed_ids = {device_id for device_id, _ in build_errors}
        added_ids = desired_ids - live_ids
        removed_ids = live_ids - desired_ids - failed_ids
        changed_ids = {
            device_id for device_id in desired_ids & live_ids if desired_devices[device_id] != live_devices[device_id]
        }

        new_runtimes: dict[int, object] = {}
        for device_id in sorted(added_ids | changed_ids):
            try:
                new_runtimes[device_id] = gateway._build_device_runtime(desired_devices[device_id])
            except Exception as exc:
                errors.append(GatewayReloadDeviceError(device_id=device_id, error=str(exc)))
                self.logger.error("Failed to construct Modbus device %s during reload: %s", device_id, exc)
                failed_ids.add(device_id)

        added = sorted(device_id for device_id in added_ids if device_id in new_runtimes)
        rebuilt = sorted(device_id for device_id in changed_ids if device_id in new_runtimes)
        # Whatever is live and not rebuilt still serves: unchanged entries and
        # entries whose new config failed (those keep their previous runtime).
        unchanged = sorted((live_ids & (desired_ids | failed_ids)) - set(rebuilt))

        for device_id in sorted(removed_ids):
            runtime = gateway._devices.pop(device_id, None)
            live_devices.pop(device_id, None)
            self._dispose_runtime(device_id, runtime)
        for device_id in added:
            gateway._devices[device_id] = new_runtimes[device_id]
            live_devices[device_id] = desired_devices[device_id]
        for device_id in rebuilt:
            previous = gateway._devices.get(device_id)
            gateway._devices[device_id] = new_runtimes[device_id]
            live_devices[device_id] = desired_devices[device_id]
            self._dispose_runtime(device_id, previous)
        gateway.config.devices.clear()
        gateway.config.devices.update(live_devices)
        self._refresh_request_pdus()

        self._settings = settings
        restart_required = pending_restart_fields(desired_config, gateway.config)
        result = GatewayReloadResult(
            applied=True,
            added=len(added),
            removed=len(removed_ids),
            rebuilt=len(rebuilt),
            unchanged=len(unchanged),
            added_devices=added,
            removed_devices=sorted(removed_ids),
            rebuilt_devices=rebuilt,
            unchanged_devices=unchanged,
            errors=errors,
            restart_required=restart_required,
        )

        if result.added or result.removed or result.rebuilt or errors:
            self.logger.info(
                "Gateway device table reloaded: added=%d removed=%d rebuilt=%d unchanged=%d errors=%d",
                result.added,
                result.removed,
                result.rebuilt,
                result.unchanged,
                len(errors),
            )
        else:
            self.logger.debug("Gateway device table reload: no changes (%d unchanged devices)", result.unchanged)
        return result

    def _dispose_runtime(self, device_id: int, runtime: object | None) -> None:
        """Release a per-device runtime dropped or replaced by a reload.

        The gateway's `_DeviceRuntime` owns no OS resource — the serial client is
        shared and stays open — so production disposal is a no-op. A runtime type
        that does own one exposes ``close()``; it is called once, under the bus
        lock, after the table no longer references it.
        """
        if runtime is None:
            return
        close = getattr(runtime, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception as exc:
            self.logger.warning("Failed to close Modbus device %s runtime: %s", device_id, exc)

    def _refresh_request_pdus(self) -> None:
        """Rebuild the TCP server's cached request-PDU set after a device swap.

        `GatewayTcpServer` collects the union of custom request PDUs from
        ``config.devices`` once, at construction, so a device added live with a
        custom PDU would otherwise be undecodable. Recomputing the cache makes
        new connections decode it; connections already open keep their
        per-connection decoder, which is connection-scoped state.
        """
        server = self._tcp_server
        if server is None:
            return
        server._request_pdus = server._collect_request_pdus()

    def _apply_modbus_settings(self, settings: ModbusServiceSettings) -> None:
        """Validate and apply remote Modbus settings, live-building on first delivery.

        An unconfigured delivery (``port`` unset) is stored and logged as waiting.
        A configured delivery is validated through the conversion seam first — a
        bad device id, framer, or plugin path raises, which the framework reports
        as a failed apply. On a running gateway a device-table change schedules a
        live reload; the endpoint fields (bus, listener, default framer,
        unknown-device policy, bus retries, circuit breaker) keep their stored
        value until the process restarts. On a waiting worker the delivery
        triggers the "waiting → configured" transition by building the gateway
        live.

        The hook is synchronous (the framework invokes it inline, not awaited),
        so both the live build and the device-table reload are scheduled as tasks
        on the running loop rather than awaited here: blocking would hold the
        framework's config-reload lock for a full bus transaction. During startup
        the hook runs before `initialize` builds the gateway, so it only stores —
        `initialize` builds from the final merged settings to avoid a double
        build.
        """
        if settings.port is None:
            self._settings = settings
            self.logger.info("No Modbus configuration delivered; waiting for remote configuration")
            return

        desired = to_gateway_config(settings)  # validates; raises on bad config
        self._settings = settings

        gateway = self._gateway
        if gateway is not None:
            restart_fields = [
                _RESTART_FIELD_LABELS.get(name, name)
                for name in pending_restart_fields(desired, gateway.config)
                if name != "devices"
            ]
            device_note: str | None = None
            stored_only = False
            if desired.devices != gateway.config.devices:
                try:
                    self._schedule_device_reload()
                    device_note = "device-table change queued for live apply"
                except RuntimeError:
                    # No loop means no worker is running the hook: a direct
                    # synchronous call. Storing is the most that can be done.
                    device_note = "device-table change stored but not applied (no running event loop)"
                    stored_only = True
            elif self._reload_task is not None and not self._reload_task.done():
                # The newer table already matches the live one, so a reload
                # still pending from an earlier apply must not resurrect that
                # earlier table. Clearing the handle makes it see itself as
                # superseded and return without work.
                self._reload_task = None

            notes = ["Modbus settings applied"]
            if device_note:
                notes.append(device_note)
            if restart_fields:
                notes.append(f"restart required for: {', '.join(restart_fields)}")
            else:
                notes.append("no restart required")
            if restart_fields or stored_only:
                self.logger.warning("%s", "; ".join(notes))
            else:
                self.logger.info("%s", "; ".join(notes))
            return

        if not self._startup_complete:
            self.logger.info("Stored Modbus settings for gateway startup")
            return

        self.logger.info("Modbus configuration delivered; starting the gateway")
        self._pending_build = asyncio.get_running_loop().create_task(self._build_and_start_gateway(settings))

    @Manager(name="Telemetry")
    async def telemetry_loop(self) -> None:
        """Publish gateway telemetry to Valkey once per iteration.

        The manager runtime repeats this body forever with auto-restart on error.
        The write is guarded on `self.client` and runs even when the worker is
        unconfigured, so the UI observes ``configured=false``. Glide errors are
        logged at WARNING and reported to the transport health, which drives the
        reconnect — matching the heartbeat's error handling.
        """
        client = self.client
        if client is not None:
            payload = build_telemetry(self)
            try:
                await client.set(
                    self._telemetry_key,
                    value=self._telemetry_encoder.encode(payload),
                    expiry=ExpirySet(ExpiryType.SEC, TELEMETRY_TTL),
                )
            except (GlideConnectionError, RequestError, GlideTimeoutError) as exc:
                self.logger.log(logging.WARNING, "Failed to publish Modbus telemetry: %s", exc)
                self._health.report_failure(exc)
        await asyncio.sleep(TELEMETRY_INTERVAL)

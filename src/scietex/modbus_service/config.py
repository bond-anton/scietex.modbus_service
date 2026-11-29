"""Configuration models and YAML loader for the Modbus gateway service.

`ModbusServiceSettings` is the concrete constructor (L0) base and the validation
target of the framework's four-layer config merge. `modbus.yml` is the L1
bootstrap patch: a field-level map merged onto L0, then overlaid by the
framework's `config.yml` snapshot (L2) and the remote `modbus` section (L3). The
struct is kept deliberately thin: device-id range, framer resolvability, and
plugin dotted-path resolution are delegated to `GatewayConfig.__post_init__` via
`to_gateway_config`, so the YAML schema only constrains types and unknown fields.

The serial settings intentionally omit a ``framer`` field: the gateway selects
framing per device via `GatewayConfig.default_framer` (and each device's own
`framer`), so a framer on the serial connection is dead configuration. The
top-level ``port`` is the TCP listen port, while ``serial.port`` is the device
path — the two are unrelated and must not be conflated.
"""

from pathlib import Path

import msgspec
from scietex.hal.serial import (
    GatewayCircuitBreakerConfig,
    GatewayConfig,
    GatewayConfigError,
    GatewayDeviceConfig,
    ModbusSerialConnectionConfig,
)
from scietex.hal.serial.config.defaults import (
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    DEFAULT_TIMEOUT,
)

#: Remote-config section name the settings are registered under.
MODBUS_SECTION: str = "modbus"

#: Subdirectory under the shared config dir that namespaces this service's
#: files. The framework's ``config.yml`` snapshot and the service-owned
#: ``modbus.yml`` both live here, so services sharing one config dir (the
#: framework resolves a single dir for all scietex services) cannot collide.
MODBUS_CONFIG_SUBDIR: str = "modbus"

#: Filename of the service-owned L1 bootstrap patch in the config subdirectory.
MODBUS_CONFIG_FILE: str = "modbus.yml"


class ModbusDeviceSettings(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Per-device routing settings for a single Modbus device id.

    The device id itself is the dict key in `ModbusServiceSettings.devices`, not
    a field here, so the conversion seam can derive `GatewayDeviceConfig.device_id`
    from it and satisfy the gateway's ``key == device.device_id`` invariant.
    """

    framer: str = "RTU"
    decoder: str | None = None
    pdus: list[str] = msgspec.field(default_factory=list)
    translator: str | None = None


class ModbusSerialSettings(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Serial bus connection settings.

    ``port`` is the device path (e.g. ``/dev/ttyUSB0``). There is no ``framer``
    field: the gateway ignores the serial-level framer and selects framing per
    device from `GatewayConfig.default_framer` / `ModbusDeviceSettings.framer`.
    """

    port: str = "/dev/ttyUSB0"
    baudrate: int = DEFAULT_BAUDRATE
    bytesize: int = DEFAULT_BYTESIZE
    parity: str = DEFAULT_PARITY
    stopbits: int | float = DEFAULT_STOPBITS
    timeout: float | None = DEFAULT_TIMEOUT


class ModbusCircuitBreakerSettings(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Per-device circuit breaker settings.

    ``failure_threshold`` consecutive failures open the circuit for
    ``cooldown`` seconds; ``0`` disables the breaker.
    """

    failure_threshold: int = 3
    cooldown: float = 30.0


class ModbusServiceSettings(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Top-level Modbus gateway settings.

    ``port`` is the TCP listen port; ``serial.port`` is the device path. Device
    entries are keyed by device id so the key becomes the `device_id` when
    converted to `GatewayDeviceConfig` objects.

    ``port`` defaults to ``None`` (not configured): the worker then stays up
    with no gateway and waits for a remote configuration delivery instead of
    binding a default port.
    """

    serial: ModbusSerialSettings = ModbusSerialSettings()
    host: str = "0.0.0.0"
    port: int | None = None
    default_framer: str = "RTU"
    devices: dict[int, ModbusDeviceSettings] = msgspec.field(default_factory=dict)
    allow_unknown_devices: bool = False
    bus_retries: int = 0
    circuit_breaker: ModbusCircuitBreakerSettings = msgspec.field(default_factory=ModbusCircuitBreakerSettings)


#: Concrete L0 base for the framework's layered merge. A field absent from every
#: layer, or explicitly cleared with ``null``, resolves to the value here.
MODBUS_SETTINGS_DEFAULTS: ModbusServiceSettings = ModbusServiceSettings()


def read_modbus_config(conf_dir: Path | None, *, create_default: bool = True) -> dict[str, object]:
    """Read the L1 bootstrap patch from ``modbus/modbus.yml`` under the config directory.

    The service's files are namespaced in a ``modbus/`` subdirectory so they do
    not collide with other services sharing the framework's single config dir.
    The file (and, when missing, its directory) is only created when
    ``create_default=True`` (the bootstrap path). A ``None`` or non-directory
    ``conf_dir``, a missing file/directory with ``create_default=False``, or an
    unparseable file each raise `RuntimeError`. An existing-but-invalid file is
    left untouched regardless of ``create_default``.

    The return value is the raw ``modbus.yml`` mapping — the L1 patch the
    framework merges onto the L0 base and validates through
    `ModbusServiceSettings`. When the file is just created, the builtins of the
    default struct are returned so the patch is equivalent to an empty override.

    Args:
        conf_dir: Path to the configuration directory.
        create_default: Whether to create the directory and write a default
            ``modbus.yml`` when missing. Default ``True``.

    Returns:
        The parsed ``modbus.yml`` mapping as the L1 patch, or the builtins of the
        default `ModbusServiceSettings` when the file was just created.

    Raises:
        RuntimeError: If ``conf_dir`` is ``None`` or not a directory, the file
            is missing with ``create_default=False``, or the file cannot be parsed.
    """
    if not isinstance(conf_dir, Path):
        raise RuntimeError("Configuration dir was not set!")
    service_dir = conf_dir / MODBUS_CONFIG_SUBDIR
    if not service_dir.exists():
        if create_default:
            try:
                service_dir.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                raise RuntimeError(f"Failed to create configuration directory {service_dir}!") from exc
        else:
            raise RuntimeError(
                f"Configuration directory {service_dir} does not exist and create_default=False (no default generated)."
            )
    elif not service_dir.is_dir():
        raise RuntimeError(f"Provided configuration directory path {service_dir} is not a directory!")
    modbus_yml = service_dir.joinpath(MODBUS_CONFIG_FILE)
    if not modbus_yml.exists():
        if create_default:
            settings = ModbusServiceSettings()
            with open(modbus_yml, "wb") as f:
                f.write(msgspec.yaml.encode(settings))
            return msgspec.to_builtins(settings)
        raise RuntimeError(
            f"Modbus configuration file {modbus_yml} does not exist and create_default=False "
            "(pass create_default=True to generate defaults)."
        )
    try:
        with open(modbus_yml, "rb") as f:
            return msgspec.yaml.decode(f.read(), type=dict)
    except Exception as exc:
        raise RuntimeError(
            f"Failed to parse Modbus configuration file {modbus_yml}. Fix the file or remove it to regenerate defaults."
        ) from exc


def _device_config(device_id: int, device: ModbusDeviceSettings) -> GatewayDeviceConfig:
    """Build one gateway device entry, validating its plugin references.

    The device id is the settings dict key, not a field, so it is threaded in
    here to satisfy the gateway's ``key == device.device_id`` invariant.
    `GatewayDeviceConfig.__post_init__` is the validation point: it raises for
    an out-of-range id or an unresolvable framer/decoder/pdu/translator.
    """
    return GatewayDeviceConfig(
        device_id=device_id,
        framer=device.framer,
        decoder=device.decoder,
        pdus=device.pdus,
        translator=device.translator,
    )


def build_device_configs(settings: ModbusServiceSettings) -> tuple[dict[int, GatewayDeviceConfig], list[tuple[int, str]]]:
    """Build the device table device by device, isolating per-device failures.

    Constructing the whole table through `to_gateway_config` is all-or-nothing:
    one unresolvable plugin reference aborts the conversion, so a live reload
    could not report the bad entry while still applying the good ones. This
    variant validates each device independently. A failing device is returned
    in the error list and omitted from the table; the caller decides whether to
    keep its previously-running runtime.

    Args:
        settings: The service settings whose ``devices`` map is converted.

    Returns:
        A ``(devices, errors)`` pair: the successfully built table keyed by
        device id, and ``(device_id, reason)`` for every device that failed.
    """
    devices: dict[int, GatewayDeviceConfig] = {}
    errors: list[tuple[int, str]] = []
    for device_id, device in settings.devices.items():
        try:
            devices[device_id] = _device_config(device_id, device)
        except Exception as exc:
            # A bad device must not take the rest of the table down with it;
            # plugin resolution can raise import errors as well as gateway errors.
            errors.append((device_id, str(exc)))
    return devices, errors


def serial_connection_differs(desired, live) -> bool:
    """Whether two serial configs differ in a field the gateway opens the port with.

    ``ModbusSerialConnectionConfig`` does not implement value equality: two
    structurally identical instances compare unequal, so ``==`` would report a
    difference on every comparison. Only the fields the bus is opened with are
    compared.
    """
    fields = ("port", "baudrate", "bytesize", "parity", "stopbits", "timeout")
    return any(getattr(desired, name, None) != getattr(live, name, None) for name in fields)


#: Gateway fields baked in at construction that a device-table reload cannot
#: swap: the bus, the listener, the default framer, the unknown-device policy,
#: the retry count, and the circuit breaker are all captured by the running
#: gateway. They stay restart-required.
_RESTART_REQUIRED_FIELDS = ("host", "port", "default_framer", "allow_unknown_devices", "bus_retries")


def pending_restart_fields(desired: GatewayConfig, live: GatewayConfig) -> list[str]:
    """Name the settings ``desired`` changes that the running gateway has not picked up.

    Shared by telemetry (which reports the list to the UI) and the live reload
    (which applies the device table and must report the remainder). A device
    entry that differs keeps ``"devices"`` in the list, so a reload that could
    not construct one device still surfaces the unapplied part instead of
    reporting a clean swap.
    """
    pending = [name for name in _RESTART_REQUIRED_FIELDS if getattr(desired, name) != getattr(live, name)]
    if desired.devices != live.devices:
        pending.append("devices")
    if serial_connection_differs(desired.serial, live.serial):
        pending.append("serial")
    if desired.circuit_breaker != live.circuit_breaker:
        pending.append("circuit_breaker")
    return pending


def to_gateway_config(
    settings: ModbusServiceSettings,
    *,
    devices: dict[int, GatewayDeviceConfig] | None = None,
) -> GatewayConfig:
    """Convert service settings into a `GatewayConfig` for the gateway core.

    The device id is taken from each dict key so the gateway's invariant
    (``key == device.device_id``) holds. ``framer`` is intentionally not passed
    to `ModbusSerialConnectionConfig` — the gateway ignores it. Validation
    (device-id range, framer/decoder/pdu/translator resolution) is delegated to
    `GatewayConfig.__post_init__`, so `GatewayConfigError` and
    `SerialConnectionConfigError` propagate unchanged to the caller.

    The caller must only invoke this when ``settings.port is not None``:
    `GatewayConfig.port` is a strict ``int`` and an unconfigured port (``None``)
    has no listener to build. A ``None`` port raises `GatewayConfigError`.

    Args:
        settings: The service settings to convert.
        devices: Pre-built device table to use instead of converting
            ``settings.devices``. Live reload passes the per-device tolerant
            result of `build_device_configs` so an already-reported bad device
            does not fail the whole conversion, while the global settings are
            still validated by `GatewayConfig`.

    Returns:
        A `GatewayConfig` ready for `ModbusGateway`.

    Raises:
        GatewayConfigError: If ``settings.port is None`` or a global setting is invalid.
    """
    if settings.port is None:
        raise GatewayConfigError("Cannot build a gateway config: settings.port is None (no TCP listener to bind)")
    serial = ModbusSerialConnectionConfig(
        port=settings.serial.port,
        baudrate=settings.serial.baudrate,
        bytesize=settings.serial.bytesize,
        parity=settings.serial.parity,
        stopbits=settings.serial.stopbits,
        timeout=settings.serial.timeout,
    )
    if devices is None:
        devices = {device_id: _device_config(device_id, device) for device_id, device in settings.devices.items()}
    return GatewayConfig(
        serial=serial,
        host=settings.host,
        port=settings.port,
        default_framer=settings.default_framer,
        devices=devices,
        allow_unknown_devices=settings.allow_unknown_devices,
        bus_retries=settings.bus_retries,
        circuit_breaker=GatewayCircuitBreakerConfig(
            failure_threshold=settings.circuit_breaker.failure_threshold,
            cooldown=settings.circuit_breaker.cooldown,
        ),
    )

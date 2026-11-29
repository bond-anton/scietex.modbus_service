# Remote configuration

The service registers a `modbus` section with the framework's remote-config
system. An operator can push Modbus settings at runtime over the framework's
config channel (a Valkey key) instead of editing `modbus.yml` and restarting.

The section is **declarative and mostly restart-required**: applying it validates
and stores the desired settings. The serial port and TCP listener are
process-lifetime resources — reopening the bus and rebinding the listener on a
running worker is unsafe — so an endpoint change only logs that a restart is
needed. The per-device routing table is the exception: a device-table change is
applied live on every apply, and the `gateway.reload` control command re-applies
it on demand for diagnostics.

## How it is registered

`ModbusWorker.__init__` registers the section:

```python
self.register_config_settings(
    MODBUS_SECTION,          # "modbus"
    ModbusServiceSettings,
    apply=self._apply_modbus_settings,
    defaults=MODBUS_SETTINGS_DEFAULTS,               # L0 base
    bootstrap=lambda: read_modbus_config(self.conf_dir),  # L1 patch dict
)
```

`defaults` is the concrete L0 base; `bootstrap` returns the `modbus.yml` patch
dict. The framework seeds L0+L1 during `initialize()` and validates the merged
section against `ModbusServiceSettings` (`forbid_unknown_fields=True`, so a typo
is rejected), then calls the apply hook. The hook runs
`to_gateway_config(settings)` to validate declaratively — a bad device id,
framer, or plugin path raises, which the framework reports as a failed apply —
then stores the settings.

## Apply behavior

| Worker state | What happens on apply |
| --- | --- |
| **Before startup** (gateway not yet built) | Settings are stored; the gateway is built from them at startup. Logs `Stored Modbus settings for gateway startup`. |
| **Running** (gateway already built) | Settings are validated and stored. A changed device table schedules a live swap in the running gateway; one warning names the endpoint fields that still need a restart. |

Because the gateway is built **after** the framework applies its local and
remote config, a remote `modbus` section pushed before startup is reflected in
the gateway that starts. A section pushed after startup is stored; its device
table is applied live, its endpoint fields on the next restart.

### `gateway.reload`

The `gateway.reload` control task is the **manual** path: it re-applies the
device table without waiting for an apply, which is useful for diagnostics or
after a plugin became resolvable. A normal settings apply runs the same swap
automatically. It re-reads the merged `modbus` settings through the same
`current_config_settings` accessor startup builds from, diffs the device entries
against the live gateway, and:

- **adds** a new device (constructs and starts its runtime),
- **removes** a dropped device (drops and releases its runtime),
- **rebuilds** a changed device (replaces only that runtime),
- leaves an **unchanged** device serving with the exact runtime object it
  already had.

The swap runs under the gateway's bus lock, the same lock every request holds
for its transaction, so a reload cannot drop a runtime under a live request. A
device whose runtime fails to construct is reported in `errors` and does not
abort the others. The request takes no parameters; the result payload is JSON:

```json
{
  "applied": true,
  "added": 1, "added_devices": [3],
  "removed": 0, "removed_devices": [],
  "rebuilt": 0, "rebuilt_devices": [],
  "unchanged": 2, "unchanged_devices": [1, 2],
  "errors": [], "restart_required": [], "error": ""
}
```

`restart_required` lists endpoint settings that still differ and need a restart.
A reload with no changes is a no-op and logs one DEBUG line.

## Settings precedence

```
constructor default (L0)  <  modbus.yml (L1)  <  config.yml (L2)  <  remote modbus section (L3)
```

Each layer is a field-level patch (RFC 7396): a key absent from a layer inherits
the layer below, `null` clears it back to the L0 default, and a value sets it.
The remote section is authoritative when present. On every run the worker starts
from the L0 baseline, seeds the L1 bootstrap, and re-applies the local file and
remote source from scratch.

## `config:*` commands

The framework exposes three task types for remote config (available because the
service sets `remote_config_enabled=True`):

| Command | Purpose |
| --- | --- |
| `config:apply` | Apply an envelope (inline, or re-read the source of truth) |
| `config:store` | Persist the effective config to disk, remote, or both |
| `config:show` | Inspect the effective and declarative settings |

These are framework-level commands; their request/response schemas are
documented in the
[`scietex.service` remote-config guide](https://github.com/bond-anton/scietex.service/blob/main/docs/remote_config.md).

### `config:store` and `modbus.yml`

The framework now **auto-persists** the effective config to
`<conf_dir>/modbus/config.yml` on every successful remote apply at startup, not
only on an explicit `config:store`. The snapshot mirrors the last-applied remote
config and is re-applied ahead of the remote read on the next start.

`modbus.yml` is never rewritten by the framework; it stays a pure first-run
bootstrap. `config:store` remains available for explicit persistence to disk,
remote, or both (`target`).

## Restart-required fields

The endpoint fields are restart-required, because they are baked into the
running gateway at construction:

- `serial.*` — the serial port is opened once at startup.
- `host` / `port` — the TCP listener is bound once at startup.
- `default_framer`, `allow_unknown_devices`, `bus_retries` — captured by the
  `GatewayConfig` at construction.
- `circuit_breaker.*` — captured by the running gateway.

A remote apply of any of these validates and stores the value, but the running
gateway keeps its original configuration until the process restarts.
`devices` is **not** in this list: its entries are applied live on every apply
(and by `gateway.reload` on demand).

## Security

The framework's remote-config security model applies unchanged:

- **Allowlist by type.** Only fields representable in `ModbusServiceSettings`
  can be set remotely; `forbid_unknown_fields=True` rejects anything else.
- **Validate-before-swap.** A candidate is constructed through the real struct
  and validated by `to_gateway_config` before it is stored; a bad value is
  rejected with no state change.
- **Broker ACLs are the primary defense.** Anyone able to write the config key
  can influence worker behavior. Restrict those writes to trusted operators at
  the broker.

See the
[`scietex.service` security model](https://github.com/bond-anton/scietex.service/blob/main/docs/remote_config.md#security-model)
for the full contract.

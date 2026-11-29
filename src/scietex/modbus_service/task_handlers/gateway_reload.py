"""``gateway.reload`` control-plane task: re-apply the device table live.

The gateway is built once at startup and its per-device routing table is frozen
from that moment. A later remote-config delivery stores the new settings but
cannot apply them: the serial bus and TCP listener are process-lifetime
resources, so the worker only logs that a restart is required. That makes a
data-only change (a new device, a changed framer, a removed address) cost a full
restart, which also drops every unrelated in-flight read.

This command closes that gap for the part that is safe to swap: the per-device
routing table. It re-resolves the merged ``modbus`` settings through the same
layer merge startup uses, diffs the device entries against the live gateway, and
applies add/remove/rebuild without disturbing the serial bus or the listener.
Endpoint-level changes (serial port, TCP host/port, bus retries, default framer)
stay restart-required and are reported as such.

It is a control-plane task because it mutates the worker's own runtime state
rather than measuring anything.
"""

from collections.abc import Awaitable, Callable
from typing import ClassVar

import msgspec
from scietex.service.task_handler import (
    TaskCapabilities,
    TaskData,
    TaskHandler,
    TaskHandlerContext,
    TaskResult,
)

#: Canonical task name for the gateway device-table reload command.
GATEWAY_RELOAD_TASK_NAME = "gateway.reload"

#: Alias matching the framework's ``namespace:action`` convention used by the
#: sibling ``serial:list`` / ``drivers:list`` tasks.
GATEWAY_RELOAD_TASK_NAME_ALIAS = "gateway:reload"


class GatewayReloadDeviceError(msgspec.Struct, frozen=True):
    """One device that could not be added or rebuilt.

    Args:
        device_id: Modbus device id that failed.
        error: Why construction failed.
    """

    device_id: int
    error: str


class GatewayReloadResult(msgspec.Struct, frozen=True):
    """Structured outcome of a device-table reload.

    Args:
        applied: Whether the live gateway was found and the table swap ran.
        added: Number of devices added to the table.
        removed: Number of devices dropped from the table.
        rebuilt: Number of devices whose runtime was replaced.
        unchanged: Number of devices left serving with the same runtime object.
        added_devices: Device ids added, sorted.
        removed_devices: Device ids removed, sorted.
        rebuilt_devices: Device ids rebuilt, sorted.
        unchanged_devices: Device ids kept as-is, sorted.
        errors: Per-device construction failures; they are reported, not fatal.
        restart_required: Settings that differ but cannot be applied live.
        error: Why nothing was applied; empty when ``applied`` is true.
    """

    applied: bool
    added: int = 0
    removed: int = 0
    rebuilt: int = 0
    unchanged: int = 0
    added_devices: list[int] = msgspec.field(default_factory=list)
    removed_devices: list[int] = msgspec.field(default_factory=list)
    rebuilt_devices: list[int] = msgspec.field(default_factory=list)
    unchanged_devices: list[int] = msgspec.field(default_factory=list)
    errors: list[GatewayReloadDeviceError] = msgspec.field(default_factory=list)
    restart_required: list[str] = msgspec.field(default_factory=list)
    error: str = ""


class GatewayReloadHandler(TaskHandler):
    """Handle ``gateway.reload`` on the control lane.

    The task takes no parameters, so the request payload is ignored. The
    response is JSON-encoded for the same reason as ``serial:list``: the API
    serializes result bytes as base64 and the UI decodes them without a msgpack
    dependency.
    """

    control: ClassVar[bool] = True

    def __init__(
        self,
        name: str,
        context: TaskHandlerContext,
        *,
        reload: Callable[[], Awaitable[GatewayReloadResult]],
    ) -> None:
        """Initialize the handler with the worker's reload callback.

        Args:
            name: Handler lifecycle key.
            context: Narrow handler context supplied by the processor.
            reload: Awaitable returning the worker's structured reload result.
        """
        super().__init__(name, context)
        self._reload = reload

    @property
    def supported_tasks(self) -> list[str]:
        """Task types this handler serves."""
        return [GATEWAY_RELOAD_TASK_NAME, GATEWAY_RELOAD_TASK_NAME_ALIAS]

    async def handle(self, task_data: TaskData, *, capabilities: TaskCapabilities) -> TaskResult:
        """Run the reload and return its structured outcome.

        Per-device failures are carried in the payload, so a reload that keeps
        the other devices serving is still a success. A worker with no running
        gateway (or an unusable global config) returns an error result; retrying
        cannot help until the gateway is built or the config is fixed.
        """
        try:
            result = await self._reload()
        except Exception as exc:
            return TaskResult(
                status="error",
                error=str(exc),
                error_code="GATEWAY_RELOAD_FAILED",
                retryable=False,
            )
        return TaskResult(
            status="success" if result.applied else "error",
            error=result.error,
            error_code="" if result.applied else "GATEWAY_RELOAD_NOT_APPLIED",
            payload=msgspec.json.encode(result),
        )

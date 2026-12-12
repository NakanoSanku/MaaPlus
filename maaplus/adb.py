"""Optional ADB helpers. Device choice and recovery policy belong to the application."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from maa.controller import AdbController
from maa.toolkit import AdbDevice, Toolkit

if TYPE_CHECKING:
    from .runtime import Runtime


def discover_devices() -> tuple[AdbDevice, ...]:
    devices: dict[str, AdbDevice] = {}
    for device in Toolkit.find_adb_devices():
        if device.address:
            devices.setdefault(device.address, device)
    return tuple(devices.values())


def select_device(devices: Sequence[AdbDevice], serial: str | None = None) -> AdbDevice:
    """Select by exact address, or implicitly only when unambiguous."""
    if serial is None and len(devices) == 1:
        return devices[0]
    for device in devices:
        if device.address == serial:
            return device
    raise ValueError(f"No unique ADB device for {serial!r}. Available: {[d.address for d in devices]}")


def connect_device(device: AdbDevice, *, short_side: int | None = None) -> AdbController:
    controller = AdbController(
        adb_path=device.adb_path, address=device.address, screencap_methods=device.screencap_methods,
        input_methods=device.input_methods, config=device.config,
    )
    try:
        if short_side is not None and not controller.set_screenshot_target_short_side(short_side):
            raise RuntimeError(f"Failed to configure screenshot resolution for {device.address}")
        if not controller.post_connection().wait().succeeded:
            raise RuntimeError(f"Failed to connect to {device.address}")
    except BaseException:
        _release(controller)
        raise
    return controller


def reconnect_device(runtime: Runtime, serial: str, *, short_side: int | None = None) -> None:
    """Rediscover and rebind only the requested address, releasing unbound replacements."""
    device = select_device(discover_devices(), serial)
    replacement = connect_device(device, short_side=short_side)
    try:
        runtime.replace_controller(replacement)
    except BaseException:
        _release(replacement)
        raise


def _release(controller: AdbController) -> None:
    close = getattr(controller, "close", None)
    if callable(close):
        close()

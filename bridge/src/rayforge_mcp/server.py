"""MCP server for Rayforge.

Forwards tool calls over a localhost socket to the mcp_bridge addon
running inside Rayforge. Rayforge must be open with the addon enabled.
This server never controls the machine: the user starts jobs in Rayforge.
"""

import base64
import itertools
import json
import os
import socket
import threading
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP, Image

HOST = "127.0.0.1"
PORT = int(os.environ.get("RAYFORGE_MCP_PORT", "9877"))
TIMEOUT = 120.0

INSTRUCTIONS = """\
Edits the document open in Rayforge, a laser cutter and engraver app.
Units: millimetres. Positions (x, y) are machine coordinates of the
item's bounding box corner nearest the machine origin, the same values
Rayforge shows in its properties panel. Call get_document first to see
the work area, layers, items and steps.

Operations live on layers. Each layer has a workflow of steps
(ContourStep cuts or scores outlines, EngraveStep fills/rasters).
Every item on a layer gets all steps of that layer. To cut some shapes
and engrave others, put them on separate layers.

Step settings: power is a fraction 0.0-1.0 (0.3 = 30 %), cut_speed and
travel_speed are mm/min, passes is an integer. Call describe_step for
the full list of settings a step accepts.

Every document change is undoable in Rayforge (Ctrl+Z) or with the
undo tool. Call preview after changes to check the sheet visually.

Machine setup tools (list_machines, get_machine, install_device_profile,
create_machine_from_profile, set_connection, update_machine,
update_head, rotary, camera and macro tools) change Rayforge's machine
configuration instead of the document. They save immediately and are
not undoable, so call get_machine first and confirm with the user
before replacing settings they did not ask to change.

This server cannot start, frame or move the laser, and never sends
G-code; the user does that in Rayforge.
"""

mcp = FastMCP("rayforge", instructions=INSTRUCTIONS)


class BridgeError(RuntimeError):
    pass


class BridgeClient:
    def __init__(self, host: str, port: int):
        self._addr = (host, port)
        self._sock: socket.socket | None = None
        self._reader = None
        self._lock = threading.Lock()
        self._ids = itertools.count(1)

    def _connect(self):
        try:
            sock = socket.create_connection(self._addr, timeout=5.0)
        except OSError as e:
            raise BridgeError(
                f"Cannot reach Rayforge on {self._addr[0]}:{self._addr[1]}. "
                "Open Rayforge and enable the MCP Bridge addon."
            ) from e
        sock.settimeout(TIMEOUT)
        self._sock = sock
        self._reader = sock.makefile("rb")

    def _close(self):
        if self._sock is not None:
            self._sock.close()
        self._sock = None
        self._reader = None

    def call(self, method: str, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        with self._lock:
            for attempt in range(2):
                if self._sock is None:
                    self._connect()
                try:
                    return self._roundtrip(method, params)
                except (OSError, ConnectionError):
                    self._close()
                    if attempt == 1:
                        raise
        raise BridgeError("unreachable")

    def _roundtrip(self, method: str, params: dict[str, Any]) -> Any:
        assert self._sock is not None and self._reader is not None
        req_id = next(self._ids)
        line = json.dumps({"id": req_id, "method": method, "params": params})
        self._sock.sendall(line.encode("utf-8") + b"\n")
        raw = self._reader.readline()
        if not raw:
            raise ConnectionError("Rayforge closed the connection")
        response = json.loads(raw)
        if "error" in response:
            raise BridgeError(response["error"])
        return response.get("result")


bridge = BridgeClient(HOST, PORT)


@mcp.tool()
def get_document() -> dict:
    """Machine work area, layers with their items and steps, and stock."""
    return bridge.call("get_document")


@mcp.tool()
def import_file(
    path: str,
    mode: Literal["auto", "vector", "trace"] = "auto",
    layer_uid: str | None = None,
    x: float | None = None,
    y: float | None = None,
    width: float | None = None,
    height: float | None = None,
    angle: float | None = None,
    keep_ratio: bool = True,
) -> list:
    """Import an SVG, PNG, JPG, DXF or PDF file into the open document.

    mode: auto lets Rayforge decide (SVG as vectors, bitmaps as images),
    vector forces direct vector import, trace converts a bitmap to
    outlines. layer_uid picks the target layer, default is the active
    one. Rayforge adds default steps to a layer that has none, and for
    bitmaps that default is a Contour step, so add an EngraveStep and
    remove the Contour when the image should be engraved.
    x, y, width, height (mm) and angle (degrees) place the result;
    with keep_ratio, giving only width or height keeps proportions.
    Returns the new items.
    """
    return bridge.call(
        "import_file",
        path=path,
        mode=mode,
        layer_uid=layer_uid,
        x=x,
        y=y,
        width=width,
        height=height,
        angle=angle,
        keep_ratio=keep_ratio,
    )


@mcp.tool()
def transform(
    uids: list[str],
    x: float | None = None,
    y: float | None = None,
    width: float | None = None,
    height: float | None = None,
    angle: float | None = None,
    keep_ratio: bool = True,
) -> list:
    """Move, resize or rotate items. Several uids act as one group.

    Size is applied first, then rotation, then position. Omitted
    values stay unchanged.
    """
    return bridge.call(
        "transform",
        uids=uids,
        x=x,
        y=y,
        width=width,
        height=height,
        angle=angle,
        keep_ratio=keep_ratio,
    )


@mcp.tool()
def delete_items(uids: list[str]) -> dict:
    """Delete items from the document."""
    return bridge.call("delete_items", uids=uids)


@mcp.tool()
def add_layer(name: str) -> dict:
    """Add an empty layer and make it active. Add steps with add_step."""
    return bridge.call("add_layer", name=name)


@mcp.tool()
def set_active_layer(layer_uid: str) -> dict:
    """Make a layer active, so imports land on it."""
    return bridge.call("set_active_layer", layer_uid=layer_uid)


@mcp.tool()
def move_to_layer(uids: list[str], layer_uid: str) -> dict:
    """Move items to another layer."""
    return bridge.call("move_to_layer", uids=uids, layer_uid=layer_uid)


@mcp.tool()
def list_step_types() -> list:
    """Step types that add_step accepts, e.g. ContourStep, EngraveStep."""
    return bridge.call("list_step_types")


@mcp.tool()
def add_step(layer_uid: str, type: str) -> dict:
    """Add a step to a layer's workflow. Rayforge applies the best
    matching recipe, then you can adjust it with set_step."""
    return bridge.call("add_step", layer_uid=layer_uid, type=type)


@mcp.tool()
def remove_step(step_uid: str) -> dict:
    """Remove a step from its layer."""
    return bridge.call("remove_step", step_uid=step_uid)


@mcp.tool()
def describe_step(step_uid: str) -> dict:
    """All settings of a step with current value, range and meaning."""
    return bridge.call("describe_step", step_uid=step_uid)


@mcp.tool()
def set_step(
    step_uid: str,
    settings: dict[str, Any] | None = None,
    name: str | None = None,
) -> dict:
    """Change step settings, as one undo entry.

    settings example: {"power": 0.3, "cut_speed": 3000, "passes": 2}.
    Keys come from describe_step. power is 0.0-1.0, speeds are mm/min.
    """
    return bridge.call(
        "set_step", step_uid=step_uid, settings=settings, name=name
    )


@mcp.tool()
def list_recipes() -> list:
    """Saved material recipes (power, speed and more per material)."""
    return bridge.call("list_recipes")


@mcp.tool()
def apply_recipe(step_uid: str, recipe_uid: str) -> dict:
    """Apply a saved recipe's settings to a step."""
    return bridge.call(
        "apply_recipe", step_uid=step_uid, recipe_uid=recipe_uid
    )


@mcp.tool()
def preview() -> Image:
    """Screenshot of the Rayforge canvas after processing settles."""
    result = bridge.call("preview")
    return Image(data=base64.b64decode(result["png_base64"]), format="png")


@mcp.tool()
def save_project(path: str) -> dict:
    """Save the document as a Rayforge project (.ryp)."""
    return bridge.call("save_project", path=path)


@mcp.tool()
def undo() -> dict:
    """Undo the last change in Rayforge."""
    return bridge.call("undo")


@mcp.tool()
def redo() -> dict:
    """Redo the last undone change in Rayforge."""
    return bridge.call("redo")


# Machine configuration
#
# These change Rayforge's machine settings, not the document. Each
# change is saved to the machine's file at once and is not in the undo
# history. None of them moves the machine or fires the laser. Tools
# that take machine_id act on the active machine when it is omitted.


@mcp.tool()
def list_machines() -> list:
    """Machines configured in Rayforge: id, name, active flag, driver,
    connection arguments and whether it is connected."""
    return bridge.call("list_machines")


@mcp.tool()
def get_machine(machine_id: str | None = None) -> dict:
    """Full configuration of a machine: work area, axes, speeds, laser
    heads, rotary modules, cameras, macros, scan offsets and the G-code
    dialect. The config keys match the machine YAML file."""
    return bridge.call("get_machine", machine_id=machine_id)


@mcp.tool()
def list_device_profiles() -> dict:
    """Device profiles Rayforge can create machines from (built-in and
    user-installed), plus any profiles that failed to load."""
    return bridge.call("list_device_profiles")


@mcp.tool()
def install_device_profile(path: str) -> dict:
    """Install a device profile into Rayforge's user devices folder.

    path is a .rfdevice.zip (or any zip with device.yaml), a folder
    containing device.yaml and dialect.yaml, or a LightBurn .lbdev
    file. Installing a profile with the same name replaces it. Then
    call create_machine_from_profile.
    """
    return bridge.call("install_device_profile", path=path)


@mcp.tool()
def create_machine_from_profile(
    profile_name: str,
    name: str | None = None,
    activate: bool = True,
    remove_placeholders: bool = True,
) -> dict:
    """Create a machine from an installed device profile, the same way
    Rayforge's setup wizard does. With activate it becomes the active
    machine, and the untouched "Default Machine" placeholder Rayforge
    makes on first launch is removed."""
    return bridge.call(
        "create_machine_from_profile",
        profile_name=profile_name,
        name=name,
        activate=activate,
        remove_placeholders=remove_placeholders,
    )


@mcp.tool()
def set_active_machine(machine_id: str) -> dict:
    """Switch Rayforge to another machine. Disconnects the current one."""
    return bridge.call("set_active_machine", machine_id=machine_id)


@mcp.tool()
def remove_machine(machine_id: str) -> dict:
    """Delete a machine that is not active."""
    return bridge.call("remove_machine", machine_id=machine_id)


@mcp.tool()
def list_serial_ports() -> list:
    """Serial ports on this computer with description and USB
    vid:pid. A CH340 USB-serial adapter shows as 1a86:7523."""
    return bridge.call("list_serial_ports")


@mcp.tool()
def set_connection(
    args: dict[str, Any],
    driver: str | None = None,
    replace: bool = False,
    machine_id: str | None = None,
) -> dict:
    """Set how Rayforge connects to the machine.

    args are the driver's setup values, e.g. {"port":
    "/dev/cu.usbserial-110", "baudrate": 250000} for GrblSerialDriver.
    port also accepts a USB "vid:pid" such as "1a86:7523", which keeps
    working when the OS renames the port. Values are merged into the
    current ones unless replace is true. driver switches the driver
    class (e.g. GrblSerialDriver, GrblNetworkDriver) and resets its
    arguments to args. Rayforge rebuilds the driver and reconnects if
    auto_connect is on.
    """
    return bridge.call(
        "set_connection",
        args=args,
        driver=driver,
        replace=replace,
        machine_id=machine_id,
    )


@mcp.tool()
def list_machine_settings() -> dict:
    """Keys update_machine accepts, with units."""
    return bridge.call("list_machine_settings")


@mcp.tool()
def update_machine(
    settings: dict[str, Any], machine_id: str | None = None
) -> dict:
    """Change machine settings. Keys come from list_machine_settings.

    Example: {"axis_extents": [410, 390], "origin": "bottom_left",
    "max_travel_speed": 24000, "has_z": true,
    "bidir_offset_table": [[6000, 0.02], [12000, 0.1]]}.
    Speeds are mm/min, acceleration mm/s^2, lengths mm.
    """
    return bridge.call(
        "update_machine", settings=settings, machine_id=machine_id
    )


@mcp.tool()
def update_head(
    settings: dict[str, Any],
    head_uid: str | None = None,
    machine_id: str | None = None,
) -> dict:
    """Change a laser head. Default is the machine's first head.

    Keys are the head fields get_machine shows: name, max_power
    (S value at 100 %), frame_power_percent and focus_power_percent
    (0.0-1.0), frame_speed, spot_size_mm [x, y], focal_distance,
    laser_type (diode, co2, fiber), wavelength_nm, max_power_watts,
    pwm_frequency, pointer_offset [x, y], pointer_offset_enabled ...
    """
    return bridge.call(
        "update_head",
        settings=settings,
        head_uid=head_uid,
        machine_id=machine_id,
    )


@mcp.tool()
def add_rotary_module(
    settings: dict[str, Any],
    make_default: bool = True,
    machine_id: str | None = None,
) -> dict:
    """Add a rotary module. settings use the device profile format:
    name, axis (A, Y, Z ...), mode (true_4th_axis or
    axis_replacement), rotary_type (jaws or rollers), mm_per_rotation,
    default_diameter, roller_diameter, max_workpiece_length,
    reverse_axis, transform (4x4 row-major, translation = position)."""
    return bridge.call(
        "add_rotary_module",
        settings=settings,
        make_default=make_default,
        machine_id=machine_id,
    )


@mcp.tool()
def update_rotary_module(
    rotary_uid: str,
    settings: dict[str, Any],
    machine_id: str | None = None,
) -> dict:
    """Change a rotary module. Keys as in add_rotary_module, plus
    position [x, y, z] to move it."""
    return bridge.call(
        "update_rotary_module",
        rotary_uid=rotary_uid,
        settings=settings,
        machine_id=machine_id,
    )


@mcp.tool()
def remove_rotary_module(
    rotary_uid: str, machine_id: str | None = None
) -> dict:
    """Remove a rotary module."""
    return bridge.call(
        "remove_rotary_module", rotary_uid=rotary_uid, machine_id=machine_id
    )


@mcp.tool()
def set_macro(
    name: str,
    code: list[str] | str,
    uid: str | None = None,
    enabled: bool | None = None,
    machine_id: str | None = None,
) -> dict:
    """Add a G-code macro, or replace the one with this uid or name.

    Macros appear in Rayforge's macro menu for the user to run. This
    tool only stores them; it never sends G-code to the machine.
    """
    return bridge.call(
        "set_macro",
        name=name,
        code=code,
        uid=uid,
        enabled=enabled,
        machine_id=machine_id,
    )


@mcp.tool()
def remove_macro(uid: str, machine_id: str | None = None) -> dict:
    """Delete a macro."""
    return bridge.call("remove_macro", uid=uid, machine_id=machine_id)


@mcp.tool()
def list_camera_devices() -> dict:
    """Local camera device ids Rayforge can open (on macOS, 0 is
    usually the built-in camera). Probing can take a few seconds."""
    return bridge.call("list_camera_devices")


@mcp.tool()
def add_camera(
    device_id: str,
    name: str = "Camera",
    enabled: bool = True,
    machine_id: str | None = None,
) -> dict:
    """Add a local USB camera. Lens calibration and alignment are done
    by the user in Rayforge's Camera Wizard."""
    return bridge.call(
        "add_camera",
        device_id=device_id,
        name=name,
        enabled=enabled,
        machine_id=machine_id,
    )


@mcp.tool()
def update_camera(
    camera_id: str,
    settings: dict[str, Any],
    machine_id: str | None = None,
) -> dict:
    """Change camera fields such as name, enabled, device_id,
    transparency, brightness, contrast."""
    return bridge.call(
        "update_camera",
        camera_id=camera_id,
        settings=settings,
        machine_id=machine_id,
    )


@mcp.tool()
def remove_camera(camera_id: str, machine_id: str | None = None) -> dict:
    """Remove a camera from the machine."""
    return bridge.call(
        "remove_camera", camera_id=camera_id, machine_id=machine_id
    )


@mcp.tool()
def export_machine(directory: str, machine_id: str | None = None) -> dict:
    """Save the machine as a .rfdevice.zip device profile in directory,
    for backup or sharing. Same as Rayforge's Export button."""
    return bridge.call(
        "export_machine", directory=directory, machine_id=machine_id
    )


@mcp.tool()
def read_device_settings(machine_id: str | None = None) -> list:
    """Read the controller's firmware settings (GRBL $$), for backup.
    Read-only. The machine must be connected."""
    return bridge.call("read_device_settings", machine_id=machine_id)


def main():
    mcp.run()


if __name__ == "__main__":
    main()

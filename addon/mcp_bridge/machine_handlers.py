"""Machine configuration handlers for the MCP bridge.

These cover the setup a user does once per machine: install a device
profile, create a machine from it, choose the serial port, and tune
work area, speeds, laser head, rotary modules, cameras, scan offsets
and macros.

They call the same model methods as Rayforge's own settings pages and
setup wizard, so the UI updates live and every change is saved to the
machine's YAML file at once. Machine settings are not part of the
document, so they are not in the undo history.

None of these handlers moves the machine or fires the laser. Macros
are stored for the user to run from Rayforge; nothing here runs them.
The one handler that talks to the controller, read_device_settings,
only reads the firmware settings (GRBL ``$$``).
"""

import shutil
import threading
from enum import Enum
from pathlib import Path
from typing import Any

import numpy as np
from rayforge.camera.models.camera import Camera
from rayforge.machine.device.manager import _safe_filename
from rayforge.machine.device.profile import (
    MANIFEST_FILENAME,
    DeviceProfile,
)
from rayforge.machine.driver import get_driver_cls
from rayforge.machine.models.machine import Machine, Origin
from rayforge.machine.models.machine_panel import PanelOrientation
from rayforge.machine.models.macro import Macro
from rayforge.machine.models.rotary_module import RotaryModule
from rayforge.machine.transport.serial import SerialTransport

SETTINGS_READ_TIMEOUT = 30.0


def _plain(value: Any) -> Any:
    """Make model values JSON friendly."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _coerce_enum(current: Any, value: Any) -> Any:
    """Convert a string to the enum type of ``current``, by value or
    by name, so callers can pass "axis_replacement" or "Z". Also
    handles raygeo's Axis, which is not a Python Enum but has
    ``from_name``."""
    if not isinstance(value, str):
        return value
    cls = type(current)
    if not isinstance(current, Enum):
        from_name = getattr(cls, "from_name", None)
        return from_name(value) if from_name else value
    try:
        return cls(value)
    except ValueError:
        pass
    try:
        return cls[value.upper()]
    except KeyError:
        choices = [m.value for m in cls]
        raise ValueError(
            f"'{value}' is not a valid {cls.__name__}. Choices: {choices}"
        ) from None


def _coerce(current: Any, value: Any) -> Any:
    """Match the type of the current value: enums from strings and
    numpy arrays (e.g. a rotary transform) from lists."""
    if isinstance(current, np.ndarray) and isinstance(value, (list, tuple)):
        arr = np.array(value, dtype=np.float64)
        if arr.size != current.size:
            raise ValueError(
                f"Expected {current.size} numbers, got {arr.size}"
            )
        return arr.reshape(current.shape)
    return _coerce_enum(current, value)


def _call_setter(obj: Any, setter: str, value: Any) -> None:
    method = getattr(obj, setter)
    if isinstance(value, (list, tuple)) and setter in _MULTI_ARG_SETTERS:
        method(*value)
    else:
        method(value)


# Setters that take their value as several positional arguments.
_MULTI_ARG_SETTERS = {
    "set_axis_extents",
    "set_work_margins",
    "set_soft_limits",
    "set_z_extents",
    "set_spot_size",
    "set_pointer_offset",
    "set_position",
    "set_axis_position",
    "set_rotation",
}

# Head fields whose setter name does not follow set_<key>.
_HEAD_SETTER_ALIASES = {
    "frame_power_percent": "set_frame_power",
    "focus_power_percent": "set_focus_power",
    "spot_size_mm": "set_spot_size",
}

# Rotary fields whose setter name does not follow set_<key>.
_ROTARY_SETTER_ALIASES = {
    "position": "set_position",
}


def _set_soft_limits(m: Machine, v):
    if v is None:
        m.clear_soft_limits()
    else:
        m.set_soft_limits(*v)


def _set_plain(attr: str):
    """For machine fields that have no setter in Rayforge."""

    def apply(m: Machine, v):
        if getattr(m, attr) == v:
            return
        setattr(m, attr, v)
        m.changed.send(m)

    return apply


# key -> (apply(machine, value), description). Keys and units follow
# the machine YAML file and the device profile schema.
MACHINE_SETTINGS: dict[str, tuple[Any, str]] = {
    "name": (lambda m, v: m.set_name(v), "Display name"),
    "axis_extents": (
        lambda m, v: m.set_axis_extents(*v),
        "[width, height] of the work area in mm",
    ),
    "work_margins": (
        lambda m, v: m.set_work_margins(*v),
        "[left, top, right, bottom] margins in mm",
    ),
    "soft_limits": (
        _set_soft_limits,
        "[x_min, y_min, x_max, y_max] in mm, or null to clear",
    ),
    "soft_limits_enabled": (
        lambda m, v: m.set_soft_limits_enabled(bool(v)),
        "Refuse jogs and jobs outside the soft limits",
    ),
    "origin": (
        lambda m, v: m.set_origin(_coerce_enum(m.origin, v)),
        "Machine zero: " + ", ".join(o.value for o in Origin),
    ),
    "panel_orientation": (
        lambda m, v: m.set_panel_orientation(
            _coerce_enum(m.panel_orientation, v)
        ),
        "How the bed is drawn: "
        + ", ".join(o.value for o in PanelOrientation),
    ),
    "max_travel_speed": (
        lambda m, v: m.set_max_travel_speed(int(v)),
        "mm/min",
    ),
    "max_cut_speed": (lambda m, v: m.set_max_cut_speed(int(v)), "mm/min"),
    "acceleration": (lambda m, v: m.set_acceleration(int(v)), "mm/s^2"),
    "jog_speed": (lambda m, v: m.set_jog_speed(int(v)), "mm/min"),
    "home_on_start": (
        lambda m, v: m.set_home_on_start(bool(v)),
        "Home when Rayforge connects",
    ),
    "park_position_after_homing": (
        lambda m, v: m.set_park_position_after_homing(v),
        "[x, y] in mm to move to after homing, or null",
    ),
    "clear_alarm_on_connect": (
        lambda m, v: m.set_clear_alarm_on_connect(bool(v)),
        "Send the unlock command when connecting",
    ),
    "single_axis_homing_enabled": (
        lambda m, v: m.set_single_axis_homing_enabled(bool(v)),
        "Offer per-axis homing buttons",
    ),
    "has_z": (
        lambda m, v: m.set_has_z_axis(bool(v)),
        "Machine has a Z axis. Required for a rotary that replaces Z.",
    ),
    "z_extents": (
        lambda m, v: m.set_z_extents(*v),
        "[z_min, z_max] in mm (needs has_z)",
    ),
    "reverse_x_axis": (lambda m, v: m.set_reverse_x_axis(bool(v)), ""),
    "reverse_y_axis": (lambda m, v: m.set_reverse_y_axis(bool(v)), ""),
    "reverse_z_axis": (lambda m, v: m.set_reverse_z_axis(bool(v)), ""),
    "rotary_enabled_default": (
        lambda m, v: m.set_rotary_enabled_default(bool(v)),
        "New layers start with rotary enabled",
    ),
    "default_rotary_module_uid": (
        lambda m, v: m.set_default_rotary_module_uid(v),
        "uid of the rotary module new rotary layers use",
    ),
    "wcs_origin_is_workarea_origin": (
        lambda m, v: m.set_wcs_origin_is_workarea_origin(bool(v)),
        "",
    ),
    "gcode_precision": (
        lambda m, v: m.set_gcode_precision(int(v)),
        "Decimal places in G-code coordinates",
    ),
    "arc_tolerance": (lambda m, v: m.set_arc_tolerance(float(v)), "mm"),
    "supports_arcs": (lambda m, v: m.set_supports_arcs(bool(v)), "G2/G3"),
    "supports_curves": (
        lambda m, v: m.set_supports_curves(bool(v)),
        "Bezier moves",
    ),
    "bidir_offset_table": (
        lambda m, v: m.set_bidir_offset_table(v),
        "Bidirectional scan offset: [[speed mm/min, offset mm], ...]",
    ),
    "dialect_uid": (
        lambda m, v: m.set_dialect_uid(v),
        "G-code dialect to use",
    ),
    "auto_connect": (
        _set_plain("auto_connect"),
        "Connect automatically when Rayforge starts",
    ),
    "user_notes": (_set_plain("user_notes"), "Free-form notes (Markdown)"),
}


class MachineHandlers:
    def __init__(self, main_window, on_main):
        self._win = main_window
        self._on_main = on_main

    def methods(self) -> dict[str, Any]:
        return {
            "list_machines": self.list_machines,
            "get_machine": self.get_machine,
            "list_device_profiles": self.list_device_profiles,
            "install_device_profile": self.install_device_profile,
            "create_machine_from_profile": self.create_machine_from_profile,
            "set_active_machine": self.set_active_machine,
            "remove_machine": self.remove_machine,
            "list_serial_ports": self.list_serial_ports,
            "set_connection": self.set_connection,
            "list_machine_settings": self.list_machine_settings,
            "update_machine": self.update_machine,
            "update_head": self.update_head,
            "add_rotary_module": self.add_rotary_module,
            "update_rotary_module": self.update_rotary_module,
            "remove_rotary_module": self.remove_rotary_module,
            "set_macro": self.set_macro,
            "remove_macro": self.remove_macro,
            "list_camera_devices": self.list_camera_devices,
            "add_camera": self.add_camera,
            "update_camera": self.update_camera,
            "remove_camera": self.remove_camera,
            "export_machine": self.export_machine,
            "read_device_settings": self.read_device_settings,
        }

    # Helpers

    @property
    def _ctx(self):
        return self._win.doc_editor.context

    def _machine(self, machine_id: str | None) -> Machine:
        if machine_id:
            machine = self._ctx.machine_mgr.get_machine_by_id(machine_id)
            if machine is None:
                raise ValueError(f"No machine with id '{machine_id}'")
            return machine
        machine = self._ctx.config.machine
        if machine is None:
            raise ValueError("No active machine")
        return machine

    def _summary(self, machine: Machine) -> dict[str, Any]:
        active = self._ctx.config.machine
        return {
            "id": machine.id,
            "name": machine.name,
            "active": active is not None and active.id == machine.id,
            "placeholder": bool(machine.placeholder),
            "driver": machine.driver_name,
            "driver_args": _plain(machine.driver_args),
            "connected": machine.is_connected(),
            "source_profile_id": machine.source_profile_id,
        }

    def _machine_info(self, machine: Machine) -> dict[str, Any]:
        data = machine.to_dict(include_frozen_dialect=False)["machine"]
        info = {**self._summary(machine), "config": _plain(data)}
        dialect = machine.dialect
        if dialect is not None and hasattr(dialect, "to_dict"):
            info["dialect"] = _plain(dialect.to_dict())
        return info

    @staticmethod
    def _apply_settings(obj, settings: dict[str, Any], aliases: dict):
        """Apply {key: value} to a head or rotary module through its
        setters, falling back to a plain attribute plus a changed
        signal for fields Rayforge exposes without one. Every key and
        value is checked before anything changes."""
        plan = []
        for key, value in settings.items():
            setter = aliases.get(key, f"set_{key}")
            if hasattr(obj, setter):
                current = getattr(obj, key, None)
            elif hasattr(obj, key) and not callable(getattr(obj, key)):
                setter = None
                current = getattr(obj, key)
            else:
                raise ValueError(
                    f"'{key}' is not a setting of {type(obj).__name__}. "
                    f"Allowed: {sorted(set(obj.to_dict()) | set(aliases))}"
                )
            plan.append((key, setter, _coerce(current, value)))
        for key, setter, value in plan:
            if setter is not None:
                _call_setter(obj, setter, value)
            else:
                setattr(obj, key, value)
                obj.changed.send(obj)

    # Machines

    def list_machines(self, params):
        def read():
            mgr = self._ctx.machine_mgr
            return [self._summary(m) for m in mgr.get_machines()]

        return self._on_main(read)

    def get_machine(self, params):
        return self._on_main(
            lambda: self._machine_info(self._machine(params.get("machine_id")))
        )

    def list_device_profiles(self, params):
        def read():
            mgr = self._ctx.device_profile_mgr
            profiles = []
            for p in mgr.get_all():
                cfg = p.machine_config
                profiles.append(
                    {
                        "name": p.name,
                        "id": p.id,
                        "vendor": p.meta.vendor,
                        "model": p.meta.model,
                        "description": p.meta.description,
                        "driver": cfg.driver,
                        "axis_extents": cfg.axis_extents,
                        "source_dir": str(p.source_dir or ""),
                        "user_installed": bool(
                            p.source_dir
                            and mgr.install_dir
                            and Path(p.source_dir).parent
                            == Path(mgr.install_dir)
                        ),
                    }
                )
            return {
                "profiles": profiles,
                "load_errors": mgr.get_load_errors(),
            }

        return self._on_main(read)

    def install_device_profile(self, params):
        path = Path(params["path"]).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(str(path))

        def apply():
            mgr = self._ctx.device_profile_mgr
            summary = None
            if path.is_dir():
                if not (path / MANIFEST_FILENAME).exists():
                    raise ValueError(f"No {MANIFEST_FILENAME} in {path}")
                if mgr.install_dir is None:
                    raise RuntimeError("No device install directory")
                # Validate before copying anything.
                probe = DeviceProfile.from_path(path)
                dest = Path(mgr.install_dir) / _safe_filename(probe.name)
                if dest.resolve() != path:
                    if dest.exists():
                        shutil.rmtree(dest)
                    shutil.copytree(path, dest)
                profile = mgr.load_profile(dest)
            elif path.suffix.lower() == ".lbdev":
                profile, summary = mgr.install_from_lbdev(path)
            else:
                profile = mgr.install_from_zip(path)
            result = {
                "name": profile.name,
                "id": profile.id,
                "source_dir": str(profile.source_dir or ""),
            }
            if summary is not None:
                result["import_summary"] = _plain(vars(summary))
            return result

        return self._on_main(apply)

    def create_machine_from_profile(self, params):
        """Same steps as Rayforge's setup wizard: create, activate, and
        drop the untouched placeholder machine."""

        def apply():
            ctx = self._ctx
            profile = ctx.device_profile_mgr.get(params["profile_name"])
            if profile is None:
                names = [p.name for p in ctx.device_profile_mgr.get_all()]
                raise ValueError(
                    f"No device profile '{params['profile_name']}'. "
                    f"Installed: {names}"
                )
            machine = profile.create_machine(ctx)
            if params.get("name"):
                machine.set_name(params["name"])
            removed = []
            if params.get("activate", True):
                mgr = ctx.machine_mgr
                mgr.set_active_machine(machine)
                ctx.config.set_setup_completed(True)
                if params.get("remove_placeholders", True):
                    for placeholder in mgr.get_placeholder_machines():
                        if placeholder.id != machine.id:
                            removed.append(placeholder.id)
                            mgr.remove_machine(placeholder.id)
            info = self._machine_info(machine)
            info["removed_placeholders"] = removed
            return info

        return self._on_main(apply)

    def set_active_machine(self, params):
        def apply():
            machine = self._machine(params["machine_id"])
            self._ctx.machine_mgr.set_active_machine(machine)
            return {"switching_to": machine.id, "name": machine.name}

        return self._on_main(apply)

    def remove_machine(self, params):
        def apply():
            machine = self._machine(params["machine_id"])
            active = self._ctx.config.machine
            if active is not None and active.id == machine.id:
                raise ValueError(
                    "Cannot remove the active machine. "
                    "Activate another machine first."
                )
            self._ctx.machine_mgr.remove_machine(machine.id)
            return {"removed": machine.id}

        return self._on_main(apply)

    # Connection

    def list_serial_ports(self, params):
        ports = []
        for info in SerialTransport.list_port_info():
            entry = {
                "device": info.device,
                "description": info.description,
                "manufacturer": info.manufacturer,
            }
            if info.vid is not None:
                entry["vid_pid"] = f"{info.vid:04x}:{info.pid or 0:04x}"
            ports.append(entry)
        return ports

    def set_connection(self, params):
        """Set driver and its arguments (port, baudrate, host, ...).

        Arguments are merged into the current ones unless replace is
        true. Rayforge rebuilds the driver and, with auto_connect,
        reconnects on its own.
        """

        def apply():
            machine = self._machine(params.get("machine_id"))
            driver_name = params.get("driver")
            args = {k: v for k, v in (params.get("args") or {}).items()}
            if driver_name and driver_name != machine.driver_name:
                driver_cls = get_driver_cls(driver_name, default=None)
                if driver_cls is None:
                    raise ValueError(f"Unknown driver '{driver_name}'")
                machine.set_driver(driver_cls, args)
            else:
                if params.get("replace"):
                    new_args = args
                else:
                    new_args = {**(machine.driver_args or {}), **args}
                machine.set_driver_args(new_args)
            return self._summary(machine)

        return self._on_main(apply)

    # Settings

    def list_machine_settings(self, params):
        return {key: desc for key, (_, desc) in MACHINE_SETTINGS.items()}

    def update_machine(self, params):
        settings = dict(params.get("settings") or {})
        unknown = sorted(set(settings) - set(MACHINE_SETTINGS))
        if unknown:
            raise ValueError(
                f"Unknown machine settings {unknown}. "
                f"Allowed: {sorted(MACHINE_SETTINGS)}"
            )

        def apply():
            machine = self._machine(params.get("machine_id"))
            # has_z first: z_extents and rotary need the Z axis to exist.
            for key in sorted(settings, key=lambda k: k != "has_z"):
                MACHINE_SETTINGS[key][0](machine, settings[key])
            return self._machine_info(machine)

        return self._on_main(apply)

    def update_head(self, params):
        def apply():
            machine = self._machine(params.get("machine_id"))
            uid = params.get("head_uid")
            head = (
                machine.get_head_by_uid(uid)
                if uid
                else machine.get_default_head()
            )
            if head is None:
                raise ValueError(f"No head with uid '{uid}'")
            self._apply_settings(
                head, params.get("settings") or {}, _HEAD_SETTER_ALIASES
            )
            return _plain(head.to_dict())

        return self._on_main(apply)

    # Rotary modules

    def add_rotary_module(self, params):
        """Build a rotary module from the device profile's
        rotary_modules entry format and add it."""

        def apply():
            machine = self._machine(params.get("machine_id"))
            module = RotaryModule.from_dict(dict(params["settings"]))
            machine.add_rotary_module(module)
            if params.get("make_default"):
                machine.set_default_rotary_module_uid(module.uid)
            return _plain(module.to_dict())

        return self._on_main(apply)

    def _rotary(self, machine: Machine, uid: str) -> RotaryModule:
        module = machine.get_rotary_module_by_uid(uid)
        if module is None:
            raise ValueError(f"No rotary module with uid '{uid}'")
        return module

    def update_rotary_module(self, params):
        def apply():
            machine = self._machine(params.get("machine_id"))
            module = self._rotary(machine, params["rotary_uid"])
            self._apply_settings(
                module, params.get("settings") or {}, _ROTARY_SETTER_ALIASES
            )
            return _plain(module.to_dict())

        return self._on_main(apply)

    def remove_rotary_module(self, params):
        def apply():
            machine = self._machine(params.get("machine_id"))
            module = self._rotary(machine, params["rotary_uid"])
            machine.remove_rotary_module(module)
            return {"removed": module.uid}

        return self._on_main(apply)

    # Macros

    def set_macro(self, params):
        """Add a macro, or replace the code of the one with the same
        uid or name. Macros are only stored; the user runs them."""

        def apply():
            machine = self._machine(params.get("machine_id"))
            name = params["name"]
            code = params["code"]
            if isinstance(code, str):
                code = code.splitlines()
            uid = params.get("uid")
            existing = machine.macros.get(uid) if uid else None
            if existing is None:
                existing = next(
                    (m for m in machine.macros.values() if m.name == name),
                    None,
                )
            if existing is None:
                macro = Macro(name=name, code=list(code))
                if "enabled" in params:
                    macro.enabled = bool(params["enabled"])
                machine.add_macro(macro)
            else:
                macro = existing
                macro.name = name
                macro.code = list(code)
                if "enabled" in params:
                    macro.enabled = bool(params["enabled"])
                machine.changed.send(machine)
            return macro.to_dict()

        return self._on_main(apply)

    def remove_macro(self, params):
        def apply():
            machine = self._machine(params.get("machine_id"))
            uid = params["uid"]
            if uid not in machine.macros:
                raise ValueError(f"No macro with uid '{uid}'")
            machine.remove_macro(uid)
            return {"removed": uid}

        return self._on_main(apply)

    # Cameras

    def list_camera_devices(self, params):
        # Probing opens each device with OpenCV, so keep it off the
        # GTK thread. Same call the camera selection dialog makes.
        from rayforge.camera.source.factory import list_local_device_ids

        return {"local_device_ids": list_local_device_ids()}

    def add_camera(self, params):
        def apply():
            machine = self._machine(params.get("machine_id"))
            camera = Camera(
                params.get("name") or "Camera",
                str(params["device_id"]),
            )
            camera.enabled = bool(params.get("enabled", True))
            machine.add_camera(camera)
            return _plain(camera.to_dict())

        return self._on_main(apply)

    def _camera(self, machine: Machine, camera_id: str) -> Camera:
        for camera in machine.cameras:
            if camera.id == camera_id:
                return camera
        raise ValueError(f"No camera with id '{camera_id}'")

    def update_camera(self, params):
        """Set simple camera properties (name, enabled, device_id,
        transparency, brightness, contrast, ...). Lens calibration and
        alignment belong to Rayforge's Camera Wizard."""

        def apply():
            machine = self._machine(params.get("machine_id"))
            camera = self._camera(machine, params["camera_id"])
            for key, value in (params.get("settings") or {}).items():
                if key == "device_id":
                    camera.source_config = {
                        **camera.source_config,
                        "device_id": str(value),
                    }
                    continue
                prop = getattr(type(camera), key, None)
                if not isinstance(prop, property) or prop.fset is None:
                    raise ValueError(f"'{key}' is not a settable camera field")
                setattr(camera, key, value)
            return _plain(camera.to_dict())

        return self._on_main(apply)

    def remove_camera(self, params):
        def apply():
            machine = self._machine(params.get("machine_id"))
            camera = self._camera(machine, params["camera_id"])
            machine.remove_camera(camera)
            return {"removed": camera.id}

        return self._on_main(apply)

    # Backup

    def export_machine(self, params):
        """Write the machine as a shareable .rfdevice.zip, the same file
        Rayforge's Export button makes."""
        dest = Path(params["directory"]).expanduser().resolve()

        def apply():
            machine = self._machine(params.get("machine_id"))
            ctx = self._ctx
            path = ctx.device_profile_mgr.export_machine(
                machine, dest, ctx.model_mgr
            )
            return {"path": str(path)}

        return self._on_main(apply)

    def read_device_settings(self, params):
        """Read the controller's firmware settings (GRBL ``$$``).

        Read-only: sends the driver's settings query and waits for the
        reply. The machine must be connected.
        """
        machine = self._on_main(
            lambda: self._machine(params.get("machine_id"))
        )
        if not self._on_main(machine.is_connected):
            raise ConnectionError(f"Machine '{machine.name}' is not connected")

        done = threading.Event()
        box: dict[str, Any] = {}

        def on_updated(sender, var_sets=None, **kwargs):
            box["var_sets"] = var_sets or []
            done.set()

        def on_error(sender, error=None, **kwargs):
            box["error"] = error
            done.set()

        machine.settings_updated.connect(on_updated, weak=False)
        machine.settings_error.connect(on_error, weak=False)
        try:
            self._on_main(machine.refresh_settings)
            if not done.wait(SETTINGS_READ_TIMEOUT):
                raise TimeoutError("Controller did not return its settings")
        finally:
            machine.settings_updated.disconnect(on_updated)
            machine.settings_error.disconnect(on_error)
        if "error" in box:
            raise ConnectionError(str(box["error"]))

        def serialize():
            groups = []
            for var_set in box["var_sets"]:
                groups.append(
                    {
                        "title": getattr(var_set, "title", None),
                        "settings": [
                            {
                                "key": var.key,
                                "label": var.label,
                                "value": _plain(var.value),
                            }
                            for var in var_set
                        ],
                    }
                )
            return groups

        return self._on_main(serialize)

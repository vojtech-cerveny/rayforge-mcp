# rayforge-mcp

An MCP server that lets Claude (or any MCP client) edit the document open in
[Rayforge](https://github.com/barebaric/rayforge) and set up the machine it
runs on. You describe what to engrave, the agent draws or picks an SVG/PNG,
imports it, lays out the sheet and sets power, speed and passes. It can also
do the first-time machine setup: install a device profile, create the
machine, pick the serial port, and fill in what a profile cannot carry, such
as scan offsets, macros and cameras. You check the result in Rayforge and
press Start yourself. The server has no tool that frames, homes, jogs or runs
the laser, and that is on purpose.

It has two parts, the same split as the SketchUp MCP:

- `addon/` is a Rayforge addon (`mcp_bridge`). When the main window opens it
  listens on `127.0.0.1:9877` for line-delimited JSON requests and runs them
  on the GTK main thread through the editor's own command objects. Every
  change lands in Rayforge's undo history.
- `bridge/` is a small stdio MCP server (Python, `mcp` SDK). It forwards each
  tool call to the addon over that socket.

Built against Rayforge 1.11.2 (addon API 21); the machine setup tools were
tested against Rayforge 1.14.0 (addon API 24) on macOS. The import path uses
two private `FileCmd` methods, so check `import_file` after a Rayforge
upgrade.

## Install

Link the addon into Rayforge's user addon directory, then restart Rayforge:

```sh
ln -sfn "$PWD/addon" "$HOME/Library/Application Support/rayforge/addons/mcp_bridge"
```

On Linux the directory is `~/.config/rayforge/addons/`.

Register the MCP server with Claude Code:

```sh
claude mcp add rayforge -- uvx --from /path/to/rayforge-mcp/bridge rayforge-mcp
```

Set `RAYFORGE_MCP_PORT` on both sides to use another port.

## Tools

| Tool | What it does |
|---|---|
| `get_document` | Work area, layers, items with position and size, steps with power/speed/passes |
| `import_file` | Import SVG/PNG/JPG/DXF/PDF, optionally onto a layer and at a position and size |
| `transform` | Move, resize, rotate one item or several as a group |
| `delete_items` | Remove items |
| `add_layer`, `set_active_layer`, `move_to_layer` | Split work into layers, one set of steps per layer |
| `list_step_types`, `add_step`, `remove_step` | Contour (cut/score) and Engrave steps per layer |
| `describe_step`, `set_step` | Read and change any step setting, as one undo entry |
| `list_recipes`, `apply_recipe` | Use saved material recipes |
| `preview` | PNG screenshot of the Rayforge canvas |
| `save_project` | Save as `.ryp` |
| `undo`, `redo` | Rayforge history |

Positions are machine coordinates in mm, the same numbers the Rayforge
properties panel shows. Power is a fraction from 0.0 to 1.0. Speeds are
mm/min.

### Machine setup

These change Rayforge's machine configuration rather than the document. They
call the same model methods as Rayforge's settings pages and setup wizard, so
the UI updates live and each change is saved to the machine's YAML file at
once. Machine settings are not in Rayforge's undo history; use
`export_machine` first if you want a backup. Tools that take `machine_id` use
the active machine when it is left out.

| Tool | What it does |
|---|---|
| `list_machines`, `get_machine` | Machines with connection state; full config of one, including heads, rotary modules, cameras, macros, scan offsets and the G-code dialect |
| `list_device_profiles`, `install_device_profile` | Built-in and user profiles; install a `.rfdevice.zip`, a profile folder or a LightBurn `.lbdev` |
| `create_machine_from_profile` | Create a machine the way the setup wizard does, make it active and remove the first-launch placeholder |
| `set_active_machine`, `remove_machine` | Switch or delete machines |
| `list_serial_ports`, `set_connection` | Ports with USB `vid:pid`; set driver, port (path or `vid:pid`) and baud rate |
| `list_machine_settings`, `update_machine` | Work area, origin, speeds, acceleration, Z axis, soft limits, homing, bidirectional scan offset table, default rotary, notes ... |
| `update_head` | Laser head: max power (S value), frame power, spot size, wavelength, pointer offset ... |
| `add_rotary_module`, `update_rotary_module`, `remove_rotary_module` | Rotary modules in the device-profile format |
| `set_macro`, `remove_macro` | Store G-code macros for the user to run from Rayforge (saved positions, firmware toggles) |
| `list_camera_devices`, `add_camera`, `update_camera`, `remove_camera` | Local USB cameras; lens calibration and alignment stay in Rayforge's Camera Wizard |
| `export_machine` | Write the machine as a `.rfdevice.zip` |
| `read_device_settings` | Read the controller's firmware settings (GRBL `$$`) for backup; read-only, needs a connected machine |

None of these moves the machine or sends G-code. Macros are stored, not run.

## Security

The socket binds to localhost only, but any local process can connect to it
and edit the open document or the machine configuration, including the
macros a user may later run. Apart from `read_device_settings`, which asks the
controller for its settings, it cannot reach the machine driver.

## License

MIT, same as Rayforge. See [LICENSE](LICENSE).

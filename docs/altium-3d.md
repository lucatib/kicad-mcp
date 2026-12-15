# Altium 3D import

Status: implemented and verified on CS3100B through the KiCad MCP server.

The importer reads ComponentBodies6 by component index. Board-space polygons
are transformed into the footprint frame, reversing placement rotation and
back-side reflection. Extruded profiles use source height limits. Cylinders
use their own centre, radius and height with 96 facets. Native bodies are
stored as project-relative VRML for KiCad rendering. Keep the token/ directory with the board.
Both boards reference `${KIPRJMOD}/token/Altium_body_<index>.wrl`. VRML meshes are not STEP solids.

Embedded STEP links are checked against the board model data. Free STEP
models are extracted into separate files and placed on board-only carriers
in a separate _assembly.kicad_pcb using the measured board translation,
model Z offset and rotations. The main PCB and schematic have no carriers.
The import report records counts and geometry_3d.losses. Public imports
report gaps and internal imports flag them as blocking. Unsupported cases
include tilted native bodies, independent back-side models and files with
only ShapeBasedComponentBodies6 geometry.

## Regression result

345 source bodies comprised 125 attached STEP instances on 113 footprints,
161 extrusions, 58 cylinders and one independent enclosure. Native geometry
covered 87 footprints including one with STEP. The resulting union is 199
of 219 with the other 20 lacking source bodies. The independently recovered
STEP matched the decompressed source byte for byte. KiCad rendered both
boards. The main PCB passed net comparison and schematic parity. Linked
production panels remain informational. This check covers 3D recovery,
not manufacturing sign-off or a tolerance-certified mechanical comparison.

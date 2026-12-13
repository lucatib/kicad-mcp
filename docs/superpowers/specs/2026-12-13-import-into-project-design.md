# Import into an existing project: `mode` for import_pdf, import_image, import_pdf_image

## Intent

A schematic read from a PDF or a picture often belongs to a project the user
already has open: one more page of it. The three import tools can add what
they read to an existing project as new sheets, instead of always making a
new project.

## Options (all three tools)

- `mode="new"`: a new project, as today.
- `mode="add"`: the pages read become new sheets of an existing project:
  `project` (a `.kicad_pro`, its root `.kicad_sch`, or its folder), or, when
  `project` is not given, the project open in KiCad. No open project found:
  `ToolInputError` saying so and to pass `project`.
- `mode="auto"` (default): `add` to the open project when exactly one page is
  imported and a project is open in KiCad; otherwise `new`.
- The report says `mode_used` (`new` or `add`), the target project and why
  (`"one page and <project> open in KiCad"`, `"several pages"`,
  `"no project open"`, `"several projects open"`, `"asked"`).

`output_dir` and `project_name` apply to `new` only (ignored, and said so, with `add`).

## Which project is open

KiCad 10 has no schematic IPC, so, in order:

1. The PCB editor is open (live IPC): the project of its board file.
2. KiCad is running (a `kicad`, `eeschema` or `pcbnew` process) and
   `%APPDATA%/kicad/<version>/kicad.json` (`~/.config/kicad/<version>` on
   Linux, `~/Library/Preferences/kicad/<version>` on macOS) lists exactly one
   existing project in `system.open_projects`.
3. Otherwise none (several listed: none, reason `"several projects open"`).

## Adding sheets

- Each page becomes a sheet under the root schematic, through
  `project.add_sheet` (sheet symbol, instance paths, page number, checked
  write). Sheet name `<source stem>` (one page) or `<source stem> p<N>`,
  made unique; file `<sanitised name>.kicad_sch`, made unique in the folder.
  Placed in a free column right of the root's existing sheet symbols.
- The sheet file is the page written by `pdf.to_kicad.SheetWriter.page_doc`
  with the existing root's uuid and the project's name, so its symbol
  instances carry the path `/<root uuid>/<sheet uuid>`.
- Symbols go to the project library `<project>_imported.kicad_sym` (created,
  or extended: existing symbols kept, new names made unique) and that library
  is added to the project's `sym-lib-table` when missing.
- Designators: those already used anywhere in the project are taken; a page's
  part with a taken designator is renamed (`R1` -> `R901`, as for repeats) and
  listed in `to_review.designators_given`.
- Nets: supply symbols join the project's supplies by name (KiCad's rule).
  Net labels of the new sheets are global labels, so they join each other and
  the project's global labels; the project's local labels do not join (KiCad's
  rule; said in `limits`). With `net_scope="page"` labels stay local.
- Check: KiCad's netlist of the whole project, restricted to the pins of the
  new parts, against the netlist read from the pages. Pins of existing parts
  on a joined net are not mismatches.
- KiCad may have the root open: the write is checked (nothing written if the
  file changed since it was read) and the report carries `kicad_reload` with
  "save in KiCad before importing; then File > Revert in the Schematic
  Editor", shown as an alert as board edits do.

## Non-goals

- Adding to a sheet other than the root.
- Merging local labels of existing sheets with the new pages' nets.

## Anti-goals

- Writing into a project the user did not mean: `auto` adds only on one page
  and exactly one open project, and the report always names where it went.
- Losing the user's work: never overwrite an existing file other than the
  root schematic (checked write), the library (extended) and `sym-lib-table`.

## Approaches

- A. A parameter on the three tools (chosen): one way to import, the user asked
  for options `new` / `add` on the existing tools.
- B. A separate `add_imported_sheet` tool: more commands, which the user
  wants fewer of.

# Import into an existing project Implementation Plan

## Verification · 2026-12-20

[x] records the delivered outcome or current equivalent. [-] marks an
obsolete intermediate step. Original instructions below are historical.
No original red test runs or exact commit sequence are asserted.

Tasks 1–3 shipped together in 9c6f61a. See pdf/target.py,
pdf/project.py, pdf/to_kicad.py, project.py and the PDF and image importers.
tests/test_import_target.py covers detection and mode selection.
tests/test_import_into_project.py covers sheet creation, clashes, power,
repeated imports and stale-root rollback. Added a scanned PDF add-mode
test alongside the vector PDF and picture cases. All three server
docstrings and README describe mode and project. The historical claim
of byte identity across the refactor was not independently verified.

Full run started at 142d2cf before the three new tests were collected.
`pytest -n 4 -m "" -q -rs` included slow tests, with 1,353 passed and
56 skipped outside these five plans. A separate run on the updated
checkout (1b98879) passed all five TestVerifiedTool cases and all
three new tests.

**Goal:** `mode="new" | "add" | "auto"` and `project` on import_pdf, import_image and import_pdf_image: pages read become new sheets of an existing project.

**Architecture:** `pdf/target.py` decides where pages go (open project detection, mode rules). `pdf/project.py` gains `add_pages`, which writes each page as a sheet file, appends the sheet symbol to the root with `project.add_sheet` (given the sheet uuid), extends a project library, and checks the netlist on the new parts only. The three importers pick `write_project` or `add_pages` from the target.

**Tech Stack:** Python, kicad-cli, kipy (live board path).

**Spec:** docs/superpowers/specs/2026-12-13-import-into-project-design.md

## Global Constraints

- `mode` default `"auto"`; values exactly `"new"`, `"add"`, `"auto"`; anything else ToolInputError.
- `auto` with `output_dir` or `project_name` given: `new` (reason `"output_dir or project_name given"`).
- Project library nickname `<project>_imported`, file `<project folder>/<project>_imported.kicad_sym`.
- No file outside the new sheet files, the library, `sym-lib-table` and the root schematic is written in `add` mode; no import_report.json in the user's project (report returned only).
- Root schematic write is checked (`schematic.write_checked`); on refusal the new sheet files, library and table are restored to what they were.
- No commits (user's standing rule).

## Review Focus

- Detection must not pick a project KiCad is not running with: kicad.json keeps last session's `open_projects` after KiCad exits.
- Designators already used anywhere in the hierarchy (sub-sheets, multi-unit `U1A`) are renamed, never duplicated.
- `#PWR` references continue after the project's highest.
- Adding twice the same picture: second sheet name and file get a suffix, not an overwrite.
- A project whose root has no sheet symbols yet (flat project): the new sheet symbol lands in free space.

---

### Task 1: Target resolution (`pdf/target.py`)

**Files:** Create `src/kicad_mcp/pdf/target.py`; Test `tests/test_import_target.py`

**Interfaces:**
- Produces: `Target(mode: str, root: Path | None, reason: str)`; `resolve(install, mode: str, project: str | None, pages: int, explicit_out: bool) -> Target`; `open_project(install) -> tuple[Path | None, str]`; `project_root(path: str | Path) -> Path` (root `.kicad_sch` of a `.kicad_pro`, root or folder; ToolInputError when none).
- Adapters patched in tests: `_live_board()`, `_running_titles() -> list[str] | None`, `_config_files() -> list[Path]`.

- [x] Tests: `test_new_is_new`, `test_add_with_project`, `test_add_without_open_project_is_refused`, `test_auto_one_page_open_project_adds`, `test_auto_several_pages_is_new`, `test_auto_output_dir_is_new`, `test_bad_mode_refused`, `test_open_project_from_live_board`, `test_open_project_needs_kicad_running` (config lists one, no process: none), `test_open_project_title_must_match`, `test_several_open_is_none`, `test_project_root_forms` (pro, sch, folder, nothing).
- [x] Implementation and current tests.

### Task 2: `add_pages` and `add_sheet(sheet_uuid=)`

**Files:** Modify `src/kicad_mcp/project.py` (`add_sheet` optional `sheet_uuid`), `src/kicad_mcp/pdf/to_kicad.py` (`designators(circuits, taken=frozenset())`, `Library(name, reserved=())`), `src/kicad_mcp/pdf/project.py` (`add_pages`); Test `tests/test_import_into_project.py` (slow, KiCad).

**Interfaces:**
- Produces: `add_pages(install, circuits, *, source: Path, root: Path, net_scope: str, skipped: list[dict], extra: dict | None = None, expected=None) -> dict` with keys `mode_used="add"`, `project`, `schematic`, `sheets: [{name, file, page}]`, `symbol_library`, `aligned`, `netlist_check`, `erc`, `to_review`, `limits`.

- [x] Tests (fixture: imported regulator project with R1, C1, U1 and GND): `test_a_page_becomes_a_sheet` (root has one more sheet, file exists, netlist of new parts aligned), `test_clashing_designators_renamed` (R1 → R901, reported), `test_supply_joins_project_net` (new GND pins on the project's GND net), `test_adding_twice_keeps_both`, `test_stale_root_writes_nothing` (root changed between read and write: no new files, library and table unchanged).
- [x] Implementation and current tests with `pytest tests/test_pdf_import.py -m ""` included in the current suite.
- [-] Pre-refactor import_pdf byte comparison (no saved baseline).

### Task 3: Wire into the three tools

**Files:** Modify `src/kicad_mcp/pdf/importer.py`, `src/kicad_mcp/image/importer.py`, `src/kicad_mcp/server.py`, `README.md`; Test add to `tests/test_import_into_project.py`.

- [x] Tests: `test_import_pdf_add_mode`, `test_import_image_add_mode`, `test_auto_without_open_project_makes_new` (adapters patched to none), report has `mode_used` and `target_reason`.
- [x] Docstrings of the three tools describe `mode` and `project`; README Import section.
- [x] Full suite green.

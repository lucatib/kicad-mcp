"""simulate_spice on .cir netlists: control blocks, parameter corners, limits with a verdict per corner."""

from __future__ import annotations

import shutil

import pytest

from test_analysis import served_over  # noqa: F401 - fixture

from kicad_mcp import analysis, server
from kicad_mcp.errors import ToolInputError

needs_ngspice = pytest.mark.skipif(not shutil.which("ngspice"), reason="ngspice not installed")

DIVIDER = """LM7 divider, load step
* the title starts with L, and is no inductor
.param rtop=1k rbot={rtop} vin=10
+ cout=1n
V1 in 0 {vin}
R1 in out {rtop}
R2 out 0 {rbot}
C1 out 0 {cout}
"""


@pytest.fixture
def cir(tmp_path):
    def write(text=DIVIDER, name="x.cir"):
        path = tmp_path / name
        path.write_text(text)
        return path
    return write


# --- parameters ---------------------------------------------------------------


def test_parameters_are_set_where_they_are_defined():
    out = analysis.set_parameters(DIVIDER, {"rbot": "2k", "COUT": 1e-6})
    assert ".param rtop=1k rbot=2k vin=10\n+ cout=1e-06\n" in out and "R2 out 0 {rbot}" in out


def test_expressions_and_part_values_are_replaced_whole():
    deck = "t\n.param a='2*b + 1' b=1 ab=7\nR1 x 0 10k tc=1\n.subckt s p\n.param b=5\nR1 p 0 1\n.ends\n"
    out = analysis.set_parameters(deck, {"a": 3, "b": 4, "R1": "9.9k"})
    assert ".param a=3 b=4 ab=7" in out and "R1 x 0 9.9k tc=1" in out
    assert ".param b=5\nR1 p 0 1\n.ends" in out              # a subcircuit's own are left alone


@pytest.mark.parametrize("values", [{"nope": 1}, {"rtop": "1k\n.control"}, {"rtop": "1k; shell x"}, {"rtop": "{x}"}, {"V1": 5}])
def test_unknown_parameters_and_unsafe_values_are_refused(values):
    with pytest.raises(ToolInputError):
        analysis.set_parameters(DIVIDER, values)


def test_corners_are_every_combination_or_the_ones_listed():
    assert analysis.corner_list({"a": [1, 2], "b": [3, 4]}) == [
        {"a": 1, "b": 3}, {"a": 1, "b": 4}, {"a": 2, "b": 3}, {"a": 2, "b": 4}]
    assert analysis.corner_list([{"a": 1}, {"a": 2, "b": 3}]) == [{"a": 1}, {"a": 2, "b": 3}]
    assert analysis.corner_list({"a": 5}) == [{"a": 5}] and analysis.corner_list(None) == [{}]
    for bad in ({"a": []}, [], {"a": list(range(300))}, [3]):
        with pytest.raises(ToolInputError):
            analysis.corner_list(bad)


@pytest.mark.parametrize("limits", [
    {"v": {"measure": "max v(out)\nshell id", "max": 1}}, {"v": {"measure": "max v(out); shell id", "max": 1}},
    {"v": {"measure": "max `id`", "max": 1}}, {"v": {"measure": "max $x", "max": 1}}, {"a b": {"max": 1}},
    {"v": {"max": "high"}}, {"v": {"min": 3, "max": 1}}, {"v": {"above": 1}}, {"v": 5},
])
def test_limits_cannot_add_commands_and_must_make_sense(limits):
    with pytest.raises(ToolInputError):
        analysis.read_limits(limits)


@pytest.mark.parametrize("text, value", [("1meg", 1e6), ("5m", 5e-3), ("10u", 1e-5), ("2.5k", 2500), (3, 3), ("1e-3", 1e-3), ("4.7nF", 4.7e-9)])
def test_spice_numbers(text, value):
    assert analysis.spice_number(text) == pytest.approx(value)


# --- runs ----------------------------------------------------------------------


@needs_ngspice
def test_a_netlist_runs_like_a_schematic(cir):
    out = analysis.simulate(None, cir(), ".op")
    assert out["operating_point"]["out"] == pytest.approx(5) and out["nodes"] == ["0", "in", "out"]
    assert out["netlist"].endswith("x.cir") and "schematic" not in out


@needs_ngspice
def test_corners_are_judged_one_by_one_with_the_worst(cir):
    out = analysis.simulate(None, cir(), ".tran 10n 20u", corners={"rbot": ["1k", "2k", "3k"], "vin": [10, 12]},
                            limits={"vmax": {"measure": "max v(out)", "max": 8.5, "min": "4"}})
    assert [(c["values"]["rbot"], c["values"]["vin"], c["verdict"]) for c in out["corners"]] == [
        ("1k", 10, "pass"), ("1k", 12, "pass"), ("2k", 10, "pass"), ("2k", 12, "pass"), ("3k", 10, "pass"), ("3k", 12, "fail")]
    assert out["verdict"] == "fail" and out["failed_corners"] == 1
    worst = out["worst"]["vmax"]
    assert worst["corner"] == {"rbot": "3k", "vin": 12} and worst["value"] == pytest.approx(9, rel=1e-3)
    assert worst["margin"] == pytest.approx(-0.5, rel=1e-2)
    assert out["corners"][0]["measurements"]["vmax"] == pytest.approx(5, rel=1e-3) and "series" not in str(out)


@needs_ngspice
def test_operating_points_and_the_decks_own_measures_have_limits_too(cir):
    out = analysis.simulate(None, cir(), ".op", limits={"vout": {"measure": "v(out)", "min": 4.9, "max": 5.1},
                                                        "iin": {"measure": "i(V1)", "min": -0.004}})
    assert out["verdict"] == "fail" and out["checks"] == {"vout": "pass", "iin": "fail"} and out["operating_point"]
    deck = DIVIDER + ".tran 10n 20u\n.meas tran peak max v(out)\n"
    assert analysis.simulate(None, cir(deck), limits={"peak": {"max": 6}})["verdict"] == "pass"


@needs_ngspice
def test_a_measurement_that_fails_is_never_a_pass(cir):
    out = analysis.simulate(None, cir(), ".tran 10n 20u uic", corners=[{"vin": 10}, {"vin": 200}],
                            limits={"t": {"measure": "when v(out)=50", "max": 1}})
    assert [c["verdict"] for c in out["corners"]] == ["not measured", "pass"]
    assert out["verdict"] == "not measured" and out["unmeasured_corners"] == 1


CONTROLLED = DIVIDER + ".control\nop\nlet x = v(out)\necho \"@vout = $&x\"\nquit\n.endc\n.end\n"


@needs_ngspice
def test_a_netlist_that_runs_itself_gives_its_output(cir):
    out = analysis.simulate(None, cir(CONTROLLED))
    assert "@vout = 5" in out["control_output"] and "error" not in out
    assert analysis.simulate(None, cir(CONTROLLED), limits={"vout": {"max": 4}})["verdict"] == "fail"


@needs_ngspice
def test_run_control_false_leaves_the_netlists_block_out(cir):
    out = analysis.simulate(None, cir(CONTROLLED), ".op", run_control=False)
    assert out["operating_point"]["out"] == pytest.approx(5) and "left out" in out["schematic_control_ignored"]


@needs_ngspice
@pytest.mark.parametrize("served_over", ["stdio", "http", "http-trusted"], indirect=True)
@pytest.mark.parametrize("command", [".control\necho RAN_IT\n.endc", "*# echo RAN_IT", "  *# echo RAN_IT"])
def test_a_netlists_commands_run_only_where_project_code_does(cir, monkeypatch, served_over, command):  # noqa: F811
    seen, real = [], analysis.subprocess.run

    def spy(cmd, **kw):
        res = real(cmd, **kw)
        seen.append(res.stdout + res.stderr)
        return res
    monkeypatch.setattr(analysis.subprocess, "run", spy)
    out = analysis.simulate(None, cir(DIVIDER + command + "\n"), ".op")
    assert ("ran_it" in seen[0].lower()) is (served_over != "http")
    assert ("schematic_control_ignored" in out) is (served_over == "http")
    assert out["operating_point"]["out"] == pytest.approx(5)


@pytest.mark.parametrize("served_over", ["http"], indirect=True)
@pytest.mark.parametrize("deck", [
    ".include evil.lib\n", ".model p d_process(process_file=\"x\")\n", ".model p\n+ D_PROCESS (process_file=\"x\")\n", ".include proc.lib\n"])
def test_remote_netlists_cannot_reach_a_command_another_way(cir, monkeypatch, served_over, deck):  # noqa: F811
    cir("m\n*# shell id\n", "evil.lib")
    cir(".model p d_process(process_file=\"x\")\n", "proc.lib")
    monkeypatch.setattr(analysis, "find_ngspice", lambda: "ngspice")
    monkeypatch.setattr(analysis.subprocess, "run", lambda *a, **k: pytest.fail("ngspice was started"))
    with pytest.raises(ToolInputError):
        analysis.simulate(None, cir(DIVIDER + deck), ".op")


def test_an_ngspice_script_is_not_a_netlist(cir, monkeypatch):
    monkeypatch.setattr(analysis, "find_ngspice", lambda: "ngspice")
    monkeypatch.setattr(analysis.subprocess, "run", lambda *a, **k: pytest.fail("ngspice was started"))
    with pytest.raises(ToolInputError, match="script"):
        analysis.simulate(None, cir("*ng_script\nshell id\n"), ".op")
    with pytest.raises(ToolInputError, match="nothere"):
        analysis.simulate(None, cir().with_name("nothere.cir"), ".op")


@needs_ngspice
def test_the_tool_takes_all_of_it(cir):
    out = server.simulate_spice(str(cir()), ".op", corners={"rbot": ["1k", "3k"]}, limits={"vout": {"measure": "v(out)", "max": 6}})
    assert out["verdict"] == "fail" and out["worst"]["vout"]["corner"] == {"rbot": "3k"}
    assert "operating_point" in server.simulate_spice(schematic=str(cir()), analysis_command=".op", points=10)


SWEPT = """converter model with sources, a subcircuit and a sweep of its own
.param l=1u cout=110u vin=24
.param ipk='10+2.1' vc0='10*0.035'
.subckt mlcc a b c0=10u
Rs a m 4m
C1 m b Q='c0*13.9*atan(v(m,b)/13.9)'
.ends
Bil 0 il I='v(il)<=0 ? 0 : -v(out)/l'
Cil il 0 1 ic={ipk}
Ril il 0 1g
Bo 0 out I='max(v(il),0)'
Iload out 0 pwl(0 0.3 1 0.3)
Cco out 0 {cout} ic=5
Xc out 0 mlcc c0=1u
.control
foreach lv 0.75u 1.1u
  alterparam l=$lv
  reset
  tran 20n 100u uic
  meas tran vmax max v(out)
  echo "@vout_max = $&vmax"
end
quit
.endc
.end
"""


@needs_ngspice
def test_a_netlist_with_its_own_sweep_works_both_ways(cir):
    """Its own block judged on every value it prints, and the same corners asked for from outside."""
    path = cir(SWEPT)
    own = analysis.simulate(None, path, limits={"vout_max": {"max": 5.07}})
    asked = analysis.simulate(None, path, ".tran 20n 100u uic", corners={"l": ["0.75u", "1.1u"]}, run_control=False,
                              limits={"vout_max": {"measure": "max v(out)", "max": 5.07}})
    assert own["analysis"] is None and own["control_output"].count("@vout_max") == 2
    assert own["verdict"] == asked["verdict"] == "fail" and asked["worst"]["vout_max"]["corner"] == {"l": "1.1u"}
    assert own["measurements"]["vout_max"] == pytest.approx(asked["worst"]["vout_max"]["value"], rel=1e-3)
    assert own["nodes"] == ["0", "il", "out"]

"""DEV-1059: tests for ``scripts/eval_paired.py``, the paired case-by-case
golden-set comparison. Hermetic: no repository data, no network, no numpy."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import eval_paired  # noqa: E402


def rows(agent: str, case: str, bits: list[int]) -> list[dict]:
    """One scored row per bit, run 0, 1, 2, ...; 1 is a pass, 0 a failure."""
    return [{"agent": agent, "case": case, "run": i, "status": "scored",
             "result": "pass" if bit else "fail"}
            for i, bit in enumerate(bits)]


def test_t1_case_rates_counts_scored_runs_only_and_latest_wins():
    data = [{"agent": "a", "case": "c1", "run": 0, "status": "scored", "result": "pass"},
            {"agent": "a", "case": "c1", "run": 0, "status": "scored", "result": "fail"},
            {"agent": "a", "case": "c1", "run": 1, "status": "unreproducible", "result": ""},
            {"agent": "a", "case": "c2", "run": 0, "status": "scored", "result": "pass"},
            {"agent": "b", "case": "c2", "run": 0, "status": "scored", "result": "fail"}]
    # The later row for run 0 of c1 counts, and that one failed.
    assert eval_paired.case_rates(data, "a") == {"c1": (0, 1), "c2": (1, 1)}


def test_t2_paired_differences_per_case():
    ch_rows = rows("C", "x", [1, 1]) + rows("C", "y", [1, 1]) + rows("C", "z", [1, 0])
    inc_rows = rows("I", "x", [1, 0]) + rows("I", "y", [1, 1]) + rows("I", "z", [1, 1])
    res = eval_paired.paired(ch_rows + inc_rows, "C", "I")
    assert res["cases"] == ["x", "y", "z"]
    assert res["differences"] == [pytest.approx(0.5), pytest.approx(0.0), pytest.approx(-0.5)]
    assert res["mean_difference"] == pytest.approx(0.0)
    assert res["wins"] == 1
    assert res["losses"] == 1
    assert res["ties"] == 1


def test_t3_cases_only_one_agent_has_are_left_out_and_counted():
    data = (rows("C", "a", [1]) + rows("C", "b", [1])
            + rows("I", "b", [1]) + rows("I", "c", [1]))
    res = eval_paired.paired(data, "C", "I")
    assert res["only_challenger"] == 1
    assert res["only_incumbent"] == 1
    assert res["cases"] == ["b"]
    assert len(res["differences"]) == 1


def test_t4_no_common_case_gives_no_mean_and_no_interval():
    res = eval_paired.paired(rows("C", "x", [1]) + rows("I", "y", [1]), "C", "I")
    assert res["mean_difference"] is None
    assert res["interval"] is None
    assert res["sign_p"] == 1.0
    assert res["wins"] == 0 and res["losses"] == 0 and res["ties"] == 0
    assert eval_paired.verdict(res, None) == "no common cases"
    assert eval_paired.verdict(res, 0.05) == "no common cases"


def test_t5_sign_test_exact_values():
    assert eval_paired.sign_test(0, 0) == 1.0
    assert eval_paired.sign_test(5, 5) == 1.0
    assert eval_paired.sign_test(5, 0) == pytest.approx(0.0625)
    assert eval_paired.sign_test(0, 5) == pytest.approx(0.0625)
    assert eval_paired.sign_test(9, 1) == pytest.approx(0.021484375)


def test_t6a_bootstrap_of_a_constant_list_is_that_constant():
    lo, hi = eval_paired.bootstrap_interval([0.2] * 10)
    assert lo == pytest.approx(0.2)
    assert hi == pytest.approx(0.2)


def test_t6b_bootstrap_is_reproducible():
    mixed = [0.1, -0.3, 0.7, 0.0]
    first = eval_paired.bootstrap_interval(mixed)
    second = eval_paired.bootstrap_interval(mixed)
    assert first == second


def test_t6c_bootstrap_straddles_zero_on_symmetric_data():
    lo, hi = eval_paired.bootstrap_interval([1.0, -1.0] * 20)
    assert lo < 0.0 < hi


def test_t6d_empty_differences_raise():
    with pytest.raises(ValueError):
        eval_paired.bootstrap_interval([])


def test_t7a_noise_is_zero_when_every_case_is_all_or_nothing():
    data = rows("A", "x", [1, 1]) + rows("A", "y", [0, 0])
    assert eval_paired.noise(data, "A") == 0.0


def test_t7b_noise_matches_the_formula():
    data = rows("A", "x", [1, 0]) + rows("A", "y", [1, 0])
    assert eval_paired.noise(data, "A") == pytest.approx(math.sqrt(0.5) / 2)


def test_t7c_noise_without_rows_is_none():
    assert eval_paired.noise([], "A") is None


def test_t8a_verdict_better():
    assert eval_paired.verdict({"interval": [0.01, 0.2]}, None) == "better"


def test_t8b_verdict_worse():
    assert eval_paired.verdict({"interval": [-0.2, -0.01]}, None) == "worse"


def test_t8c_verdict_not_worse_than_the_margin():
    assert eval_paired.verdict({"interval": [-0.04, 0.1]}, 0.05) == "not worse than the margin"


def test_t8d_verdict_could_not_tell():
    assert eval_paired.verdict({"interval": [-0.04, 0.1]}, 0.02) == "could not tell"
    assert eval_paired.verdict({"interval": [-0.04, 0.1]}, None) == "could not tell"


def test_t8e_margin_is_inclusive_at_the_low_end():
    assert eval_paired.verdict({"interval": [-0.05, 0.1]}, 0.05) == "not worse than the margin"


def test_t9a_report_margin_line_and_points():
    data = rows("C", "x", [1, 1]) + rows("I", "x", [1, 0])
    plain = eval_paired.report(data, "C", "I")
    margined = eval_paired.report(data, "C", "I", margin=0.05)
    assert "Margin: none given" in plain
    assert "Margin: 5.0 points" in margined
    assert "+50.0" in plain


def test_t9b_report_ends_with_the_disclaimer():
    data = rows("C", "x", [1, 1]) + rows("I", "x", [1, 0])
    last_line = eval_paired.report(data, "C", "I").strip().splitlines()[-1]
    assert last_line == "This is one input to the decision rule, not a decision."


def _write(tmp_path: Path) -> str:
    path = tmp_path / "d.jsonl"
    path.write_text('{"agent":"A","case":"x","run":0,"status":"scored","result":"pass"}\n'
                    '{"agent":"B","case":"x","run":0,"status":"scored","result":"fail"}\n')
    return str(path)


def test_t10a_main_prints_the_report(tmp_path, capsys):
    rc = eval_paired.main([_write(tmp_path), "--challenger", "A", "--incumbent", "B"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "This is one input to the decision rule, not a decision." in out


def test_t10a_the_margin_is_given_in_points(tmp_path, capsys):
    """5 means a rate of 0.05. Taken as 5.0 it would let any challenger through."""
    eval_paired.main([_write(tmp_path), "--challenger", "A", "--incumbent", "B", "--margin", "5"])
    assert "Margin: 5.0 points" in capsys.readouterr().out


def test_t10b_unknown_agent_exits(tmp_path):
    with pytest.raises(SystemExit):
        eval_paired.main([_write(tmp_path), "--challenger", "Z", "--incumbent", "B"])


def test_t10c_negative_margin_exits(tmp_path):
    with pytest.raises(SystemExit):
        eval_paired.main([_write(tmp_path), "--challenger", "A", "--incumbent", "B",
                          "--margin", "-1"])


def test_t10d_same_agent_twice_exits(tmp_path):
    with pytest.raises(SystemExit):
        eval_paired.main([_write(tmp_path), "--challenger", "A", "--incumbent", "A"])


def test_t10e_empty_agent_exits(tmp_path):
    with pytest.raises(SystemExit):
        eval_paired.main([_write(tmp_path), "--challenger", "__empty__", "--incumbent", "B"])


def test_report_lines_are_in_order(tmp_path):
    data = rows("C", "x", [1, 1]) + rows("I", "x", [1, 0])
    lines = eval_paired.report(data, "C", "I", margin=0.05).splitlines()
    assert lines[0] == "C against I, 1 common cases"
    assert lines[2].startswith("Cases won 1, lost 0, tied 0; sign test p = ")
    assert json.loads("[1]") == [1]

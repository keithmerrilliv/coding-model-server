"""Hermetic tests for the Mac runner pool module (DEV-998 part 1).

No network, no files, no environment reading: every test hands its inputs to
the module and checks the decision it hands back.
"""

from __future__ import annotations

import pytest

from coding_model_autonomous.runner_pool import (
    Capabilities,
    Choice,
    Runner,
    choose,
    load_pool,
    read_capabilities,
    xcode_mismatch,
)


# --- T1: MAC_RUNNERS parsing, order, spacing, trailing comma, key lookup ----


def test_t1_parses_pool_in_order_and_strips_trailing_slash() -> None:
    env = {
        "MAC_RUNNERS": " studio = http://127.0.0.1:5051/ , macbook=http://127.0.0.1:5050,",
        "MAC_RUNNER_API_KEY_STUDIO": "s3",
        "MAC_RUNNER_API_KEY_MACBOOK": "m3",
    }

    pool = load_pool(env)

    assert pool == [
        Runner("studio", "http://127.0.0.1:5051", "s3"),
        Runner("macbook", "http://127.0.0.1:5050", "m3"),
    ]


# --- T2: the per-runner API key name ---------------------------------------


def test_t2a_hyphenated_name_reads_underscored_key() -> None:
    env = {"MAC_RUNNERS": "mac-studio=http://127.0.0.1:9999", "MAC_RUNNER_API_KEY_MAC_STUDIO": "kx"}

    pool = load_pool(env)

    assert pool[0].api_key == "kx"


def test_t2b_missing_key_setting_is_empty_string() -> None:
    pool = load_pool({"MAC_RUNNERS": "solo=http://127.0.0.1:8888"})

    assert pool[0].api_key == ""


# --- T3: legacy single-runner fallback -------------------------------------


def test_t3a_empty_mapping_gives_default_single_runner() -> None:
    assert load_pool({}) == [Runner("mac", "http://127.0.0.1:5050", "")]


def test_t3b_blank_mac_runners_falls_back_to_legacy_settings() -> None:
    env = {"MAC_RUNNERS": "  ", "MAC_RUNNER_URL": "http://old:1", "MAC_RUNNER_API_KEY": "ok"}

    assert load_pool(env) == [Runner("mac", "http://old:1", "ok")]


# --- T4: bad MAC_RUNNERS values -------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["studio", "Studio=http://a", "studio=", "studio=ftp://a", "a=http://x,a=http://y", ",,"],
)
def test_t4_bad_values_raise_value_error_naming_the_setting(value: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        load_pool({"MAC_RUNNERS": value})

    assert "MAC_RUNNERS" in str(excinfo.value)


# --- T5: the API key never surfaces ---------------------------------------


def test_t5a_repr_hides_the_api_key() -> None:
    assert "secret-value" not in repr(Runner("a", "http://x", "secret-value"))


def test_t5b_error_message_hides_the_api_key() -> None:
    env = {"MAC_RUNNERS": "a=http://x,b=ftp://nope", "MAC_RUNNER_API_KEY_A": "secret-value"}

    with pytest.raises(ValueError) as excinfo:
        load_pool(env)

    assert "secret-value" not in str(excinfo.value)


# --- T6 / T7: reading a runner's answer -----------------------------------


def test_t6a_no_answer_gives_none() -> None:
    assert read_capabilities(None) is None


def test_t6b_answer_without_keys_gives_defaults() -> None:
    assert read_capabilities({}) == Capabilities(repos=None, frameworks=None, on_device=False, busy=0, xcode="")


def test_t7a_full_answer_populates_every_field() -> None:
    info = {
        "repos": ["llab", "other"],
        "frameworks": ["pytest"],
        "device_tests": True,
        "busy": 3,
        "xcode": "27.3",
    }

    caps = read_capabilities(info)

    assert caps is not None
    assert caps.repos == frozenset({"llab", "other"})
    assert caps.frameworks == frozenset({"pytest"})
    assert caps.on_device is True
    assert caps.busy == 3
    assert caps.xcode == "27.3"


def test_t7b_wrong_types_count_as_missing() -> None:
    bad1 = {"repos": "x", "busy": True, "device_tests": "yes", "xcode": 27}
    bad2 = {"busy": -1}

    caps1 = read_capabilities(bad1)
    caps2 = read_capabilities(bad2)

    assert caps1 is not None and caps2 is not None
    assert caps1.repos is None
    assert caps1.busy == 0
    assert caps1.on_device is False
    assert caps1.xcode == ""
    assert caps2.busy == 0


# --- T8 / T9 / T10: the busy rules ----------------------------------------


def test_t8_first_free_runner_in_pool_order_wins() -> None:
    pool = [Runner("studio", "http://a", ""), Runner("macbook", "http://b", "")]
    states = {
        "studio": Capabilities(None, None, False, 0, ""),
        "macbook": Capabilities(None, None, False, 0, ""),
    }

    choice = choose(pool, states, repo="r", framework="f")

    assert choice.runner is not None and choice.runner.name == "studio"
    assert choice.wait is False
    assert choice.reason == "first free"
    assert choice.skipped == ()


def test_t9_busy_first_runner_lets_the_free_second_one_run() -> None:
    pool = [Runner("studio", "http://a", ""), Runner("macbook", "http://b", "")]
    states = {
        "studio": Capabilities(None, None, False, 2, ""),
        "macbook": Capabilities(None, None, False, 0, ""),
    }

    choice = choose(pool, states, repo="r", framework="f")

    assert choice.runner is not None and choice.runner.name == "macbook"
    assert choice.wait is False


def test_t10a_all_busy_picks_the_least_busy() -> None:
    pool = [Runner("s", "http://a", ""), Runner("m", "http://b", "")]
    states = {"s": Capabilities(None, None, False, 2, ""), "m": Capabilities(None, None, False, 1, "")}

    choice = choose(pool, states, repo="r", framework="f")

    assert choice.runner is not None and choice.runner.name == "m"
    assert choice.wait is True
    assert choice.reason == "all busy"


def test_t10b_tie_keeps_the_earlier_runner() -> None:
    pool = [Runner("s", "http://a", ""), Runner("m", "http://b", "")]
    states = {"s": Capabilities(None, None, False, 1, ""), "m": Capabilities(None, None, False, 1, "")}

    choice = choose(pool, states, repo="r", framework="f")

    assert choice.runner is not None and choice.runner.name == "s"
    assert choice.wait is True
    assert choice.reason == "all busy"


# --- T11: prefer keeps a spec's own Mac -----------------------------------


def test_t11a_prefer_overrides_a_free_runner() -> None:
    pool = [Runner("studio", "http://a", ""), Runner("macbook", "http://b", "")]
    states = {"studio": Capabilities(None, None, False, 0, ""), "macbook": Capabilities(None, None, False, 0, "")}

    choice = choose(pool, states, repo="r", framework="f", prefer="macbook")

    assert choice.runner is not None and choice.runner.name == "macbook"
    assert choice.reason == "kept"
    assert choice.wait is False


def test_t11b_prefer_keeps_a_busy_runner_and_waits() -> None:
    pool = [Runner("studio", "http://a", ""), Runner("macbook", "http://b", "")]
    states = {"studio": Capabilities(None, None, False, 0, ""), "macbook": Capabilities(None, None, False, 3, "")}

    choice = choose(pool, states, repo="r", framework="f", prefer="macbook")

    assert choice.runner is not None and choice.runner.name == "macbook"
    assert choice.wait is True
    assert choice.reason == "kept"


def test_t11c_prefer_on_a_silent_runner_is_ignored() -> None:
    pool = [Runner("studio", "http://a", ""), Runner("macbook", "http://b", "")]
    states = {"studio": Capabilities(None, None, False, 0, ""), "macbook": None}

    choice = choose(pool, states, repo="r", framework="f", prefer="macbook")

    assert choice.runner is not None and choice.runner.name == "studio"
    assert ("macbook", "no answer") in choice.skipped


# --- T12 / T13: fitness ---------------------------------------------------


def test_t12_headset_runs_need_a_runner_that_takes_them() -> None:
    pool = [Runner("studio", "http://a", ""), Runner("macbook", "http://b", "")]
    states = {"studio": Capabilities(None, None, False, 0, ""), "macbook": Capabilities(None, None, True, 0, "")}

    choice = choose(pool, states, repo="r", framework="f", on_device=True)

    assert choice.runner is not None and choice.runner.name == "macbook"
    assert ("studio", "takes no headset runs") in choice.skipped


def test_t13a_runner_without_the_repository_is_skipped() -> None:
    pool = [Runner("s", "http://a", "")]
    states = {"s": Capabilities(frozenset({"other"}), None, False, 0, "")}

    choice = choose(pool, states, repo="llab", framework="f")

    assert choice.runner is None
    assert any(reason == "does not know llab" for _, reason in choice.skipped)


def test_t13b_runner_without_the_framework_is_skipped() -> None:
    pool = [Runner("s", "http://a", "")]
    states = {"s": Capabilities(None, frozenset({"pytest"}), False, 0, "")}

    choice = choose(pool, states, repo="r", framework="xcodebuild_test")

    assert choice.runner is None
    assert any(reason == "does not run xcodebuild_test" for _, reason in choice.skipped)


def test_t13c_unknown_repos_and_frameworks_stay_fit() -> None:
    pool = [Runner("s", "http://a", "")]
    states = {"s": Capabilities(None, None, False, 0, "")}

    choice = choose(pool, states, repo="anything", framework="whatever")

    assert choice.runner is not None
    assert choice.skipped == ()


# --- T14: nothing to run on -----------------------------------------------


def test_t14a_silent_pool_reports_no_runner_answers() -> None:
    pool = [Runner("s", "http://a", ""), Runner("m", "http://b", "")]

    choice = choose(pool, {}, repo="r", framework="f")

    assert choice.runner is None
    assert choice.wait is False
    assert choice.reason == "no runner answers"


def test_t14b_empty_pool_reports_no_runner_answers() -> None:
    choice = choose([], {}, repo="r", framework="f")

    assert choice.runner is None
    assert choice.reason == "no runner answers"


def test_t14c_answered_but_unfit_reports_no_runner_is_fit() -> None:
    pool = [Runner("s", "http://a", ""), Runner("m", "http://b", "")]
    states = {"s": Capabilities(frozenset({"other"}), None, False, 0, ""), "m": None}

    choice = choose(pool, states, repo="llab", framework="f")

    assert choice.runner is None
    assert choice.reason == "no runner is fit"


# --- T15: Xcode drift -----------------------------------------------------


def test_t15a_matching_or_missing_versions_are_silent() -> None:
    states_eq = {"studio": Capabilities(None, None, False, 0, "27.3"), "macbook": Capabilities(None, None, False, 0, "27.3")}
    states_one_empty = {"studio": Capabilities(None, None, False, 0, ""), "macbook": Capabilities(None, None, False, 0, "27.3")}
    states_none = {"studio": None, "macbook": None}

    assert xcode_mismatch(states_eq) == ""
    assert xcode_mismatch(states_one_empty) == ""
    assert xcode_mismatch(states_none) == ""


def test_t15b_differing_versions_are_named_in_mapping_order() -> None:
    states_diff = {"studio": Capabilities(None, None, False, 0, "27.3"), "macbook": Capabilities(None, None, False, 0, "27.2")}

    assert xcode_mismatch(states_diff) == "runners differ in Xcode: studio 27.3, macbook 27.2"


# --- Choice is a frozen value type like the rest --------------------------


def test_choice_is_frozen_and_compares_by_value() -> None:
    first = Choice(None, False, "no runner answers", ())
    second = Choice(None, False, "no runner answers", ())

    assert first == second
    with pytest.raises(Exception):
        first.wait = True  # type: ignore[misc]


def test_runner_compares_by_value() -> None:
    assert Runner("a", "http://x", "k") == Runner("a", "http://x", "k")
    assert Runner("a", "http://x", "k") != Runner("a", "http://x", "j")


def test_the_old_setting_may_end_in_a_slash() -> None:
    (runner,) = load_pool({"MAC_RUNNER_URL": "http://127.0.0.1:5050/"})
    assert runner.url == "http://127.0.0.1:5050"

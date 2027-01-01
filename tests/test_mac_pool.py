"""Test runs and file reads go to the Mac that fits, and to the next one when
that one is not there (DEV-998)."""
import threading

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from coding_model_autonomous import mac_pool
from coding_model_autonomous import test_runner as tr

STUDIO, LAPTOP = "http://studio:1", "http://laptop:2"


def refused(url):
    """What requests raises when nobody listens at the other end."""
    return requests.ConnectionError(MaxRetryError(None, url, NewConnectionError(None, "refused")))


class Answer:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.text = data, status, str(data)

    def json(self):
        return self.data


class Macs:
    """Two stand-in Macs. `down` are not reached at all; `lost` break off a run."""

    def __init__(self):
        self.info = {STUDIO: {"repos": ["es"], "frameworks": ["swift_test", "xcodebuild_test"], "xcode": "27.3"},
                     LAPTOP: {"repos": ["es", "michi"], "frameworks": ["swift_test", "xcodebuild_test"],
                              "device_tests": True, "xcode": "27.3"}}
        self.down, self.lost, self.runs, self.reads, self.keys = set(), set(), [], [], {}
        self.during = lambda: None

    def _base(self, url, headers):
        base = url.split("/v1/")[0]
        self.keys[base] = headers["X-Runner-Key"]
        if base in self.down:
            raise refused(url)
        return base

    def get(self, url, headers, timeout):
        base = self._base(url, headers)
        return Answer({"repos": self.info[base]["repos"]} if url.endswith("/repos") else self.info[base])

    def post(self, url, json, headers, timeout):
        base = self._base(url, headers)
        if url.endswith("/read_files"):
            self.reads.append(base)
            return Answer({"files": [{"path": p, "content": base} for p in json["paths"]]})
        self.runs.append(base)
        self.during()
        if base in self.lost:
            raise requests.ConnectionError("Remote end closed connection without response")
        return Answer({"passed": True, "output": "ok", "on_device": bool(json.get("on_device")),
                       "ref_state": {"local_sha": "a" * 40, "in_sync": True}})


@pytest.fixture
def macs(monkeypatch):
    stand_in = Macs()
    monkeypatch.setattr(tr, "_SESSION", stand_in)
    monkeypatch.setattr(tr.time, "sleep", lambda s: stand_in.__dict__.setdefault("slept", []).append(s))
    monkeypatch.setattr(mac_pool, "_LAST", {})
    monkeypatch.setenv("MAC_RUNNERS", f"studio={STUDIO},laptop={LAPTOP}")
    monkeypatch.setenv("MAC_RUNNER_API_KEY_STUDIO", "key-s")
    monkeypatch.setenv("MAC_RUNNER_API_KEY_LAPTOP", "key-l")
    return stand_in


@pytest.fixture
def run(tmp_path):
    def go(spec="spec_a", repo="es", framework="swift_test", **options):
        folder = tmp_path / spec
        folder.mkdir(exist_ok=True)
        return tr.run_tests(folder, framework=framework, repo=repo, **options)
    return go


# ── which one ───────────────────────────────────────────────────────────────


def test_the_first_of_the_list_gets_the_run_with_its_own_key(macs, run):
    ok, output = run()
    assert ok and macs.runs == [STUDIO]
    assert macs.keys == {STUDIO: "key-s", LAPTOP: "key-l"}


def test_a_repository_only_the_second_has_goes_there(macs, run):
    assert run(repo="michi")[0]
    assert macs.runs == [LAPTOP]


def test_a_headset_run_goes_to_the_mac_that_takes_them(macs, run):
    assert run(framework="xcodebuild_test", on_device=True)[0]
    assert macs.runs == [LAPTOP]


def test_a_busy_mac_is_passed_over(macs, run):
    macs.info[STUDIO]["busy"] = 1
    run()
    assert macs.runs == [LAPTOP]


def test_a_spec_goes_back_to_the_mac_it_was_tested_on(macs, run):
    macs.info[STUDIO]["busy"] = 1
    run()
    macs.info[STUDIO]["busy"] = 0
    run()
    run("spec_b")
    assert macs.runs == [LAPTOP, LAPTOP, STUDIO]


def test_two_specs_at_once_use_both_macs(macs, run):
    both = threading.Barrier(2, timeout=10)
    macs.during = both.wait
    threads = [threading.Thread(target=run, args=(spec,)) for spec in ("spec_a", "spec_b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert sorted(macs.runs) == [LAPTOP, STUDIO]


def test_what_was_sent_is_forgotten_when_it_is_back(macs, run):
    for spec in ("spec_a", "spec_b", "spec_c"):
        run(spec)
    assert macs.runs == [STUDIO] * 3


def test_the_result_names_the_mac(macs, run):
    _, output = run()
    assert tr.parse_runner_ref(output).runner == "studio"
    assert tr.parse_runner_ref(output).payload()["runner"] == "studio"


def test_different_xcodes_are_warned_about(macs, run, caplog):
    macs.info[LAPTOP]["xcode"] = "27.4"
    run()
    assert "runners differ in Xcode: studio 27.3, laptop 27.4" in caplog.text


# ── standing in ─────────────────────────────────────────────────────────────


def test_a_mac_that_is_down_is_passed_over(macs, run):
    macs.down = {STUDIO}
    ok, output = run()
    assert ok and macs.runs == [LAPTOP]
    assert tr.parse_runner_ref(output).runner == "laptop"


def test_one_that_goes_down_after_it_answered_is_passed_over_at_once(macs, run, monkeypatch):
    asked = tr.runner_version
    monkeypatch.setattr(tr, "runner_version", lambda runner=None: {**asked(runner), "busy": 0})
    get = macs.get

    def then_gone(url, headers, timeout):
        answer = get(url, headers, timeout)
        if url == f"{STUDIO}/v1/version":
            macs.down = {STUDIO}
        return answer

    monkeypatch.setattr(macs, "get", then_gone)
    monkeypatch.setattr(tr, "_log_runner_version", lambda *a: None)
    assert run()[0]
    assert macs.runs == [LAPTOP]
    assert "slept" not in macs.__dict__


def test_with_both_down_the_runner_is_unreachable(macs, run):
    macs.down = {STUDIO, LAPTOP}
    ok, output = run()
    assert not ok and tr.is_runner_unreachable(output)
    assert "studio: no answer" in output and "laptop: no answer" in output


def test_a_run_that_was_taken_and_lost_goes_to_nobody_else(macs, run):
    macs.lost = {STUDIO}
    ok, output = run()
    assert not ok and tr.is_runner_unreachable(output)
    assert set(macs.runs) == {STUDIO}


def test_when_the_silent_mac_may_be_the_one_that_fits_it_is_unreachable(macs, run):
    macs.down = {LAPTOP}
    for options in ({"repo": "michi"}, {"framework": "xcodebuild_test", "on_device": True}):
        ok, output = run(**options)
        assert not ok and tr.is_runner_unreachable(output), options
    assert macs.runs == []


def test_a_repository_no_mac_has_is_a_fault_of_the_settings(macs, run):
    ok, output = run(repo="nowhere")
    assert not ok and not tr.is_runner_unreachable(output)
    assert output.startswith("mac-runner HTTP 400: ")
    assert "does not know nowhere" in output


def test_a_headset_run_nobody_takes_did_not_happen(macs, run):
    macs.info[LAPTOP]["device_tests"] = False
    ok, output = run(framework="xcodebuild_test", on_device=True)
    assert not ok and tr.is_device_unavailable(output)


# ── reading files, and the plan's question ──────────────────────────────────


def test_files_are_read_where_the_repository_is(macs):
    files, problems = tr.fetch_repo_files("michi", ["a.ts"])
    assert files == [("a.ts", LAPTOP)] and problems == []
    tr.fetch_repo_files("es", ["a.swift"])
    assert macs.reads == [LAPTOP, STUDIO]


def test_files_are_read_from_the_next_mac_when_one_is_down(macs):
    macs.down = {STUDIO}
    assert tr.fetch_repo_files("es", ["a.swift"])[0] == [("a.swift", LAPTOP)]
    macs.down = {STUDIO, LAPTOP}
    files, problems = tr.fetch_repo_files("es", ["a.swift"])
    assert files == [] and tr.problems_indicate_runner_outage(problems, ["a.swift"])


def test_the_plan_gate_knows_the_repositories_of_all(macs):
    assert tr.runner_repos() == ["es", "michi"]
    macs.down = {LAPTOP}
    assert tr.runner_repos() == ["es"]
    macs.down = {STUDIO, LAPTOP}
    assert tr.runner_repos() is None


# ── one runner, as before ───────────────────────────────────────────────────


def test_without_the_list_the_two_old_settings_hold(macs, run, monkeypatch):
    monkeypatch.delenv("MAC_RUNNERS")
    monkeypatch.setattr(tr, "MAC_RUNNER_URL", LAPTOP + "/")
    monkeypatch.setattr(tr, "MAC_RUNNER_API_KEY", "old")
    ok, output = run(repo="nowhere")
    assert ok and macs.runs == [LAPTOP] and macs.keys == {LAPTOP: "old"}
    assert "runner=" not in output
    assert "runner" not in tr.parse_runner_ref(output).payload()


def test_a_pool_without_any_key_asks_nobody(macs, run, monkeypatch):
    monkeypatch.delenv("MAC_RUNNER_API_KEY_STUDIO")
    monkeypatch.delenv("MAC_RUNNER_API_KEY_LAPTOP")
    ok, output = run()
    assert not ok and "MAC_RUNNER_API_KEY" in output
    assert macs.keys == {}


def test_what_counts_as_never_arrived():
    assert mac_pool.never_arrived(refused(STUDIO))
    assert mac_pool.never_arrived(requests.ConnectTimeout("slow"))
    for error in (requests.ReadTimeout("slow"), requests.ConnectionError("reset"), requests.ConnectionError()):
        assert not mac_pool.never_arrived(error)

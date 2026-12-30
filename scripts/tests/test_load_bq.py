import json
import shelve
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

if ".." not in sys.path:
    sys.path.append("..")
import util  # noqa: E402

CFG = SimpleNamespace(project="p", cluster_id="c", slurm_cluster_name="n")

# load_bq creates a BigQuery client and opens its job cache at import time.
with mock.patch("google.cloud.bigquery.Client"), mock.patch.object(
    util, "default_credentials"
), mock.patch.object(util, "cfg", CFG), mock.patch("shelve.open"):
    import load_bq  # noqa: E402

FIELDS = list(load_bq.slurm_field_map)
SUBMIT = "2026-01-01T00:00:00"
RESUBMIT = "2026-01-01T00:05:00"


def epoch(time_string):
    return int(
        load_bq.datetime.strptime(time_string, load_bq.SLURM_TIME_FORMAT).timestamp()
    )


def sacct_line(job_id, **overrides):
    job = dict.fromkeys(FIELDS, "")
    job.update(
        job_db_uuid=str(1000 + job_id),
        job_id_raw=str(job_id),
        job_id=str(job_id),
        state="COMPLETED",
        submit_time=SUBMIT,
        start_time="2026-01-01T00:00:01",
        end_time="2026-01-01T00:00:02",
        user="alice",
        uid="1001",
    )
    job.update(overrides)
    return "|".join(job[f] for f in FIELDS)


def json_job(job_id, name, comment="", wckey="", submit=SUBMIT, wckey_flags=()):
    return {
        "job_id": job_id,
        "name": name,
        "comment": {"job": comment, "administrator": ""},
        "wckey": {"wckey": wckey, "flags": list(wckey_flags)},
        "time": {"submission": epoch(submit)},
    }


@pytest.fixture
def sacct(tmp_path, monkeypatch):
    """Fakes both sacct calls. Set .lines and .json (a list, or an exception)."""
    fake = SimpleNamespace(lines=[], json=[], json_calls=0, env=None)

    def run(cmd, **kwargs):
        if "--json" not in cmd:
            fake.env = kwargs.get("env")
            return SimpleNamespace(stdout="\n".join(fake.lines) + "\n")
        fake.json_calls += 1
        if isinstance(fake.json, Exception):
            raise fake.json
        return SimpleNamespace(stdout=json.dumps({"jobs": fake.json}))

    cache = str(tmp_path / "cache")
    shelve.open(cache).close()
    fake.cache = cache
    monkeypatch.setattr(load_bq, "job_idx_cache_path", cache)
    monkeypatch.setattr(load_bq, "run", run)
    monkeypatch.setattr(load_bq.time, "sleep", lambda s: None)
    return fake


def load():
    start = load_bq.datetime(2026, 1, 1)
    return load_bq.load_slurm_jobs(start, start)


def test_free_text_fields_are_read_from_json_only():
    free_text = {"JobName", "Wckey", "Comment", "AdminComment", "Extra"}
    assert not free_text & set(load_bq.slurm_field_map.values())


def test_text_comes_from_json(sacct):
    sacct.lines = [sacct_line(1), sacct_line(2)]
    sacct.json = [json_job(1, "a|b\nc", comment="x|y", wckey="w|k"), json_job(2, "")]
    rows = load()
    assert [r["job_id_raw"] for r in rows] == [1, 2]
    assert (rows[0]["job_name"], rows[0]["comment"], rows[0]["wckey"]) == (
        "a|b\nc",
        "x|y",
        "w|k",
    )
    assert rows[1]["job_name"] == ""
    assert rows[0]["user"] == "alice" and rows[0]["uid"] == 1001


def test_unexpected_lines_are_skipped(sacct):
    sacct.lines = [
        sacct_line(1) + "|extra",
        "short|line",
        sacct_line(2, submit_time="not-a-date"),
    ]
    assert load() == []


@pytest.mark.parametrize("no_time", ["None", "Unknown", ""])
def test_job_without_start_time_is_loaded(sacct, no_time):
    sacct.lines = [sacct_line(3, start_time=no_time)]
    sacct.json = ["unexpected", json_job(3, "ok")]
    rows = load()
    assert [r["job_id_raw"] for r in rows] == [3]
    assert rows[0]["start_time"] is None and rows[0]["job_name"] == "ok"


@pytest.mark.parametrize(
    "bad_json",
    [RuntimeError("sacct failed"), {"not": "a list"}, [{"job_id": 1, "name": 7}]],
)
def test_json_problem_still_loads_rows(sacct, bad_json):
    sacct.lines = [sacct_line(1)]
    sacct.json = bad_json
    rows = load()
    assert [r["job_id_raw"] for r in rows] == [1]
    assert "job_name" not in rows[0]


def test_json_is_retried(sacct):
    sacct.lines = [sacct_line(1)]
    sacct.json = RuntimeError("sacct failed")
    load()
    assert sacct.json_calls == load_bq.JSON_ATTEMPTS


def test_json_is_skipped_when_nothing_new_or_too_many(sacct, monkeypatch):
    load()
    assert sacct.json_calls == 0
    monkeypatch.setattr(load_bq, "JSON_MAX_JOBS", 1)
    sacct.lines = [sacct_line(1), sacct_line(2)]
    rows = load()
    assert sacct.json_calls == 0 and len(rows) == 2


@pytest.mark.parametrize("reverse_json", [False, True])
def test_runs_of_one_job_get_their_own_text(sacct, reverse_json):
    sacct.lines = [
        sacct_line(5),
        sacct_line(5, job_db_uuid="2005", submit_time=RESUBMIT),
    ]
    sacct.json = [
        json_job(5, "n", comment="first run"),
        json_job(5, "n", comment="second run", submit=RESUBMIT),
    ]
    if reverse_json:
        sacct.json.reverse()
    assert [r["comment"] for r in load()] == ["first run", "second run"]


def test_cached_run_does_not_give_its_text_to_a_new_run(sacct):
    with shelve.open(sacct.cache) as cache:
        cache["1005"] = load_bq.datetime.now()
    sacct.lines = [
        sacct_line(5),
        sacct_line(5, job_db_uuid="2005", submit_time=RESUBMIT),
    ]
    sacct.json = [
        json_job(5, "n", comment="second run", submit=RESUBMIT),
        json_job(5, "n", comment="first run"),
    ]
    rows = load()
    assert [r["comment"] for r in rows] == ["second run"]


def test_ambiguous_records_are_left_without_text(sacct):
    sacct.lines = [sacct_line(5)]
    sacct.json = [json_job(5, "a"), json_job(5, "b")]
    rows = load()
    assert len(rows) == 1 and "job_name" not in rows[0]


def test_sacct_time_format_is_forced_to_standard(sacct, monkeypatch):
    monkeypatch.setenv("SLURM_TIME_FORMAT", "relative")
    sacct.lines = [sacct_line(1)]
    sacct.json = [json_job(1, "ok")]
    assert len(load()) == 1
    assert sacct.env["SLURM_TIME_FORMAT"] == "standard"


def test_default_wckey_keeps_its_prefix(sacct):
    sacct.lines = [sacct_line(1), sacct_line(2)]
    sacct.json = [
        json_job(1, "a", wckey="team", wckey_flags=["ASSIGNED_DEFAULT"]),
        json_job(2, "b", wckey="team"),
    ]
    assert [r["wckey"] for r in load()] == ["*team", "team"]


def test_json_limit_counts_the_whole_window(sacct, monkeypatch):
    with shelve.open(sacct.cache) as cache:
        cache["1001"] = load_bq.datetime.now()
    sacct.lines = [sacct_line(1), sacct_line(2)]
    sacct.json = [json_job(2, "ok")]
    monkeypatch.setattr(load_bq, "JSON_MAX_JOBS", 1)
    assert [r["job_id_raw"] for r in load()] == [2] and sacct.json_calls == 0
    monkeypatch.setattr(load_bq, "JSON_MAX_JOBS", 2)
    assert [r.get("job_name") for r in load()] == ["ok"] and sacct.json_calls == 1

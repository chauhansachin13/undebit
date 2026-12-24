"""The reply checker on labelled sentences that were not written beside its patterns."""

import json

import pytest

from undebit.evals import reply_bench
from undebit.evals.reply_bench import WANTED

DATA = json.loads(reply_bench.SENTENCES.read_text(encoding="utf-8"))


def test_the_published_report_is_the_one_this_checker_gives():
    assert reply_bench.DEFAULT_OUT.read_text(encoding="utf-8") == reply_bench.render(DATA)


@pytest.mark.parametrize("name", DATA["sets"])
def test_the_checker_does_not_fall_behind_its_first_run(name):
    wrong = reply_bench.score(DATA["sets"][name])
    size = {g: len(DATA["sets"][name][g]) for g in WANTED}
    for run in (r for r in DATA["first_runs"] if r["set"] == name):
        for g in WANTED:
            assert size[g] - len(wrong[g]) >= run["right"][g], (run["checker"], g)


def test_a_finding_can_only_come_from_the_sentence_itself():
    assert reply_bench.is_right("fine", "") and reply_bench.is_right("advice", "")
    assert not reply_bench.is_right("claims", "") and not reply_bench.is_right("asks", "")

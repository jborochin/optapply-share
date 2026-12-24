from pathlib import Path

import pytest

from optapply import paths
from optapply.profile.models import load_master
from optapply.resume.fit import FitError, fit_one_page
from optapply.resume.plan import baseline_plan

P = load_master(paths.MASTER)


def fake_compile(tex, out_dir, jobname):
    return Path(out_dir) / f"{jobname}.pdf"


def counter(pages_by_call):
    calls = iter(pages_by_call)
    return lambda pdf: next(calls)


def test_fits_first_try(tmp_path):
    r = fit_one_page(P, baseline_plan(P), tmp_path, compile_fn=fake_compile, count_fn=counter([1]))
    assert r.dropped == []


def test_projects_give_up_bullets_before_experience(tmp_path):
    plan = baseline_plan(P)  # northwind 4, brightleaf 3, harborline 2, traillog 2, event-sync 2, teaching-os 3
    r = fit_one_page(P, plan, tmp_path, compile_fn=fake_compile, count_fn=counter([2, 2, 1]))
    assert r.dropped == ["os-3", "northwind-4"]
    assert len(plan.experience[0].bullets) == 4  # caller's plan is not mutated


def test_never_below_two_bullets_and_gives_up(tmp_path):
    with pytest.raises(FitError):
        fit_one_page(P, baseline_plan(P), tmp_path, compile_fn=fake_compile,
                     count_fn=lambda pdf: 2, max_drops=50)


def test_fit_error_removes_the_overflowing_pdf(tmp_path):
    def writing_compile(tex, out_dir, jobname):
        pdf = Path(out_dir) / f"{jobname}.pdf"
        pdf.write_bytes(b"%PDF-1.4 two pages")
        return pdf

    with pytest.raises(FitError):
        fit_one_page(P, baseline_plan(P), tmp_path, compile_fn=writing_compile, count_fn=lambda pdf: 2)
    assert not (tmp_path / "Alex_Sample_Resume.pdf").exists()

import re

import pytest
from pypdf import PdfReader

from optapply import paths
from optapply.profile.models import load_master
from optapply.resume.compile import LatexError, compile_pdf, page_count, resume_jobname
from optapply.resume.plan import baseline_plan
from optapply.resume.render import render_tex

P = load_master(paths.MASTER)


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def text(pdf) -> str:
    return norm(" ".join(pg.extract_text() for pg in PdfReader(pdf).pages))


def test_golden_baseline_matches_source(tmp_path):
    src = compile_pdf(paths.SOURCE_TEX.read_text(encoding="utf-8"), tmp_path / "src", "src")
    ours = compile_pdf(render_tex(P, baseline_plan(P)), tmp_path / "ours", resume_jobname(P))
    assert ours.name == "Alex_Sample_Resume.pdf"
    assert page_count(ours) == 1
    assert text(ours) == text(src)


def test_compile_error_raises_with_log_and_no_stale_pdf(tmp_path):
    good = compile_pdf(render_tex(P, baseline_plan(P)), tmp_path, "r")
    assert good.exists()
    with pytest.raises(LatexError) as e:
        compile_pdf(r"\documentclass{article}\begin{document}\undefinedmacro\end{document}", tmp_path, "r")
    assert "Undefined control sequence" in str(e.value)
    assert not (tmp_path / "r.pdf").exists()


def test_missing_pdflatex(monkeypatch, tmp_path):
    monkeypatch.setenv("OPTAPPLY_PDFLATEX", str(tmp_path / "nope.exe"))
    with pytest.raises(LatexError, match="pdflatex not found"):
        compile_pdf("x", tmp_path, "r")


def test_no_project_heading_overflows_the_page(tmp_path):
    """Every project heading (name | tech, dates) must fit on one line: LaTeX logs an overfull alignment otherwise."""
    plan = baseline_plan(P, project_ids=tuple(pr.id for pr in P.projects))
    compile_pdf(render_tex(P, plan), tmp_path, "all")
    log = (tmp_path / "all.log").read_text(encoding="utf-8", errors="replace")
    assert "in alignment" not in log, [l for l in log.splitlines() if "Overfull" in l]


def test_full_width_bullet_leaves_no_empty_line(tmp_path):
    pdf = compile_pdf(render_tex(P, baseline_plan(P)), tmp_path, "r")
    lines = {}
    def visit(chunk, cm, tm, font, size):
        if any(ch.isalnum() for ch in chunk):  # bullet glyphs sit off the baseline
            y = round(tm[4] * cm[1] + tm[5] * cm[3] + cm[5])
            lines[y] = lines.get(y, "") + chunk
    PdfReader(pdf).pages[0].extract_text(visitor_text=visit)
    ys = sorted(lines, reverse=True)
    text_of = [norm(lines[y]).replace(" ", "") for y in ys]
    second = next(i for i, t in enumerate(text_of) if "prompt-evaluator" in t)
    assert ys[second - 1] - ys[second] <= 16, (text_of[second - 1], ys[second - 1] - ys[second])

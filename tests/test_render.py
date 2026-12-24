from optapply.profile.models import load_master
from optapply.resume.plan import baseline_plan, BulletPick
from optapply.resume.render import render_tex
from optapply import paths

P = load_master(paths.MASTER)


def test_preamble_is_verbatim():
    src = paths.SOURCE_TEX.read_text(encoding="utf-8")
    tex = render_tex(P, baseline_plan(P))
    head = src.split(r"\begin{document}")[0]
    assert tex.startswith(head)


def test_baseline_body():
    tex = render_tex(P, baseline_plan(P))
    assert r"{Software Engineer Intern}{May 2026 -- August 2026}" in tex
    assert r"{Northwind Inc.}{Denver, CO}" in tex
    assert (
        r"\resumeItem{Designed a RESTful import API for per-region, per-carrier, and batch uploads, "
        r"\textbf{removing a 2,000-row file limit} and \textbf{cutting partner onboarding from 3 days to 15 minutes}}" in tex
    )
    assert r"{\textbf{TrailLog} $|$ \emph{TypeScript, React Native, Supabase, PostgreSQL}}{May 2026 -- Present}" in tex
    assert "Bachelor of Science in Computer Engineering, GPA: 3.50/4.00" in tex
    assert "Applied Statistics" not in tex  # baseline keeps the first 7 courses
    assert "SystemVerilog" not in tex  # extras are off in the baseline


def test_rewrite_and_empty_tech():
    plan = baseline_plan(P, project_ids=("calculator",))
    plan.projects[0].bullets[0] = BulletPick(id="calc-1", rewrite="Built an **8-bit** processor & more")
    tex = render_tex(P, plan)
    assert r"{\textbf{4 Bit Calculator}}{August 2025 -- September 2025}" in tex
    assert r"\resumeItem{Built an \textbf{8-bit} processor \& more}" in tex


def test_project_order_follows_plan():
    tex = render_tex(P, baseline_plan(P, project_ids=("tiny-cpu", "traillog")))
    assert tex.index("Tiny CPU Design") < tex.index("TrailLog")


def test_api_technologies_left_out_of_project_heading():
    tex = render_tex(P, baseline_plan(P, project_ids=("event-sync",)))
    assert r"\emph{Python, Playwright, BeautifulSoup}" in tex
    assert "Google Calendar API" not in tex.split(r"\section{Projects}")[1].split(r"\resumeItemListStart")[0]

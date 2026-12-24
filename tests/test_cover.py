from pypdf import PdfReader

from optapply import paths
from optapply.apply.cover import CoverLetterText, cover_letter_provider, draft_cover_letter, render_cover_pdf
from optapply.profile.models import load_master
from optapply.tracker import Job

P = load_master(paths.MASTER)
JOB = Job(id=1, simplify_id="1", company="Garmin", title="Software Engineer I", locations=["Olathe, KS"],
          url="https://x/1", ats="greenhouse", category="Software", posted_at=0,
          description="Build backend systems in Python.", state="ready_auto", state_reason="", score=85,
          score_reason="", out_dir=None, nonce="n", attempts=0)
GOOD = ("Garmin builds devices people rely on outdoors, and the Software Engineer I role is about the backend "
        "behind them. I have built backend services in Python during my internships. I would like to bring that "
        "work to your team.")
BAD = "I led a team of 40 engineers and tripled revenue to 9 million dollars."


class Seq:
    def __init__(self, *texts):
        self.texts, self.users, self.systems = list(texts), [], []

    def parse(self, *, system, user, schema):
        self.users.append(user)
        self.systems.append(system)
        return CoverLetterText(text=self.texts.pop(0))


def test_a_letter_that_passes_the_checks_is_returned():
    llm = Seq(GOOD)
    assert draft_cover_letter(P, JOB, llm, guidance="GUIDE-COVER") == GOOD
    assert "GUIDE-COVER" in llm.systems[0] and "Garmin" in llm.users[0]


def test_a_letter_with_invented_facts_is_retried_with_feedback():
    llm = Seq(BAD, GOOD)
    assert draft_cover_letter(P, JOB, llm) == GOOD
    assert "broke these rules" in llm.users[1]


def test_a_letter_that_keeps_inventing_facts_is_refused():
    assert draft_cover_letter(P, JOB, Seq(BAD, BAD)) is None


def test_the_pdf_lands_in_its_own_folder_so_the_resume_stays_the_only_pdf(tmp_path):
    import pytest
    from optapply.resume.compile import LatexError, find_pdflatex

    try:
        find_pdflatex()
    except LatexError:
        pytest.skip("pdflatex not installed")
    pdf = render_cover_pdf(P, GOOD + "\n\nSecond paragraph & 100% real.", tmp_path)
    assert pdf.parent == tmp_path / "cover" and pdf.name == "Alex_Sample_Cover_Letter.pdf"
    text = " ".join(pg.extract_text() for pg in PdfReader(pdf).pages)
    assert "Garmin builds devices" in text and P.contact.name in text and len(PdfReader(pdf).pages) == 1


def test_provider_writes_the_letter_once_per_job(tmp_path):
    made = []

    def fake_render(profile, text, out_dir):
        made.append(text)
        return tmp_path / "cover" / "x.pdf"

    provide = cover_letter_provider(P, JOB, Seq(GOOD), tmp_path, render=fake_render)
    assert provide() == (GOOD, tmp_path / "cover" / "x.pdf")
    assert provide() == (GOOD, tmp_path / "cover" / "x.pdf") and made == [GOOD]


def test_provider_returns_none_when_no_letter_could_be_written(tmp_path):
    class Down:
        def parse(self, **kw):
            raise RuntimeError("usage limit")

    provide = cover_letter_provider(P, JOB, Down(), tmp_path)
    assert provide() is None and provide() is None

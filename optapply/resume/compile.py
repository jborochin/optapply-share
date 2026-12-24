"""Compile LaTeX to PDF with pdflatex and inspect the result."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

from pypdf import PdfReader

from optapply.profile.models import MasterProfile


class LatexError(Exception):
    pass


def _tinytex_default() -> Path | None:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    candidate = Path(appdata) / "TinyTeX" / "bin" / "windows" / "pdflatex.exe"
    return candidate if candidate.exists() else None


def find_pdflatex() -> str:
    override = os.environ.get("OPTAPPLY_PDFLATEX")
    if override:
        if Path(override).exists():
            return override
        raise LatexError(f"pdflatex not found at OPTAPPLY_PDFLATEX={override}")
    found = shutil.which("pdflatex") or _tinytex_default()
    if not found:
        raise LatexError("pdflatex not found: install TinyTeX or set OPTAPPLY_PDFLATEX")
    return str(found)


def resume_jobname(p: MasterProfile) -> str:
    return "_".join(p.contact.name.split()) + "_Resume"


def _log_tail(log: Path, lines: int = 30) -> str:
    if not log.exists():
        return "(no log written)"
    return "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


def compile_pdf(tex: str, out_dir: Path, jobname: str) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf = out_dir / f"{jobname}.pdf"
    pdf.unlink(missing_ok=True)
    pdflatex = find_pdflatex()
    (out_dir / f"{jobname}.tex").write_text(tex, encoding="utf-8")
    try:
        result = subprocess.run(
            [pdflatex, "-interaction=nonstopmode", "-halt-on-error", f"-jobname={jobname}", f"{jobname}.tex"],
            cwd=out_dir,
            capture_output=True,
            timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,  # no console flash
        )
    except subprocess.TimeoutExpired as e:
        pdf.unlink(missing_ok=True)
        raise LatexError(f"pdflatex timed out after {e.timeout}s") from e
    if result.returncode != 0 or not pdf.exists():
        pdf.unlink(missing_ok=True)
        raise LatexError(f"pdflatex failed (exit {result.returncode}):\n{_log_tail(out_dir / f'{jobname}.log')}")
    return pdf


def page_count(pdf: Path) -> int:
    return len(PdfReader(pdf).pages)

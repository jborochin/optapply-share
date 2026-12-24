import os

from optapply.web.preview import pdf_preview, preview_path


def test_a_pdf_is_rendered_once_per_version(tmp_path):
    pdf = tmp_path / "Resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 v1")
    calls = []

    def render(src, out):
        calls.append(src)
        out.write_bytes(b"\x89PNG")

    first = pdf_preview(pdf, render=render)
    assert first == preview_path(pdf) and first.read_bytes() == b"\x89PNG"
    pdf_preview(pdf, render=render)
    assert len(calls) == 1
    later = first.stat().st_mtime + 10  # the PDF is rebuilt: drawn again
    os.utime(pdf, (later, later))
    pdf_preview(pdf, render=render)
    assert len(calls) == 2


def test_a_failed_render_leaves_no_image_behind(tmp_path):
    pdf = tmp_path / "Resume.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    def broken(src, out):
        out.write_bytes(b"half")
        raise RuntimeError("no Chromium")

    try:
        pdf_preview(pdf, render=broken)
    except RuntimeError:
        pass
    assert not preview_path(pdf).exists()

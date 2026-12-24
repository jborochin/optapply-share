"""Escape profile text for LaTeX and convert **bold** markup."""

_ESCAPES = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    # The default OT1 font encoding prints < and > as inverted punctuation in text mode.
    "<": r"$<$",
    ">": r"$>$",
}


def _escape(text: str) -> str:
    return "".join(_ESCAPES.get(ch, ch) for ch in text)


def latex(text: str) -> str:
    parts = text.split("**")
    if len(parts) % 2 == 0:  # odd number of ** markers: unbalanced, keep literal
        return _escape(text)
    return "".join(
        rf"\textbf{{{_escape(part)}}}" if i % 2 else _escape(part) for i, part in enumerate(parts)
    )

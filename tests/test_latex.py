from optapply.resume.latex import latex


def test_specials_escaped():
    assert latex("Travel Planner & Itinerary Generator") == r"Travel Planner \& Itinerary Generator"
    assert latex("95% of #1 a_b $5 {x}") == r"95\% of \#1 a\_b \$5 \{x\}"
    assert latex("~^\\") == r"\textasciitilde{}\textasciicircum{}\textbackslash{}"


def test_angle_brackets_use_math_mode():
    assert latex("<10ms and >5") == r"$<$10ms and $>$5"


def test_bold_markup():
    assert latex("cut by **30%** fast") == r"cut by \textbf{30\%} fast"


def test_unbalanced_bold_is_literal():
    out = latex("**95% coverage")
    assert r"\textbf" not in out and out == r"**95\% coverage"


def test_unicode_passes_through():
    assert latex("Fetch–Decode–Execute, Conway’s") == "Fetch–Decode–Execute, Conway’s"

import re

from dashboard.styles import load_css


def test_load_css_never_has_text_outside_style_tags():
    """
    Regression test for a real bug: dashboard/styles.py's load_css() is
    a straight string concatenation of several _css_*() section
    functions. _css_base() opens the (only, shared) <style> tag and
    _css_misc() closes it - every section in between relies on being
    positioned inside that span. A section appended AFTER _css_misc()
    without its own <style>/</style> wrapper renders as literal, visible
    text on the page instead of being applied as CSS - exactly what
    happened here.

    This walks the full concatenated stylesheet and fails if any
    non-whitespace text sits outside of a <style>...</style> span,
    however many separate style blocks load_css() ends up assembling.
    """
    css = load_css()
    segments = re.split(r"(<style>|</style>)", css)

    depth = 0
    leaked = []
    for segment in segments:
        if segment == "<style>":
            depth += 1
        elif segment == "</style>":
            depth -= 1
            assert depth >= 0, "Unbalanced </style> tag in load_css() output"
        elif depth == 0 and segment.strip():
            leaked.append(segment.strip())

    assert depth == 0, "Unbalanced <style> tag in load_css() output"
    assert not leaked, f"CSS text rendering outside <style> tags: {leaked}"


def test_load_css_contains_expected_selectors():
    # Sanity check that the machine-status/admin-console CSS added in a
    # later pass is actually present (not just correctly wrapped).
    css = load_css()
    for selector in (".machine-status-card", ".status-badge", ".admin-console-banner", ".nav-pills-label"):
        assert selector in css

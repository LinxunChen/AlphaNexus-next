"""Compact score labels that keep exact zero distinct from rounded zero."""


def score_number(value, digits=1):
    rendered = f"{value:.{digits}f}"
    if value > 0 and float(rendered) == 0:
        return "<0.01" if value < 0.01 else f"{value:.2f}"
    return rendered


def change_number(value):
    if not value:
        return "持平"
    if float(f"{value:.1f}") == 0:
        return "微升" if value > 0 else "微降"
    return f"{value:+.1f}"


def precise(value, digits=4, *, signed=False):
    """Reveal extra decimals only when rounding would hide a nonzero reading."""
    prefix = "+" if signed else ""
    if not value:
        return f"{0:.{digits}f}"
    rendered = format(value, f"{prefix}.{digits}f")
    if float(rendered):
        return rendered
    return format(value, f"{prefix}.3g")

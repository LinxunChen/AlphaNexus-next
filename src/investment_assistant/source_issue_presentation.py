"""Render saved source lifecycles through the same active-incident view as the overview."""
from .issue_explanations import build_groups
from .issue_group_presentation import render_groups


def render_source_issues(issues, *, now=None, current_html=''):
    groups = build_groups([], recent=issues, now=now)
    return current_html + render_groups(groups, now=now)

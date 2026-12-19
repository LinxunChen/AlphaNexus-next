"""Navigation keeps score provenance and never replaces the existing asset detail."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from bs4 import BeautifulSoup

from investment_assistant.asset_catalog import ASSETS
from investment_assistant.presentation import render_asset_navigation, render_product
from investment_assistant.product import read_asset_page, read_product
from investment_assistant.storage import initialize


def test_navigation_uses_common_fixed_bands_and_keeps_provenance():
    rows = [deepcopy(a) for a in ASSETS]
    for row, value in zip(rows, [3.9, 4, 6, 6.1, 8.2, None], strict=True):
        row['score'] = dict(value=value, date='2026-10-27', status='current')
    rows[0]['score'].update(status='stale', reason='保留旧分数')
    rows[3]['score']['qualification'] = 'research_reference'
    rows[4]['score']['qualification'] = 'research_observation_unqualified'
    soup = BeautifulSoup(render_asset_navigation(rows, '159361'), 'html.parser')
    links = soup.select('a')
    assert len(links) == 6
    assert [a.select_one('.asset-tab-band').text for a in links] == [
        '偏低', '普通', '普通', '偏高', '偏高', '模型待研究']
    assert '上次评分' in links[0].text and '2026-10-27' in links[0]['title']
    assert '参考快照' in links[3].text
    assert [a.select_one('.asset-tab-name').text for a in links] == [
        '纳斯达克100 ETF', '伯克希尔 B 股', '红利低波ETF', '红利质量ETF', '中证A500ETF', '黄金ETF']
    assert [a.select_one('.asset-tab-code').text for a in links] == [a['symbol'] for a in ASSETS]
    assert '易方达中证A500ETF' in links[4]['title']
    assert links[4]['aria-current'] == 'true' and links[4]['href'] == '/?asset=159361'
    assert links[5].select_one('strong') is None


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -1, 11, '8.0'])
def test_invalid_score_does_not_become_an_attraction_signal(value):
    row = {**ASSETS[0], 'score': {'value': value, 'status': 'unavailable'}}
    soup = BeautifulSoup(render_asset_navigation([row], 'QQQM'), 'html.parser')
    assert soup.select_one('strong') is None
    assert soup.select_one('.asset-tab-band').text == '摘要不可用'


def test_selected_page_only_adds_navigation_and_preserves_full_asset(tmp_path):
    from investment_assistant.presentation import render_asset

    path = tmp_path / 'runtime.sqlite'
    initialize(path)
    now = datetime(2026, 10, 27, 10, tzinfo=UTC)
    for symbol in [a['symbol'] for a in ASSETS]:
        product = read_asset_page(path, now, symbol)
        asset = product['assets'][0]
        assert len(product['assets']) == 1 and len(product['navigation_assets']) == 6
        selected = next(a for a in product['navigation_assets'] if a['symbol'] == symbol)
        assert selected['score']['value'] == asset['score']['value']
        html = render_product(product, symbol=symbol)
        assert render_asset(asset) in html
        assert '投资仪表盘' in html and '参考上轮回撤幅度' in html
        assert '评分拆解' not in BeautifulSoup(html, 'html.parser').select_one('.score-asset-nav').text
    assert len(read_product(path, now)['assets']) == 6


def test_one_unavailable_companion_keeps_other_navigation_scores(tmp_path, monkeypatch):
    from investment_assistant.asset_navigation import read_navigation_assets

    path = tmp_path / 'runtime.sqlite'
    initialize(path)
    now = datetime(2026, 10, 27, 10, tzinfo=UTC)
    selected = {**ASSETS[0], 'score': {'value': 5.5, 'status': 'current'}}
    monkeypatch.setattr('investment_assistant.x0599_runtime.read_observation',
                        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError('unavailable')))
    rows = read_navigation_assets(path, now, selected, {'US': {}, 'CN': {}})
    assert rows[0]['score']['value'] == 5.5
    assert all(row['score']['value'] is None for row in rows[1:])
    assert rows[1]['score']['reason'] == '评分摘要暂不可用'

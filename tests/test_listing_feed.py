import importlib.util
import io
import json

from pathlib import Path

import pytest


SRC = Path(__file__).resolve().parents[1] / 'oci-gajaeway/ops/listing-feed.py'


@pytest.fixture(autouse=True)
def profile_feed(tmp_path, monkeypatch):
    global feed
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({'oci_dashboard_url': 'https://oci.example:9443'}))
    monkeypatch.setenv('SEOYU_PROFILE', str(profile))
    spec = importlib.util.spec_from_file_location('listing_feed', SRC)
    feed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(feed)


@pytest.fixture
def setup_feed(tmp_path, monkeypatch):
    monkeypatch.setattr(feed, 'STATE', tmp_path / 'state.json')
    monkeypatch.setattr(feed, 'LOG', tmp_path / 'feed.log')
    monkeypatch.setattr(feed, 'KEY', tmp_path / 'key')
    feed.KEY.write_text('fixture-key')
    monkeypatch.setattr(feed, 'token_opens', lambda _: False)
    return tmp_path


def test_endpoint_notices_seed_then_send_once(setup_feed, monkeypatch):
    row = {'exchange': 'bithumb', 'market': 'KRW', 'symbols': ['ACE'],
           'at': '2026-12-04T17:30:03', 'is_listing': True, 'token_ids': {'ACE': 'abc'}}
    previous = {'exchange': 'upbit', 'market': 'BTC', 'symbols': ['OLD'],
                'at': '2026-12-01', 'is_listing': True}
    snapshot = {'venues': [previous], 'upbit': [], 'bithumb': [
        {'kind': 'market_addition', 'notice_id': '1656039', 'notice_url': 'https://feed.bithumb.com/notice/1656039',
         'symbols': ['ACE'], 'title': 'notice'}]}
    requests = []

    class Response(io.BytesIO):
        status = 200

    def open_url(url, timeout):
        if isinstance(url, str):
            assert url == 'https://oci.example:9443/api/listings'
            return Response(json.dumps(snapshot).encode())
        requests.append(json.loads(url.data))
        return Response(b'')

    monkeypatch.setattr(feed, 'open_dashboard', open_url)
    monkeypatch.setattr(feed.urllib.request, 'urlopen', open_url)
    assert feed.main() == 0
    assert not requests
    snapshot['venues'].append(row)
    assert feed.main() == 1
    assert requests[0]['items'][0]['notice_url'] == 'https://feed.bithumb.com/notice/1656039'
    assert requests[0]['items'][0]['dashboard'] == {}
    assert json.loads(feed.STATE.read_text())['seen'] == ['upbit|BTC|OLD|2026-12-01', 'bithumb|KRW|ACE|2026-12-04T17:30:03']
    assert feed.main() == 0 and len(requests) == 1


def test_bad_response_and_post_failure_do_not_advance_seen(setup_feed, monkeypatch):
    row = {'exchange': 'upbit', 'symbols': ['BTC'], 'market': 'KRW', 'at': '2026-12-05', 'is_listing': True}
    feed.STATE.write_text('{"seen": []}')
    snapshot = {'venues': [row], 'upbit': [], 'bithumb': []}

    def open_url(url, timeout):
        if isinstance(url, str):
            return io.BytesIO(json.dumps(snapshot).encode())
        raise OSError('webhook unavailable')

    monkeypatch.setattr(feed, 'open_dashboard', open_url)
    monkeypatch.setattr(feed.urllib.request, 'urlopen', open_url)
    with pytest.raises(OSError, match='webhook unavailable'):
        feed.main()
    assert json.loads(feed.STATE.read_text()) == {'seen': []}
    del snapshot['venues']
    with pytest.raises(ValueError, match='malformed listings feed'):
        feed.main()
    assert json.loads(feed.STATE.read_text()) == {'seen': []}
    snapshot['venues'] = [{}]
    with pytest.raises(ValueError, match='invalid venue'):
        feed.main()
    assert json.loads(feed.STATE.read_text()) == {'seen': []}


def test_unreachable_feed_is_not_empty(setup_feed, monkeypatch):
    def unavailable(url, timeout):
        raise OSError('feed unreachable')

    monkeypatch.setattr(feed, 'open_dashboard', unavailable)
    with pytest.raises(OSError, match='feed unreachable'):
        feed.main()
    assert not feed.STATE.exists()


def test_upbit_notice_and_verified_dashboard_link(monkeypatch):
    notice = {'kind': 'new_listing', 'notice_id': 'f55e3830-7a5c-4bc7-a0e1-07f9476718de', 'symbols': ['BTC'], 'title': 'Upbit listing'}
    urls = feed.notice_urls({'upbit': [notice], 'bithumb': []})
    monkeypatch.setattr(feed, 'token_opens', lambda token: token == 'known')
    row = {'exchange': 'upbit', 'market': 'KRW', 'symbols': ['BTC'], 'at': '2026-12-05',
           'token_ids': {'BTC': 'known', 'ETH': 'unknown'}}
    item = feed.item_for(row, urls)
    assert item['notice_url'] == 'https://upbit.com/service_center/notice?id=f55e3830-7a5c-4bc7-a0e1-07f9476718de'
    assert item['dashboard'] == {'BTC': feed.DASHBOARD + '/#known?tab=sources'}


def test_mixed_null_exchange_snapshot_seeds_listing(setup_feed, monkeypatch):
    snapshot = {'venues': [{'exchange': None, 'is_listing': True},
                           {'exchange': 'upbit', 'is_listing': True, 'market': 'KRW',
                            'symbols': ['BTC'], 'at': '2026-12-05'}], 'upbit': [], 'bithumb': []}
    monkeypatch.setattr(feed, 'open_dashboard', lambda url, timeout: io.BytesIO(json.dumps(snapshot).encode()))
    assert feed.main() == 0
    assert json.loads(feed.STATE.read_text())['seen'] == ['upbit|KRW|BTC|2026-12-05']


@pytest.mark.parametrize('field', ['at', 'market'])
@pytest.mark.parametrize('value', [None, ''])
def test_missing_identity_never_seeds_or_sends(setup_feed, monkeypatch, field, value):
    row = {'exchange': 'upbit', 'is_listing': True, 'market': 'KRW', 'symbols': ['BTC'], 'at': '2026-12-05'}
    row[field] = value
    snapshot = {'venues': [row], 'upbit': [], 'bithumb': []}
    monkeypatch.setattr(feed, 'open_dashboard', lambda url, timeout: io.BytesIO(json.dumps(snapshot).encode()))
    with pytest.raises(ValueError, match='invalid listing row'):
        feed.main()
    assert not feed.STATE.exists()
    feed.STATE.write_text('{"seen": []}')
    with pytest.raises(ValueError, match='invalid listing row'):
        feed.main()
    assert json.loads(feed.STATE.read_text()) == {'seen': []}


def test_notice_must_be_listing_and_unambiguous():
    row = {'exchange': 'bithumb', 'symbols': ['ACE'], 'market': 'KRW', 'at': '2026-12-05',
           'title': 'venue title', 'source_url': 'https://example.org/venue'}
    notice = {'kind': 'market_addition', 'notice_id': '1', 'symbols': ['ACE'], 'title': 'listing'}
    nonlisting = {'kind': 'listing_update', 'notice_id': '2', 'symbols': ['ACE'], 'title': 'unrelated'}
    urls = feed.notice_urls({'upbit': [], 'bithumb': [nonlisting, notice]})
    assert feed.item_for(row, urls)['title'] == 'listing'
    urls = feed.notice_urls({'upbit': [], 'bithumb': [notice, {**notice, 'notice_id': '3'}]})
    item = feed.item_for(row, urls)
    assert item['title'] == 'venue title' and item['notice_url'] is None
    assert item['source_url'] == 'https://example.org/venue'
    assert feed.item_for(row, feed.notice_urls({'upbit': [], 'bithumb': [nonlisting]}))['title'] == 'venue title'
    urls = feed.notice_urls({'upbit': [], 'bithumb': [notice]})
    assert feed.item_for({**row, 'symbols': ['ACE', 'OTHER']}, urls)['notice_url'] is None


def test_notice_ids_reject_unsafe_or_wrong_exchange_values():
    upbit = {'kind': 'new_listing', 'symbols': ['BTC'], 'title': 'Upbit listing'}
    bithumb = {'kind': 'market_addition', 'symbols': ['ACE'], 'title': 'Bithumb listing'}
    for value in ('123&other=1', '../notice', 'not-a-uuid'):
        assert feed.notice_urls({'upbit': [{**upbit, 'notice_id': value}], 'bithumb': []}) == {}
    for value in ('0', '-1', '１２３', 'abc-123'):
        assert feed.notice_urls({'upbit': [], 'bithumb': [{**bithumb, 'notice_id': value}]}) == {}
    urls = feed.notice_urls({'upbit': [{**upbit, 'notice_id': '123'}],
                             'bithumb': [{**bithumb, 'notice_id': '1656039'}]})
    assert urls['upbit', 'BTC'] == {('Upbit listing', 'https://upbit.com/service_center/notice?id=123')}
    assert urls['bithumb', 'ACE'] == {('Bithumb listing', 'https://feed.bithumb.com/notice/1656039')}


def test_redirect_guard_refuses_off_origin_for_feed_and_token(tmp_path, monkeypatch):
    handler = feed.DashboardRedirect()
    req = feed.urllib.request.Request(feed.FEED)
    for url in ['https://example.org/api/listings', feed.DASHBOARD.replace(':9443', ':443') + '/api/listings',
                'https://oci.example.evil.example:9443/api/listings']:
        with pytest.raises(ValueError, match='outside confirmed origin'):
            handler.redirect_request(req, None, 302, 'Found', {}, url)
    assert handler.redirect_request(req, None, 302, 'Found', {}, feed.DASHBOARD + '/other').full_url == feed.DASHBOARD + '/other'

    class FakeOpener:
        def open(self, url, timeout):
            handler.redirect_request(feed.urllib.request.Request(url), None, 302, 'Found', {}, 'https://evil.example/')

    monkeypatch.setattr(feed, 'STATE', tmp_path / 'state.json')
    monkeypatch.setattr(feed.urllib.request, 'build_opener', lambda *args: FakeOpener())
    with pytest.raises(ValueError, match='outside confirmed origin'):
        feed.main()
    assert not feed.STATE.exists()
    assert not feed.token_opens('token')

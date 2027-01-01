"""Tests for the hourly USGS cache (issue #28)."""
import threading
import time
from unittest.mock import patch

import app as webapp
from data_cache import (DataCache, MAX_AGE_SECONDS, REFRESH_SECONDS,
                        RETRY_SECONDS)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def make(*results):
    """A cache whose loader returns `results` in turn; exceptions are raised."""
    clock, calls, queue = Clock(), [], list(results)

    def loader():
        calls.append(clock.now)
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return DataCache({'k': loader}, clock=clock), clock, calls


def test_fetches_once_then_serves_saved_copy():
    cache, clock, calls = make('a')
    start = clock.now
    assert cache.get('k') == ('a', start)
    clock.now += REFRESH_SECONDS - 1
    cache.refresh_due()
    assert cache.get('k') == ('a', start)
    assert len(calls) == 1


def test_background_refresh_replaces_data_after_an_hour():
    cache, clock, calls = make('a', 'b')
    cache.refresh_due()
    clock.now += REFRESH_SECONDS
    assert cache.get('k')[0] == 'a'  # a visitor never triggers the refetch
    assert len(calls) == 1
    cache.refresh_due()
    assert cache.get('k') == ('b', clock.now)


def test_failed_refresh_keeps_last_good_and_retries_soon():
    for failure in (None, [], RuntimeError('boom')):
        cache, clock, calls = make('a', failure, 'b')
        cache.refresh_due()
        fetched_at = clock.now
        clock.now += REFRESH_SECONDS
        cache.refresh_due()
        assert cache.get('k') == ('a', fetched_at)
        clock.now += RETRY_SECONDS
        cache.refresh_due()
        assert cache.get('k') == ('b', clock.now)


def test_data_past_max_age_is_unavailable():
    cache, clock, _ = make('a', None, None)
    cache.refresh_due()
    clock.now += MAX_AGE_SECONDS + 1
    assert cache.get('k') == (None, None)


def test_outage_from_cold_start_costs_one_fetch_per_retry_window():
    cache, clock, calls = make(None, 'a')
    for _ in range(5):
        assert cache.get('k') == (None, None)
    assert len(calls) == 1
    clock.now += RETRY_SECONDS
    assert cache.get('k')[0] == 'a'


def test_simultaneous_cold_requests_share_one_fetch():
    calls, results = [], []

    def slow():
        calls.append(1)
        time.sleep(0.1)
        return 'a'

    cache = DataCache({'k': slow})
    threads = [threading.Thread(target=lambda: results.append(cache.get('k')[0]))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == ['a'] * 8
    assert len(calls) == 1


def _usgs_lake(value):
    return {"value": {"timeSeries": [{
        "variable": {"variableCode": [{"value": "62614"}]},
        "values": [{"value": [{"value": value}]}]}]}}


def _fresh_cache():
    loaders = {k: e.loader for k, e in webapp.usgs_cache._entries.items()}
    return patch.object(webapp, 'usgs_cache', DataCache(loaders))


def test_status_endpoint_fetches_once_and_reports_fetch_time():
    client = webapp.app.test_client()
    with _fresh_cache(), \
         patch.object(webapp.monitor, 'fetch_current_data',
                      return_value=_usgs_lake("907.27")) as lake, \
         patch.object(webapp.monitor, 'fetch_current_river_flow',
                      return_value={'cfs': 124.0, 'timestamp': 't'}) as river:
        first = client.get('/api/status').get_json()
        second = client.get('/api/status').get_json()
    assert first == second  # includes the timestamp
    assert (first['elevation'], first['river_flow_cfs']) == (907.27, 124.0)
    assert lake.call_count == river.call_count == 1


def test_no_data_sentinel_is_an_error_not_an_empty_lake():
    with _fresh_cache(), \
         patch.object(webapp.monitor, 'fetch_current_data',
                      return_value=_usgs_lake("-999999")):
        body = webapp.app.test_client().get('/api/status').get_json()
    assert body['status'] == 'error'


def test_every_chart_range_has_a_cache_entry():
    client = webapp.app.test_client()
    with _fresh_cache(), \
         patch.object(webapp.monitor, 'fetch_historical_data',
                      side_effect=lambda d: {'lake_data': [d]}), \
         patch.object(webapp.monitor, 'fetch_river_flow_12hr',
                      side_effect=lambda d: [d]):
        for days, flow_days in ((30, 30), (90, 90), (365, 90)):
            assert client.get(f'/api/history?days={days}').get_json()['data'] == [days]
            assert client.get(f'/api/flow-12hr?days={days}').get_json()['data'] == [flow_days]

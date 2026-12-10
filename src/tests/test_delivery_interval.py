"""The "current" limit follows the delivery interval actually observed (batches from the machine simulator)."""
from datetime import datetime, timedelta

from factory_data.live_provider import DeliveryIntervalTracker

T0 = datetime(2026, 11, 13, 12, 55, 35)


def test_smallest_jump_is_the_delivery_interval():
    t = DeliveryIntervalTracker()
    assert t.observe("M1", T0) is None                              # nothing learned from one read
    assert t.observe("M1", T0) is None                              # same newest record: no jump
    assert t.observe("M1", T0 + timedelta(seconds=30)) == 30        # one batch later
    assert t.observe("M2", T0) == 30
    assert t.observe("M2", T0 + timedelta(seconds=90)) == 30        # a long pause between views: larger jump ignored


def test_frequent_writers_keep_the_short_interval():
    t = DeliveryIntervalTracker()
    for i in range(1, 6):
        learned = t.observe("M1", T0 + timedelta(seconds=5 * i))
    assert learned == 5                                              # real machines writing every 5 s


def test_limit_uses_the_observed_interval(monkeypatch):
    from factory_data import live_provider as lp
    from factory_data.results import Status

    class Settings:
        stale_multiplier = 3.0
        frequency_seconds = 5

        def effective_stale_after_seconds(self):
            return 30

    newest = {"value": T0}

    class Repo:
        def latest_history_timestamp(self, machine_id):
            return newest["value"]

    monkeypatch.setattr(lp, "DELIVERY_INTERVAL", DeliveryIntervalTracker())
    now = {"value": T0 + timedelta(seconds=5)}
    provider = lp.DashboardLiveStatusProvider(source=None, repo=Repo(), settings=Settings(), now=lambda: now["value"])
    data = {"state": "WORKING"}
    provider._with_freshness("M1", dict(data), [], "test")           # first read
    newest["value"] = T0 + timedelta(seconds=30)                     # next simulator batch arrives
    provider._with_freshness("M1", dict(data), [], "test")
    now["value"] = T0 + timedelta(seconds=62)                        # 32 s after the newest record, batch not yet due
    res = provider._with_freshness("M1", dict(data), [], "test")
    assert res.status == Status.SUCCESS and res.data["stale_after_seconds"] == 90
    now["value"] = T0 + timedelta(seconds=130)                       # 100 s: the source really stopped
    assert provider._with_freshness("M1", dict(data), [], "test").status == Status.STALE

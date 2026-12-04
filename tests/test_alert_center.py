from threading import Event, Thread
from unittest.mock import Mock

from fastapi.testclient import TestClient

from sreseed.console.alert_center import AlertCenter
from sreseed.console.app import create_app
from sreseed.console.service import ConsoleService
from sreseed.storage import SQLiteRegistry


def test_persistent_episode_claim_retry_and_isolation(tmp_path):
    registry = SQLiteRegistry(tmp_path / "alerts.sqlite")
    center = AlertCenter(registry)
    scope = ("west", "shop")
    signal = (*scope, "shop/cart", "availability", "No ready endpoints")
    first = center.observe(*signal)
    peer = AlertCenter(registry)
    assert peer.observe(*signal)["alert_id"] == first["alert_id"]
    peer.observe("east", *signal[1:])
    center.dispatch_pending("west", lambda _: None)
    assert peer.list_alerts(*scope)[0]["dispatch_status"] == "unrouted"
    center.dispatch_pending("west", Mock(side_effect=RuntimeError("cannot read evidence")))
    assert peer.list_alerts(*scope)[0]["error"] == "cannot read evidence"

    entered, finish = Event(), Event()

    def handle(seen):
        assert set(seen) == {"alert_id", "context", "namespace", "service", "kind", "summary"}
        entered.set()
        assert finish.wait(3)
        return {"report_id": "r1"}

    worker = Thread(target=center.dispatch_pending, args=("west", handle))
    worker.start()
    try:
        assert entered.wait(3)
        duplicate = Mock()
        peer.dispatch_pending("west", duplicate)
        duplicate.assert_not_called()
    finally:
        finish.set()
        worker.join(3)
    peer.resolve_missing(*scope, set(), {"shop/cart"})
    assert peer.list_alerts(*scope)[0]["result"] == {"report_id": "r1"}
    assert peer.list_alerts(*scope)[0]["status"] == "resolved"
    assert peer.list_alerts("east", "shop")[0]["dispatch_status"] == "pending"
    assert center.observe(*signal)["alert_id"] != first["alert_id"]
    assert len(center.list_alerts(*scope)) == 2
    assert not center.list_alerts("west", "other")


def test_monitor_runs_before_opening_tab_and_exposes_scope_errors(tmp_path, monkeypatch):
    service = ConsoleService(SQLiteRegistry(tmp_path / "console.sqlite"), context="one")
    scanned = Event()
    monkeypatch.setattr(service, "alert_scopes", lambda: {("one", "bad"), ("one", "shop")})

    def scan(context, namespace):
        if namespace == "bad":
            raise RuntimeError("Failed to read EndpointSlice")
        service.alert_center.observe(
            context, namespace, "shop/cart", "availability", "No endpoints"
        )
        scanned.set()

    monkeypatch.setattr(service, "monitor_alerts", scan)
    with TestClient(create_app(service)) as client:
        assert scanned.wait(3)
        data = client.get("/api/alerts?context=one&namespace=shop").json()
        assert [row["service"] for row in data["alerts"]] == ["shop/cart"]
        assert client.get("/api/alerts?context=two&namespace=shop").json()["alerts"] == []
        bad = client.get("/api/alerts?context=one&namespace=bad").json()
        assert bad["monitor_error"] == "Failed to read EndpointSlice"

import logging

import pytest

from logging_config import (
    _BOUND,
    _SPAN_ID,
    _TRACE_ID,
    TraceContextMiddleware,
    _client_ip,
)


VALID_TRACE_ID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
VALID_SPAN_ID = "bbbbbbbbbbbbbbbb"
VALID_TRACEPARENT = f"00-{VALID_TRACE_ID}-{VALID_SPAN_ID}-01"


def _capture_record(caplog, event):
    for r in caplog.records:
        if getattr(r, "event", None) == event:
            return r
    return None


def test_traceparent_header_propagates_to_log_and_response(app, client, caplog):
    with caplog.at_level(logging.INFO, logger="app.request"):
        resp = client.get("/health", headers={"traceparent": VALID_TRACEPARENT})

    assert resp.status_code == 200
    assert resp.headers.get("X-Trace-Id") == VALID_TRACE_ID
    assert resp.headers.get("X-Request-Id") == VALID_TRACE_ID

    rec = _capture_record(caplog, "http_request")
    assert rec is not None, "no http_request log emitted"
    assert rec.trace_id == VALID_TRACE_ID
    assert getattr(rec, "parent_span_id", None) == VALID_SPAN_ID


def test_unknown_traceparent_mints_fresh_trace(app, client):
    resp = client.get("/health")
    tid = resp.headers.get("X-Trace-Id")
    assert tid is not None
    assert len(tid) == 32
    assert all(c in "0123456789abcdef" for c in tid)


def test_wsgi_middleware_clears_stale_bound_before_request(app):
    _BOUND.set({"leaked_user_id": "alice"})
    _TRACE_ID.set("stale-trace-id-from-prior-request")

    captured: dict = {}

    def fake_downstream(environ, start_response):
        captured["bound"] = dict(_BOUND.get())
        captured["trace"] = _TRACE_ID.get()
        start_response("200 OK", [])
        return [b""]

    middleware = TraceContextMiddleware(fake_downstream)
    middleware({"PATH_INFO": "/", "REQUEST_METHOD": "GET"}, lambda *a, **kw: None)

    assert captured["bound"] == {}, "_BOUND leaked from prior request"
    assert captured["trace"] != "stale-trace-id-from-prior-request"
    assert captured["trace"] is not None and len(captured["trace"]) == 32


def test_bind_does_not_leak_between_test_client_requests(app, client, caplog):
    _BOUND.set({"unique_marker_xyz": "from_prior_request"})

    with caplog.at_level(logging.INFO, logger="app.request"):
        client.get("/health")

    rec = _capture_record(caplog, "http_request")
    assert rec is not None
    assert not hasattr(rec, "unique_marker_xyz"), (
        "bound field from a prior context leaked into the next request's log"
    )


def test_context_filter_stamps_ip_user_id_trace_on_request_log(app, client, caplog):
    with caplog.at_level(logging.INFO, logger="app.request"):
        client.get("/health", environ_base={"REMOTE_ADDR": "10.0.0.7"})

    rec = _capture_record(caplog, "http_request")
    assert rec is not None
    assert rec.ip == "10.0.0.7"
    assert rec.user_id is None
    assert rec.trace_id and rec.trace_id != "-"


def test_client_ip_ignores_xff_without_trust_proxy(app, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    with app.test_request_context(
        "/",
        headers={"X-Forwarded-For": "1.2.3.4"},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    ):
        assert _client_ip() == "127.0.0.1"


def test_client_ip_honors_xff_when_proxy_trusted(app, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    with app.test_request_context(
        "/",
        headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    ):
        assert _client_ip() == "1.2.3.4"


def test_client_ip_falls_back_to_x_real_ip_when_no_xff(app, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    with app.test_request_context(
        "/",
        headers={"X-Real-IP": "9.9.9.9"},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    ):
        assert _client_ip() == "9.9.9.9"


@pytest.fixture(autouse=True)
def _reset_contextvars():
    _TRACE_ID.set(None)
    _SPAN_ID.set(None)
    _BOUND.set({})
    yield
    _TRACE_ID.set(None)
    _SPAN_ID.set(None)
    _BOUND.set({})


@pytest.mark.parametrize(
    "path", ["/reset-password/SeCrEtToKeN123", "/signup/invite/SeCrEtToKeN123"]
)
def test_access_log_redacts_tokens_in_path_and_referer(app, client, caplog, path):
    """Le jeton d'un lien de réinitialisation ou
    d'invitation n'est écrit ni dans l'URL ni dans le Referer journalisés."""
    with caplog.at_level(logging.INFO, logger="app.request"):
        client.get(path, headers={"Referer": f"https://example.test{path}?x=1"})

    rec = _capture_record(caplog, "http_request")
    assert rec is not None
    assert "SeCrEtToKeN123" not in rec.http["url"]
    assert "SeCrEtToKeN123" not in rec.http["referer"]
    assert rec.http["url"].endswith("/<jeton>")


def test_redaction_leaves_other_paths_alone():
    from logging_config import redact_token_paths

    assert redact_token_paths("/client/requests/42") == "/client/requests/42"
    assert redact_token_paths(None) is None


def test_every_token_route_is_redacted(app):
    """Une nouvelle route portant un `<token>` doit être ajoutée à la regex."""
    from logging_config import redact_token_paths

    token_rules = [r.rule for r in app.url_map.iter_rules() if "token" in r.arguments]
    assert token_rules
    for rule in token_rules:
        path = rule.replace("<token>", "SeCrEtToKeN123")
        assert "SeCrEtToKeN123" not in redact_token_paths(path), rule


def test_failed_task_log_keeps_arguments_out(caplog):
    import dramatiq
    from dramatiq import Worker

    from services.billing_tasks import broker

    @dramatiq.actor(max_retries=0, actor_name="test_failing_with_secret")
    def failing(*, html):
        raise RuntimeError("boom")

    worker = Worker(broker, worker_timeout=100)
    worker.start()
    try:
        with caplog.at_level(logging.ERROR, logger="dramatiq"):
            message = failing.send(html="https://exemple.test/reset-password/SECRET")
            broker.join(failing.queue_name)
            worker.join()
    finally:
        worker.stop()
        broker.actors.pop("test_failing_with_secret", None)

    failures = [
        r for r in caplog.records if "Failed to process message" in r.getMessage()
    ]
    assert failures
    assert "SECRET" not in caplog.text
    assert message.message_id in failures[0].getMessage()

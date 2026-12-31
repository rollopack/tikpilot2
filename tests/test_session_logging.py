import logging


def test_successful_session_open_is_logged_at_debug(monkeypatch, caplog):
    from app import sessions

    class FakeSession:
        def open(self):
            pass

    fake_session = FakeSession()
    monkeypatch.setattr(sessions, "MikroTik", lambda *_args, **_kwargs: fake_session)
    monkeypatch.setattr(sessions, "decrypt", lambda _value: "")
    monkeypatch.setattr(sessions, "_enable_keepalive", lambda _session: None)

    device = {
        "id": 17,
        "password_enc": "encrypted",
        "name": "Router",
        "host": "192.0.2.17",
    }
    pool = sessions.SessionPool()

    with caplog.at_level(logging.DEBUG, logger="tikpilot2.sessions"):
        pool._connect(device)

    records = [
        record for record in caplog.records
        if record.name == "tikpilot2.sessions" and record.getMessage().startswith("Session opened")
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG


def test_successful_session_close_summary_is_logged_at_debug(caplog):
    from app.sessions import SessionPool

    class FakeSession:
        closed = False

        def close(self):
            self.closed = True

    pool = SessionPool()
    session = FakeSession()
    pool._sessions[17] = session

    with caplog.at_level(logging.DEBUG, logger="tikpilot2.sessions"):
        pool.close_all()

    assert session.closed
    records = [
        record for record in caplog.records
        if record.name == "tikpilot2.sessions" and record.getMessage() == "Closed sessions: 1"
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG

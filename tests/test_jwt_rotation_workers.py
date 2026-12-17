"""Warm worker and rotating worker must agree without a restart or TTL wait."""
from __future__ import annotations

import multiprocessing as mp

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from src.core import auth_tokens as tokens
from src.core import secret_rotation as rotation
from src.db import session
from src.db.models import AppSettings, AuditLog, User


def _issue():
    return tokens.create_token(User(
        id="rotation-test", username="rotation-test", role="member", token_version=0,
    )).token


def _bind(monkeypatch, engine):
    factory = sessionmaker(bind=engine)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    monkeypatch.setattr(session, "WriteSessionLocal", factory)
    monkeypatch.setattr(session, "SessionLocal", factory)
    # 旧实现从模块直接导入工厂，回跑修复前的用例也必须只连隔离库。
    monkeypatch.setattr(tokens, "SessionLocal", factory, raising=False)


@pytest.fixture
def primary(monkeypatch, tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'rotation.db'}")
    for model in (AppSettings, AuditLog):
        model.__table__.create(engine)
    _bind(monkeypatch, engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _rotate_elsewhere(url, sender, grace):
    engine = sa.create_engine(url)
    try:
        with pytest.MonkeyPatch.context() as patch:
            _bind(patch, engine)
            assert rotation.rotate_jwt_secret(grace_days=grace)["rotated"]
            sender.send((_issue(), tokens.get_admin_jwt_secret()))
    finally:
        sender.close()
        engine.dispose()


def _rotate(primary, grace):
    ctx = mp.get_context("spawn")
    reader, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_rotate_elsewhere, args=(primary.url, sender, grace))
    process.start()
    sender.close()
    try:
        assert reader.poll(30), "rotation worker timeout"
        result = reader.recv()
        process.join(15)
        assert process.exitcode == 0
        return result
    finally:
        reader.close()
        if process.is_alive():
            process.terminate()
            process.join(5)


def test_warm_worker_follows_committed_rotation(primary):
    old = _issue()
    assert tokens.decode_token(old) is not None
    new, derived = _rotate(primary, 7)
    assert tokens.decode_token(new) is not None, "new signature rejected by warm worker"
    assert tokens.decode_token(old) is not None, "old session lost during grace"
    assert bool(tokens.get_admin_jwt_secret() == derived)
    latest, _ = _rotate(primary, 0)
    assert tokens.decode_token(old) is None
    assert tokens.decode_token(new) is None
    assert tokens.decode_token(latest) is not None


def test_initialization_error_hides_sql_parameters(primary):
    def reject_insert(conn, cursor, statement, parameters, context, executemany):
        if "INSERT" in statement.upper():
            raise sa.exc.StatementError("insert failed", statement, parameters, ValueError())

    sa.event.listen(primary, "before_cursor_execute", reject_insert)
    with pytest.raises(RuntimeError, match="JWT 当前密钥不可用") as exc:
        tokens.get_jwt_secret()
    assert exc.value.__suppress_context__


def test_failed_rotation_never_publishes_partial_ring(primary):
    old = _issue()

    def reject_audit(conn, cursor, statement, parameters, context, executemany):
        if "INSERT INTO audit_logs" in statement:
            raise RuntimeError("injected audit failure")

    sa.event.listen(primary, "before_cursor_execute", reject_audit)
    with pytest.raises(RuntimeError):
        rotation.rotate_jwt_secret(grace_days=0)
    assert tokens.decode_token(old) is not None
    assert rotation.get_previous_records() == []
    assert rotation.get_last_rotated_at() is None


def test_scheduled_repeat_does_not_rotate_twice(primary):
    _issue()
    result = rotation.maybe_auto_rotate()
    assert result and result["rotated"]
    rotation._auto_rotate_job()
    with primary.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(AuditLog)) == 1


def test_grace_ends_exactly_at_expiry(primary, monkeypatch):
    from datetime import datetime

    old = _issue()
    result = rotation.rotate_jwt_secret(grace_days=1)
    assert tokens.decode_token(old) is not None
    expiry = datetime.fromisoformat(result["grace_expires_at"])
    monkeypatch.setattr(rotation, "_utc_now", lambda: expiry)
    assert tokens.decode_token(old) is None
    assert not rotation.get_grace_secrets()


def test_env_pin_and_independent_admin_key(primary, monkeypatch):
    import secrets

    monkeypatch.setenv("ADMIN_JWT_SECRET", secrets.token_hex(32))
    admin = tokens.get_admin_jwt_secret()
    monkeypatch.setenv("JWT_SECRET", "short")
    old = _issue()
    assert rotation.rotate_jwt_secret(grace_days=0)["rotated"]
    assert tokens.decode_token(old) is None
    assert bool(tokens.get_admin_jwt_secret() == admin)
    monkeypatch.setenv("JWT_SECRET", secrets.token_hex(32))
    pinned = _issue()
    assert not rotation.rotate_jwt_secret()["rotated"]
    assert rotation.maybe_auto_rotate(force=True) is None
    assert tokens.decode_token(pinned) is not None


def test_invalid_history_does_not_extend_grace(primary):
    import json

    old = _issue()
    rotation.rotate_jwt_secret(grace_days=1)
    active = _issue()
    history = rotation.get_previous_records()
    history[0].pop("expires_at")
    with primary.begin() as conn:
        conn.execute(sa.update(AppSettings).where(
            AppSettings.key == rotation.JWT_PREVIOUS_KEY,
        ).values(value=json.dumps(history)))
    assert tokens.decode_token(old) is None
    assert tokens.decode_token(active) is not None

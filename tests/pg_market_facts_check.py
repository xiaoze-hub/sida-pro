"""隔离 PG 验证迁移 260（观测列）与回退。

运行：
    pg_virtualenv -o shared_preload_libraries=timescaledb \
        /home/ubuntu/sida-venv/bin/python tests/pg_market_facts_check.py

只连 pg_virtualenv 建的临时库；启动前断言库名/角色不是生产。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

TIMESCALE = "timescaledb" in os.environ.get("PGOPTIONS", "")


def _url() -> str:
    user = os.environ.get("PGUSER") or os.environ.get("USER") or "postgres"
    host = os.environ.get("PGHOST") or "/var/run/postgresql"
    port = os.environ.get("PGPORT") or "5432"
    db = os.environ.get("PGDATABASE") or "postgres"
    return f"postgresql+psycopg2://{user}@{host}:{port}/{db}"


def main() -> int:
    url = _url()
    if os.environ.get("SIDA_DB_URL"):
        raise SystemExit("db_url_env_must_be_cleared")
    engine = create_engine(url, future=True)
    with engine.connect() as conn:
        db, role = conn.execute(text("SELECT current_database(), current_user")).one()
        print(f"isolated db={db} role={role}", flush=True)
        # pg_virtualenv 会给出 PGPORT; 生产库没有临时端口。仍拒绝业务库名。
        if not os.environ.get("PGPORT") or db == "sida":
            raise SystemExit("refuse_non_isolated_database")

    from src.web import migrations as m

    # 只跑与本次迁移相关的依赖表（skill_usage / llm_usage），再单独跑 260，
    # 避免在临时库里跑 160 个迁移带来的无关噪音。
    with engine.begin() as conn:
        m._m260_fact_observation_columns(conn)  # 表不存在时安全跳过
        conn.execute(text(
            "CREATE TABLE skill_usage (id SERIAL PRIMARY KEY, api_key_id INTEGER NOT NULL, "
            "skill_name VARCHAR NOT NULL, status_code INTEGER NOT NULL DEFAULT 200, "
            "duration_ms INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, "
            "channel VARCHAR(16) NOT NULL DEFAULT 'api', user_id VARCHAR(36), client_ip VARCHAR(64), "
            "created_at TIMESTAMP DEFAULT now())"
        ))
        conn.execute(text(
            "CREATE TABLE llm_usage (id SERIAL PRIMARY KEY, scene VARCHAR NOT NULL DEFAULT 'other', "
            "model_name VARCHAR DEFAULT '', prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, "
            "latency_ms INTEGER DEFAULT 0, user_id VARCHAR(36), run_id VARCHAR(36), "
            "created_at TIMESTAMP DEFAULT now())"
        ))
        # 历史行：只能旧列，模拟迁移前数据。
        conn.execute(text(
            "INSERT INTO skill_usage(api_key_id, skill_name, status_code, channel) VALUES(1,'get_quote',200,'api')"
        ))
        conn.execute(text("INSERT INTO llm_usage(scene, model_name) VALUES('chat','m')"))
        m._m260_fact_observation_columns(conn)
        m._m260_fact_observation_columns(conn)  # 幂等

    with engine.connect() as conn:
        for table, cols in (("skill_usage", ("data_status", "data_status_evidence")),
                            ("llm_usage", ("task", "reason"))):
            got = {
                r[0] for r in conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=:t"), {"t": table})
            }
            missing = set(cols) - got
            assert not missing, f"{table} missing {missing}"
        hist = conn.execute(text("SELECT data_status, task FROM skill_usage, llm_usage LIMIT 1")).one()
        assert hist == (None, None), f"historical rows must stay NULL, got {hist}"
        idx = {
            r[0] for r in conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE schemaname='public'"))
        }
        assert {"ix_skill_usage_status_created", "ix_llm_usage_task_created"} <= idx, idx

    # 回退：删除新增列/索引后，旧列路径必须仍可读写（旧镜像不认识新列）。
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_skill_usage_status_created"))
        conn.execute(text("DROP INDEX IF EXISTS ix_llm_usage_task_created"))
        conn.execute(text("ALTER TABLE skill_usage DROP COLUMN data_status, DROP COLUMN data_status_evidence"))
        conn.execute(text("ALTER TABLE llm_usage DROP COLUMN task, DROP COLUMN reason"))
        conn.execute(text(
            "INSERT INTO skill_usage(api_key_id, skill_name, status_code, channel) VALUES(2,'get_kline',200,'web')"
        ))
        conn.execute(text("INSERT INTO llm_usage(scene, model_name) VALUES('premarket','m2')"))
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT count(*) FROM skill_usage")).scalar()
        assert rows == 2, rows

    # 回退后重跑迁移：列与索引恢复，旧行仍 NULL。
    with engine.begin() as conn:
        m._m260_fact_observation_columns(conn)
    with engine.connect() as conn:
        nulls = conn.execute(text(
            "SELECT count(*) FROM skill_usage WHERE data_status IS NOT NULL"
        )).scalar()
        assert nulls == 0, nulls
        print("migration 260 apply/idempotent/rollback/re-apply: OK", flush=True)
    engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())

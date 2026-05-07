"""
为 PostgreSQL 的 jobs.job_type 枚举增加 mj_change（与代码里 JobType.mj_change 一致）。

在 backend 目录、已配置好 DATABASE_URL 的环境下执行：

  cd backend
  .\\.venv\\Scripts\\python.exe scripts\\ensure_job_type_mj_change.py

仅支持 postgresql 连接串；非 PG 会跳过并提示。
"""

from __future__ import annotations

import sys
from pathlib import Path

from sqlalchemy import text

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))


def main() -> int:
    from app.config import get_settings
    from app.db import engine

    url = (get_settings().database_url or "").lower()
    if not url.startswith("postgresql"):
        print("DATABASE_URL 非 PostgreSQL，跳过枚举迁移。", file=sys.stderr)
        return 0

    ddl = """
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_enum e
    JOIN pg_type t ON e.enumtypid = t.oid
    WHERE t.typname = 'job_type' AND e.enumlabel = 'mj_change'
  ) THEN
    ALTER TYPE job_type ADD VALUE 'mj_change';
  END IF;
END$$;
"""
    try:
        with engine.begin() as conn:
            conn.execute(text(ddl))
    except Exception as e:  # noqa: BLE001
        print("执行失败（请检查 DATABASE_URL 能否连上、且当前用户有 ALTER TYPE 权限）:", e, file=sys.stderr)
        return 1
    print("job_type 枚举已包含 mj_change（或原本已存在）。")
    print("请重启 Celery Worker 与 uvicorn，否则旧进程内 SQLAlchemy 仍不认 mj_change，会报 LookupError。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

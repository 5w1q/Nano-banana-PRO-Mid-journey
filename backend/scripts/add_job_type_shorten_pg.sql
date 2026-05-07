-- PostgreSQL：为 jobs.job_type 枚举增加 shorten（执行一次即可）
-- 若 API 用的库与手工 psql 不一致，请在 backend 目录执行：
--   python scripts/ensure_job_type_shorten.py
-- （会读取与 uvicorn 相同的 DATABASE_URL / .env）
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_enum e
    JOIN pg_type t ON e.enumtypid = t.oid
    WHERE t.typname = 'job_type' AND e.enumlabel = 'shorten'
  ) THEN
    ALTER TYPE job_type ADD VALUE 'shorten';
  END IF;
END$$;

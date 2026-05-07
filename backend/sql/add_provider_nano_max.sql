-- PostgreSQL：为 jobs.provider 枚举增加 NanoBanana-Pro Max（仅需在已有库上执行一次）
-- PostgreSQL 15+：可重复执行；更早版本请去掉 IF NOT EXISTS 并仅执行一次
ALTER TYPE provider_kind ADD VALUE IF NOT EXISTS 'nano_max';

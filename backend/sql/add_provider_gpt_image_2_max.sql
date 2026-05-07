-- PostgreSQL：为 jobs.provider 枚举增加 GPT-Image-2-Max（仅需在已有库上执行一次）
ALTER TYPE provider_kind ADD VALUE IF NOT EXISTS 'gpt_image_2_max';

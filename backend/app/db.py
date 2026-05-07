from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.config import get_settings

settings = get_settings()
# connect_timeout：错误 DATABASE_URL / 库不可达时避免登录等接口长时间挂死（浏览器看似「无反应」）
_engine_kw: dict = {"pool_pre_ping": True}
if settings.database_url.startswith("postgresql"):
    _engine_kw["connect_args"] = {"connect_timeout": 12}
engine = create_engine(settings.database_url, **_engine_kw)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

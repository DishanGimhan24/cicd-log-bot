import os
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base

RAW_DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./local_cicd.db").strip()

# Heroku postgres:// URL එක SQLAlchemy සඳහා postgresql:// බවට පත් කිරීම
if RAW_DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = RAW_DATABASE_URL.replace("postgres://", "postgresql://", 1)
else:
    DATABASE_URL = RAW_DATABASE_URL

connect_args = {}
engine_kwargs = {"pool_pre_ping": True}

if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
else:
    connect_args = {"sslmode": "require"}
    engine_kwargs.update({"pool_size": 5, "max_overflow": 10})

engine = create_engine(DATABASE_URL, connect_args=connect_args, **engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def init_db():
    """Create missing tables and apply small forward-compatible schema updates."""
    from app import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    workflow_run_columns = {
        column["name"] for column in inspect(engine).get_columns("workflow_runs")
    }
    if "conflict_reason" not in workflow_run_columns:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE workflow_runs ADD COLUMN conflict_reason TEXT")
            )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
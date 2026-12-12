import enum
import re
from datetime import datetime, timezone, timedelta
from sqlalchemy import (
    Column,
    Integer,
    BigInteger,
    String,
    Text,
    Float,
    DateTime,
    ForeignKey,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship, Session
from app.database import Base

MAX_STORED_CODE_CHARS = 30_000  # විශාල ගොනු නිසා DB පිරීම වැළැක්වීමට සීමාව (30KB)


class RunStatus(str, enum.Enum):
    ANALYZING = "ANALYZING"
    PR_OPEN = "PR_OPEN"
    NO_PR = "NO_PR"
    CONFLICT = "CONFLICT"
    MERGED = "MERGED"
    CLOSED = "CLOSED"
    FAILED = "FAILED"


def redact_sensitive_data(text: str | None) -> str:
    """Logs හෝ Code DB එකේ save කිරීමට පෙර API Keys, Tokens, Passwords මකා දමයි."""
    if not text:
        return ""
    patterns = [
        (r"ghp_[A-Za-z0-9_]{20,}", "[REDACTED_GITHUB_TOKEN]"),
        (r"github_pat_[A-Za-z0-9_]{20,}", "[REDACTED_GITHUB_PAT]"),
        (r"AIza[0-9A-Za-z\-_]{30,}", "[REDACTED_GEMINI_KEY]"),
        (r"postgres(?:ql)?://[^\s\"']+", "[REDACTED_DATABASE_URL]"),
        (r"(?i)(password|secret|token|api_key)\s*[:=]\s*['\"]?[^\s'\"]{6,}['\"]?", r"\1=[REDACTED]"),
    ]
    cleaned = text
    for pattern, replacement in patterns:
        cleaned = re.sub(pattern, replacement, cleaned)
    return cleaned


def prepare_code_for_storage(code: str | None) -> str | None:
    """රහස්‍ය දත්ත ඉවත් කර අවශ්‍ය අවම ප්‍රමාණයට සීමා කරයි."""
    if code is None:
        return None
    cleaned = redact_sensitive_data(code)
    if len(cleaned) > MAX_STORED_CODE_CHARS:
        return cleaned[:MAX_STORED_CODE_CHARS] + "\n... [TRUNCATED FOR STORAGE MINIMIZATION]"
    return cleaned


class WebhookDelivery(Base):
    """Duplicate webhook deliveries හඳුනාගෙන නැවත PR සෑදීම වළක්වයි."""
    __tablename__ = "webhook_deliveries"

    id = Column(Integer, primary_key=True, index=True)
    delivery_id = Column(String(128), unique=True, nullable=False, index=True)
    event_type = Column(String(64), nullable=False)
    repo_name = Column(String(255), nullable=True)
    run_id = Column(BigInteger, nullable=True)
    received_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class WorkflowRun(Base):
    """ප්‍රධාන CI/CD Failure වාර්තා වගුව."""
    __tablename__ = "workflow_runs"
    __table_args__ = (
        UniqueConstraint("repo_name", "run_id", name="uq_repo_run_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    workflow_name = Column(String(255), nullable=False)
    branch = Column(String(255), nullable=False)
    run_id = Column(BigInteger, nullable=False, index=True)
    commit_sha = Column(String(64), nullable=False)
    run_url = Column(String(512), nullable=True)

    status = Column(String(32), default=RunStatus.ANALYZING.value, nullable=False, index=True)
    conflict_reason = Column(Text, nullable=True)

    # නවතම AI විශ්ලේෂණය සහ Code Diff
    root_cause = Column(Text, nullable=True)
    suggested_fix = Column(Text, nullable=True)
    target_file = Column(String(512), nullable=True)
    old_code = Column(Text, nullable=True)
    new_code = Column(Text, nullable=True)
    filtered_log_snippet = Column(Text, nullable=True)

    # Pull Request විස්තර
    pr_url = Column(String(512), nullable=True)
    pr_number = Column(Integer, nullable=True)

    # සියලුම Re-analysis attempts වල මුළු Usage එකතුව
    latest_model_used = Column(String(100), nullable=True)
    attempt_count = Column(Integer, default=0, nullable=False)
    total_input_tokens = Column(Integer, default=0, nullable=False)
    total_output_tokens = Column(Integer, default=0, nullable=False)
    total_cost_usd = Column(Float, default=0.0, nullable=False)

    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    attempts = relationship("AnalysisAttempt", back_populates="workflow_run", cascade="all, delete-orphan")

    def recalculate_totals(self, db: Session):
        """ලැබී ඇති numeric attempts පමණක් එකතු කරයි; කිසිවක usage නැත්නම් None තබයි."""
        attempts = db.query(AnalysisAttempt).filter(AnalysisAttempt.workflow_run_id == self.id).all()
        self.attempt_count = len(attempts)

        known_in = [a.input_tokens for a in attempts if a.input_tokens is not None]
        known_out = [a.output_tokens for a in attempts if a.output_tokens is not None]
        known_costs = [a.estimated_cost_usd for a in attempts if a.estimated_cost_usd is not None]

        # totals = (
        #     db.query(
        #         func.count(AnalysisAttempt.id),
        #         func.coalesce(func.sum(AnalysisAttempt.input_tokens), 0),
        #         func.coalesce(func.sum(AnalysisAttempt.output_tokens), 0),
        #         func.coalesce(func.sum(AnalysisAttempt.estimated_cost_usd), 0.0),
        #     )
        #     .filter(AnalysisAttempt.workflow_run_id == self.id)
        #     .one()
        # )
        self.total_input_tokens = sum(known_in) if known_in else None
        self.total_output_tokens = sum(known_out) if known_out else None
        self.total_cost_usd = round(sum(known_costs), 6) if known_costs else None


class AnalysisAttempt(Base):
    """එක් Run එකක් සඳහා සිදු කරන සෑම AI විශ්ලේෂණයක්ම (Initial + Re-analyses) වෙන්ව ගබඩා කරයි."""
    __tablename__ = "analysis_attempts"

    id = Column(Integer, primary_key=True, index=True)
    workflow_run_id = Column(Integer, ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    attempt_number = Column(Integer, nullable=False)
    trigger_type = Column(String(32), default="INITIAL", nullable=False)  # INITIAL හෝ REANALYZE
    model_used = Column(String(100), nullable=True)
    input_tokens = Column(Integer,nullable=True)
    output_tokens = Column(Integer, default=0, nullable=False)
    cached_tokens = Column(Integer, nullable=True)
    estimated_cost_usd = Column(Float,nullable=True)
    usage_status = Column(String(20), default="unavailable", nullable=False)
    suggested_new_code = Column(Text, nullable=True)
    status = Column(String(32), default="SUCCESS", nullable=False)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    workflow_run = relationship("WorkflowRun", back_populates="attempts")


def purge_expired_snapshots(db: Session, retention_days: int = 30) -> int:
    """Data Retention: දින 30කට වඩා පැරණි code snapshots සහ logs මකා දමා cost metrics පමණක් ඉතිරි කරයි."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    old_runs = (
        db.query(WorkflowRun)
        .filter(WorkflowRun.created_at < cutoff)
        .filter((WorkflowRun.old_code.isnot(None)) | (WorkflowRun.new_code.isnot(None)))
        .all()
    )
    for run in old_runs:
        run.old_code = None
        run.new_code = None
        run.filtered_log_snippet = "[PURGED BY RETENTION POLICY]"
    db.commit()
    return len(old_runs)
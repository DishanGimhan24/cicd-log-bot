import hashlib
import hmac
import os
import traceback
from contextlib import asynccontextmanager

import httpx
from dotenv import load_dotenv
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai_analyzer import analyze_failure_log
from app.database import SessionLocal, get_db, init_db
from app.github_fixer import (
    close_github_pr_and_optional_branch,
    create_or_update_auto_fix_pr,
    fetch_github_pr_state,
    fetch_repo_source_files,
    is_file_path_allowed,
    merge_github_pr,
)
from app.log_parser import extract_relevant_logs
from app.models import (
    AnalysisAttempt,
    RunStatus,
    WebhookDelivery,
    WorkflowRun,
    prepare_code_for_storage,
    purge_expired_snapshots,
    redact_sensitive_data,
)
from app.notifier import send_notifications
from app.security import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    check_login_rate_limit,
    clear_login_attempts,
    create_session_tokens,
    record_failed_login,
    require_authenticated_user,
    require_csrf_protection,
    verify_admin_credentials,
)

load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="CI/CD AI Log Analyzer Bot", lifespan=lifespan)


def verify_github_signature(payload_body: bytes, signature_header: str | None) -> bool:
    """GitHub Webhook එක ඇත්තටම GitHub වෙතින්ම පැමිණි එකක්දැයි තහවුරු කරයි."""
    secret = os.getenv("GITHUB_WEBHOOK_SECRET")
    if not secret:
        return True  # Secret set කර නැත්නම් skip කරයි (Development සඳහා පමණි)
    if not signature_header:
        return False

    hash_object = hmac.new(secret.encode("utf-8"), msg=payload_body, digestmod=hashlib.sha256)
    expected_signature = "sha256=" + hash_object.hexdigest()
    return hmac.compare_digest(expected_signature, signature_header)


async def fetch_failed_job_logs(repo_full_name: str, run_id: int) -> str:
    """GitHub API හරහා fail වූ job එකේ raw logs ලබා ගනී."""
    token = os.getenv("GITHUB_TOKEN")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        # 1. Workflow run එකට අදාළ jobs ලැයිස්තුව ලබා ගැනීම
        jobs_url = f"https://api.github.com/repos/{repo_full_name}/actions/runs/{run_id}/jobs"
        jobs_resp = await client.get(jobs_url, headers=headers)
        jobs_resp.raise_for_status()
        jobs = jobs_resp.json().get("jobs", [])

        failed_logs = []
        for job in jobs:
            if job.get("conclusion") == "failure":
                job_id = job["id"]
                log_url = f"https://api.github.com/repos/{repo_full_name}/actions/jobs/{job_id}/logs"
                log_resp = await client.get(log_url, headers=headers)
                if log_resp.status_code == 200:
                    failed_logs.append(f"=== Job: {job['name']} ===\n{log_resp.text}")

        return "\n\n".join(failed_logs)


async def process_workflow_failure(workflow_run_db_id: int, trigger_type: str = "INITIAL", preferred_model: str | None = None,):
    """Background task: Logs සහ Source files ගෙන AI විශ්ලේෂණය කර Auto-Fix PR, DB Save සහ Email යවයි."""
    db = SessionLocal()
    try:
        run_record = db.query(WorkflowRun).filter(
            WorkflowRun.id == workflow_run_db_id).first()
        if not run_record:
            return

        is_reanalysis = trigger_type == "REANALYZE"
        previous_new_code = run_record.new_code

        raw_logs = await fetch_failed_job_logs(run_record.repo_name, run_record.run_id)
        if not raw_logs:
            # print(f"No failed job logs found for run {run_record.run_id}")
            run_record.status = RunStatus.FAILED.value
            run_record.root_cause = "No failed job logs found."
            db.commit()
            return
        
        filtered_logs = extract_relevant_logs(raw_logs)
        run_record.filtered_log_snippet = redact_sensitive_data(filtered_logs)[
            :10_000]
        db.commit()

         # Fail වූ නිශ්චිත commit SHA එකේ source files ලබා ගැනීම
        commit_ref = (
            run_record.commit_sha
            if run_record.commit_sha and run_record.commit_sha != "unknown"
            else run_record.branch
        )
        repo_files = await fetch_repo_source_files(run_record.repo_name, commit_ref)

        analysis, meta = analyze_failure_log(
            run_record.repo_name,
            run_record.workflow_name,
            filtered_logs,
            repo_files,
            preferred_model=preferred_model,
        )

        # කලින් තිබූ attempt තබාගෙන නව attempt එක වෙනම සුරැකීම
        attempt_row = AnalysisAttempt(
            workflow_run_id=run_record.id,
            attempt_number=run_record.attempt_count + 1,
            trigger_type=trigger_type,
            model_used=meta.model_used,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            estimated_cost_usd=meta.estimated_cost_usd,
            usage_status=meta.usage_status,
            suggested_new_code=prepare_code_for_storage(analysis.fixed_file_content),
            status="SUCCESS",
        )
        db.add(attempt_row)
        db.flush()

        # මුළු token සහ cost එකතුව ගණනය කිරීම
        run_record.recalculate_totals(db)
        run_record.latest_model_used = meta.model_used
        # run_record.root_cause = analysis.root_cause
        # run_record.suggested_fix = analysis.suggested_fix
        # run_record.target_file = (analysis.target_file or "").strip() or None

        pr_result = await create_or_update_auto_fix_pr(
            repo_name=run_record.repo_name,
            base_branch=run_record.branch,
            failed_commit_sha=run_record.commit_sha,
            run_id=run_record.run_id,
            analysis=analysis,
            is_reanalysis=is_reanalysis,
            expected_prev_new_code=previous_new_code,
        )

        if pr_result.get("conflict"):
            # පැරණි old_code / new_code overwrite නොකර conflict එක පෙන්වයි
            run_record.status = RunStatus.CONFLICT.value
            run_record.conflict_reason = pr_result.get("conflict_reason")
        else:
            run_record.conflict_reason = None
            run_record.root_cause = analysis.root_cause
            run_record.suggested_fix = analysis.suggested_fix
            run_record.target_file = (
                analysis.target_file or "").strip() or None

            if pr_result.get("status") == "PR_OPEN":
                run_record.pr_url = pr_result.get("pr_url")
                run_record.pr_number = pr_result.get("pr_number")
                run_record.old_code = prepare_code_for_storage(
                    pr_result.get("old_code"))
                run_record.new_code = prepare_code_for_storage(
                    pr_result.get("new_code"))
                run_record.status = RunStatus.PR_OPEN.value
            elif pr_result.get("status") == "NO_PR":
                run_record.status = RunStatus.NO_PR.value
            else:
                run_record.status = RunStatus.FAILED.value

        db.commit()

        await send_notifications(
            run_record.repo_name,
            run_record.workflow_name,
            run_record.branch,
            run_record.run_url or "",
            analysis,
            pr_url=run_record.pr_url,
        )

        # දින 30කට වඩා පැරණි code snapshots මකා දැමීම (Data Retention)
        purge_expired_snapshots(db, retention_days=30)

        print(
            f"Successfully analyzed, status={run_record.status} (PR: {run_record.pr_url}), "
            f"and emailed report for {run_record.repo_name} (Run #{run_record.run_id})"
        )

    except Exception as e:
        print(f"Error processing workflow failure: {e}")
        traceback.print_exc()
        run_record = db.query(WorkflowRun).filter(WorkflowRun.id == workflow_run_db_id).first()
        if run_record:
            run_record.status = RunStatus.FAILED.value
            db.commit()
    finally:
        db.close()


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.post("/webhook/github")
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    payload_bytes = await request.body()

    # 1. Webhook Signature එක පරීක්ෂා කිරීම
    if not verify_github_signature(payload_bytes, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature")

    data = await request.json()
    repo_name = data.get("repository", {}).get("full_name", "")
    workflow_run = data.get("workflow_run", {})
    run_id = workflow_run.get("id")

    # 2. Duplicate webhook deliveries හඳුනාගෙන නතර කිරීම
    if x_github_delivery:
        if db.query(WebhookDelivery).filter_by(delivery_id=x_github_delivery).first():
            return {"message": f"Duplicate delivery {x_github_delivery} ignored."}
        db.add(
            WebhookDelivery(
                delivery_id=x_github_delivery,
                event_type=x_github_event or "unknown",
                repo_name=repo_name,
                run_id=run_id,
            )
        )
        db.commit()

    # GitHub හි PR එක පිටතින් merge හෝ close කළ විට DB status එක සමමුහුර්ත කිරීම
    if x_github_event == "pull_request":
        pr_obj = data.get("pull_request", {})
        pr_num = pr_obj.get("number")
        pr_action = data.get("action")
        if pr_action == "closed" and pr_num:
            matched_run = db.query(WorkflowRun).filter_by(
                repo_name=repo_name,
                pr_number=pr_num,
            ).first()
            if matched_run:
                matched_run.status = (
                    RunStatus.MERGED.value
                    if pr_obj.get("merged")
                    else RunStatus.CLOSED.value
                )
                db.commit()
                return {
                    "message": f"Synced PR #{pr_num} status to {matched_run.status}"
                }
        return {"message": f"Ignored pull_request action: {pr_action}"}

    # 3. 'workflow_run' event එකක් පමණක් පරීක්ෂා කිරීම
    if x_github_event != "workflow_run":
        return {"message": f"Ignored event: {x_github_event}"}

    action = data.get("action")
    conclusion = workflow_run.get("conclusion")

    # AI විසින් සාදන 'ai-fix/' branch එකක run එකක් නම් නැවත loop වීම වැළැක්වීම
    branch = workflow_run.get("head_branch", "unknown")
    if branch.startswith("ai-fix/"):
        return {"message": "Ignored failure on AI fix branch to prevent loops."}

    if action == "completed" and conclusion == "failure":
        workflow_name = workflow_run.get("name", "Unknown Workflow")
        commit_sha = workflow_run.get("head_sha", "unknown")
        run_url = workflow_run.get("html_url", "")

        # 4. එකම (repo_name, run_id) සඳහා නැවත PR සෑදීම වැළැක්වීම
        existing_run = db.query(WorkflowRun).filter_by(repo_name=repo_name, run_id=run_id).first()
        if existing_run:
            return {"message": f"Run #{run_id} already recorded.", "db_run_id": existing_run.id}

        new_run = WorkflowRun(
            repo_name=repo_name,
            workflow_name=workflow_name,
            branch=branch,
            run_id=run_id,
            commit_sha=commit_sha,
            run_url=run_url,
            status=RunStatus.ANALYZING.value,
        )
        try:
            db.add(new_run)
            db.commit()
            db.refresh(new_run)
        except IntegrityError:
            db.rollback()
            return {"message": f"Duplicate run #{run_id} blocked."}

        # GitHub timeout (තත්පර 10) නොවීමට BackgroundTasks භාවිතා කරයි
        background_tasks.add_task(
            process_workflow_failure,
            new_run.id,
            "INITIAL",
        )
        return {"status": "Processing failure in background", "run_id": run_id, "db_run_id": new_run.id}

    return {"message": "Workflow did not fail, no action taken."}


class LoginRequest(BaseModel):
    username: str
    password: str


class MergeConfirmRequest(BaseModel):
    confirm_merge: bool
    expected_head_sha: str | None = None


class ClosePRRequest(BaseModel):
    confirm_close: bool
    delete_branch: bool = False
    confirm_delete_branch: bool = False


class ReanalyzeRequest(BaseModel):
    model_name: str


@app.post("/api/auth/login")
def admin_login(payload: LoginRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    check_login_rate_limit(client_ip)

    if not verify_admin_credentials(payload.username, payload.password):
        record_failed_login(client_ip)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    clear_login_attempts(client_ip)
    signed_session, csrf_token = create_session_tokens(payload.username)

    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=signed_session,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        secure=is_https,
        samesite="strict",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=False,
        secure=is_https,
        samesite="strict",
    )
    return {"status": "authenticated", "csrf_token": csrf_token}


@app.post("/api/auth/logout")
def admin_logout(response: Response, _user: dict = Depends(require_csrf_protection)):
    response.delete_cookie(SESSION_COOKIE_NAME)
    response.delete_cookie(CSRF_COOKIE_NAME)
    return {"status": "logged_out"}


# 1. GET /api/runs — Pagination, Filtering, Token/Cost Totals, සහ Model Usage Stats
@app.get("/api/runs")
def list_workflow_runs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: str | None = Query(default=None),
    repo: str | None = Query(default=None),
    db: Session = Depends(get_db),
    _user: dict = Depends(require_authenticated_user),
):
    query = db.query(WorkflowRun)
    if status:
        query = query.filter(WorkflowRun.status == status.upper())
    if repo:
        query = query.filter(WorkflowRun.repo_name.ilike(f"%{repo.strip()}%"))

    total_records = query.count()
    runs = (
        query.order_by(WorkflowRun.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    model_rows = (
        db.query(
            AnalysisAttempt.model_used,
            func.count(AnalysisAttempt.id),
            func.sum(AnalysisAttempt.input_tokens),
            func.sum(AnalysisAttempt.output_tokens),
            func.sum(AnalysisAttempt.estimated_cost_usd),
        )
        .group_by(AnalysisAttempt.model_used)
        .all()
    )

    model_stats = []
    grand_in, grand_out, grand_cost = 0, 0, 0.0
    has_any_usage = False

    for m_name, cnt, sum_in, sum_out, sum_cost in model_rows:
        if sum_in is not None or sum_out is not None:
            has_any_usage = True
            grand_in += int(sum_in or 0)
            grand_out += int(sum_out or 0)
        if sum_cost is not None:
            grand_cost += float(sum_cost)

        model_stats.append({
            "model": m_name or "unknown",
            "attempts": int(cnt),
            "input_tokens": int(sum_in) if sum_in is not None else "unavailable",
            "output_tokens": int(sum_out) if sum_out is not None else "unavailable",
            "estimated_cost_usd": round(float(sum_cost), 6) if sum_cost is not None else "unavailable",
        })

    items = []
    for r in runs:
        items.append({
            "id": r.id,
            "repo_name": r.repo_name,
            "workflow_name": r.workflow_name,
            "branch": r.branch,
            "run_id": r.run_id,
            "commit_sha": r.commit_sha,
            "status": r.status,
            "conflict_reason": r.conflict_reason,
            "root_cause": r.root_cause,
            "suggested_fix": r.suggested_fix,
            "target_file": r.target_file,
            "old_code": r.old_code,
            "new_code": r.new_code,
            "pr_url": r.pr_url,
            "pr_number": r.pr_number,
            "latest_model_used": r.latest_model_used,
            "attempt_count": r.attempt_count,
            "input_tokens": r.total_input_tokens if r.total_input_tokens is not None else "unavailable",
            "output_tokens": r.total_output_tokens if r.total_output_tokens is not None else "unavailable",
            "estimated_cost_usd": r.total_cost_usd if r.total_cost_usd is not None else "unavailable",
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })

    return {
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_records": total_records,
            "total_pages": (total_records + page_size - 1) // page_size,
        },
        "summary": {
            "total_input_tokens": grand_in if has_any_usage else "unavailable",
            "total_output_tokens": grand_out if has_any_usage else "unavailable",
            "total_estimated_cost_usd": round(grand_cost, 6) if has_any_usage else "unavailable",
            "model_usage": model_stats,
        },
        "runs": items,
    }


# 2. POST /api/runs/{id}/merge — පැහැදිලි තහවුරු කිරීමකින් පසු GitHub Merge
@app.post("/api/runs/{id}/merge")
async def merge_run_pr(
    id: int,
    payload: MergeConfirmRequest,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_csrf_protection),
):
    if not payload.confirm_merge:
        raise HTTPException(status_code=400, detail="Explicit confirmation (confirm_merge=true) is required.")

    run_record = db.query(WorkflowRun).filter(WorkflowRun.id == id).first()
    if not run_record:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if not run_record.pr_number:
        raise HTTPException(status_code=400, detail="No Pull Request associated with this run")
    if run_record.status == RunStatus.CONFLICT.value:
        raise HTTPException(status_code=409, detail=f"Cannot merge while in CONFLICT state: {run_record.conflict_reason}")

    merge_res = await merge_github_pr(
        repo_name=run_record.repo_name,
        pr_number=run_record.pr_number,
        expected_head_sha=payload.expected_head_sha,
    )
    if not merge_res.get("merged"):
        raise HTTPException(
            status_code=409,
            detail=f"GitHub did not confirm merge: {merge_res.get('error')}",
        )

    run_record.status = RunStatus.MERGED.value
    db.commit()
    return {"status": "MERGED", "pr_number": run_record.pr_number, "merge_sha": merge_res.get("sha")}


# 3. POST /api/runs/{id}/close — PR Close කිරීම සහ වෙනම තහවුරු කිරීමකින් Branch Delete කිරීම
@app.post("/api/runs/{id}/close")
async def close_run_pr(
    id: int,
    payload: ClosePRRequest,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_csrf_protection),
):
    if not payload.confirm_close:
        raise HTTPException(status_code=400, detail="Explicit confirmation (confirm_close=true) is required.")
    if payload.delete_branch and not payload.confirm_delete_branch:
        raise HTTPException(
            status_code=400,
            detail="Separate confirmation (confirm_delete_branch=true) is required to delete the ai-fix branch.",
        )

    run_record = db.query(WorkflowRun).filter(WorkflowRun.id == id).first()
    if not run_record:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if not run_record.pr_number:
        raise HTTPException(status_code=400, detail="No Pull Request associated with this run")

    close_res = await close_github_pr_and_optional_branch(
        repo_name=run_record.repo_name,
        pr_number=run_record.pr_number,
        run_id=run_record.run_id,
        delete_branch=payload.delete_branch,
    )
    if not close_res.get("closed"):
        raise HTTPException(status_code=502, detail=close_res.get("error", "Failed to close PR on GitHub"))

    run_record.status = RunStatus.CLOSED.value
    db.commit()

    return {
        "status": "CLOSED",
        "pr_number": run_record.pr_number,
        "branch_deleted": close_res.get("branch_deleted", False),
        "branch_delete_error": close_res.get("branch_delete_error"),
    }


# 4. POST /api/runs/{id}/reanalyze — Background Job ලෙස වෙනත් Model එකකින් නැවත විශ්ලේෂණය
@app.post("/api/runs/{id}/reanalyze")
async def reanalyze_run(
    id: int,
    payload: ReanalyzeRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_csrf_protection),
):
    run_record = db.query(WorkflowRun).filter(WorkflowRun.id == id).first()
    if not run_record:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if run_record.status == RunStatus.ANALYZING.value:
        raise HTTPException(status_code=409, detail="An analysis is already running for this record.")
    if run_record.target_file and not is_file_path_allowed(run_record.target_file):
        raise HTTPException(
            status_code=400,
            detail=f"Target file '{run_record.target_file}' is not permitted by path allowlist.",
        )

    run_record.status = RunStatus.ANALYZING.value
    run_record.conflict_reason = None
    db.commit()

    background_tasks.add_task(
        process_workflow_failure,
        run_record.id,
        "REANALYZE",
        payload.model_name.strip(),
    )
    return {
        "status": "ANALYZING",
        "message": f"Re-analysis started in background using model '{payload.model_name.strip()}'.",
    }


# 5. POST /api/runs/sync — External GitHub PR වෙනස්කම් සමමුහුර්ත කිරීම (Periodic Reconciliation)
@app.post("/api/runs/sync")
async def reconcile_open_prs(
    db: Session = Depends(get_db),
    _user: dict = Depends(require_csrf_protection),
):
    open_runs = db.query(WorkflowRun).filter(WorkflowRun.status == RunStatus.PR_OPEN.value).all()
    updated = 0
    for r in open_runs:
        if not r.pr_number:
            continue
        gh_state = await fetch_github_pr_state(r.repo_name, r.pr_number)
        if not gh_state:
            continue
        if gh_state["merged"]:
            r.status = RunStatus.MERGED.value
            updated += 1
        elif gh_state["state"] == "closed":
            r.status = RunStatus.CLOSED.value
            updated += 1
    db.commit()
    return {"checked": len(open_runs), "updated": updated}
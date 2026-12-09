import os
import hmac
import hashlib
import traceback
import httpx
from fastapi import FastAPI, Request, Header, HTTPException, BackgroundTasks
from dotenv import load_dotenv

from app.log_parser import extract_relevant_logs
from app.ai_analyzer import analyze_failure_log
from app.github_fixer import fetch_repo_source_files, create_auto_fix_pr
from app.notifier import send_notifications

load_dotenv()

app = FastAPI(title="CI/CD AI Log Analyzer Bot")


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


async def process_workflow_failure(repo_name: str, workflow_name: str, branch: str, run_id: int, run_url: str):
    """Background task: Logs සහ Source files ගෙන AI විශ්ලේෂණය කර Auto-Fix PR සහ Email යවයි."""
    try:
        raw_logs = await fetch_failed_job_logs(repo_name, run_id)
        if not raw_logs:
            print(f"No failed job logs found for run {run_id}")
            return

        filtered_logs = extract_relevant_logs(raw_logs)
        repo_files = await fetch_repo_source_files(repo_name, branch)

        analysis = analyze_failure_log(repo_name, workflow_name, filtered_logs, repo_files)
        pr_url = await create_auto_fix_pr(repo_name, branch, run_id, analysis)

        await send_notifications(repo_name, workflow_name, branch, run_url, analysis, pr_url=pr_url)
        print(f"Successfully analyzed, created PR ({pr_url}), and emailed report for {repo_name} (Run #{run_id})")

    except Exception as e:
        print(f"Error processing workflow failure: {e}")
        traceback.print_exc()


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.post("/webhook/github")
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
):
    payload_bytes = await request.body()

    # 1. Webhook Signature එක පරීක්ෂා කිරීම
    if not verify_github_signature(payload_bytes, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature")

    # 2. 'workflow_run' event එකක් පමණක් පරීක්ෂා කිරීම
    if x_github_event != "workflow_run":
        return {"message": f"Ignored event: {x_github_event}"}

    data = await request.json()
    action = data.get("action")
    workflow_run = data.get("workflow_run", {})
    conclusion = workflow_run.get("conclusion")

    # AI විසින් සාදන 'ai-fix/' branch එකක run එකක් නම් නැවත loop වීම වැළැක්වීම
    branch = workflow_run.get("head_branch", "unknown")
    if branch.startswith("ai-fix/"):
        return {"message": "Ignored failure on AI fix branch to prevent loops."}

    if action == "completed" and conclusion == "failure":
        repo_name = data["repository"]["full_name"]
        workflow_name = workflow_run.get("name", "Unknown Workflow")
        run_id = workflow_run["id"]
        run_url = workflow_run["html_url"]

        # GitHub timeout (තත්පර 10) නොවීමට BackgroundTasks භාවිතා කරයි
        background_tasks.add_task(
            process_workflow_failure,
            repo_name,
            workflow_name,
            branch,
            run_id,
            run_url,
        )
        return {"status": "Processing failure in background", "run_id": run_id}

    return {"message": "Workflow did not fail, no action taken."}
import os
import time
import asyncio
import smtplib
import html
from email.message import EmailMessage
import httpx
from app.ai_analyzer import LogAnalysisResult


def _send_email_sync(
    repo_name: str,
    workflow_name: str,
    branch: str,
    run_url: str,
    analysis: LogAnalysisResult,
    pr_url: str | None = None,
):
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))
    sender = os.getenv("SMTP_EMAIL")
    password = os.getenv("SMTP_APP_PASSWORD").replace(" ", "")
    receivers_raw = os.getenv("ALERT_RECEIVER_EMAIL")

    if not all([sender, password, receivers_raw]):
        raise ValueError("Missing SMTP_EMAIL, SMTP_APP_PASSWORD, or ALERT_RECEIVER_EMAIL in config")

    receivers = [email.strip() for email in receivers_raw.split(",") if email.strip()]

    msg = EmailMessage()
    msg["Subject"] = f"🚨 CI/CD Build Failed: {repo_name} ({branch})"
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)

    pr_plain_line = f"Auto-Fix PR: {pr_url}\n" if pr_url else ""
    plain_body = f"""CI/CD Workflow Failure Detected

Repository : {repo_name}
Workflow   : {workflow_name}
Branch     : {branch}
GitHub Run : {run_url}
{pr_plain_line}
🔍 ROOT CAUSE:
{analysis.root_cause}

🛠️ SUGGESTED FIX:
{analysis.suggested_fix}

💻 CODE PATCH / COMMAND:
{analysis.code_patch}
"""
    msg.set_content(plain_body)

    pr_button_html = ""
    if pr_url:
        pr_button_html = f"""
        <a href="{html.escape(pr_url)}" style="background-color: #16a34a; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 6px; font-weight: bold; margin-right: 10px; display: inline-block;">
          ✅ Review & Merge Auto-Fix PR
        </a>
        """

    html_body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; color: #1f2937; line-height: 1.6;">
        <div style="max-width: 650px; margin: auto; border: 1px solid #e5e7eb; border-radius: 8px; overflow: hidden;">
          <div style="background-color: #dc2626; color: #ffffff; padding: 16px 20px;">
            <h2 style="margin: 0; font-size: 18px;">🚨 CI/CD Build Failed: {html.escape(repo_name)}</h2>
          </div>
          <div style="padding: 20px;">
            <p style="margin-top: 0;">
              <strong>Workflow:</strong> {html.escape(workflow_name)}<br>
              <strong>Branch:</strong> <code>{html.escape(branch)}</code>
            </p>

            <h3 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 4px;">🔍 Root Cause</h3>
            <p>{html.escape(analysis.root_cause)}</p>

            <h3 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 4px;">🛠️ Suggested Fix</h3>
            <p style="white-space: pre-line;">{html.escape(analysis.suggested_fix)}</p>

            <h3 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 4px;">💻 Code Patch / Command</h3>
            <pre style="background-color: #111827; color: #f9fafb; padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 13px;"><code>{html.escape(analysis.code_patch)}</code></pre>

            <div style="margin-top: 24px;">
              {pr_button_html}
              <a href="{html.escape(run_url)}" style="background-color: #dc2626; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">
                View Failed Run on GitHub
              </a>
            </div>
          </div>
        </div>
      </body>
    </html>
    """
    msg.add_alternative(html_body, subtype="html")

    last_err = None
    for attempt in range(2):
        try:
            if smtp_port == 587:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
                    smtp.ehlo()
                    smtp.starttls()
                    smtp.ehlo()
                    smtp.login(sender, password)
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as smtp:
                    smtp.login(sender, password)
                    smtp.send_message(msg)
            return
        except Exception as e:
            last_err = e
            print(f"SMTP attempt {attempt + 1} failed: {e}")
            time.sleep(2)

    raise RuntimeError(f"Failed to send email after retries: {last_err}")


async def send_notifications(
    repo_name: str,
    workflow_name: str,
    branch: str,
    run_url: str,
    analysis: LogAnalysisResult,
    pr_url: str | None = None,
):
    await asyncio.to_thread(
        _send_email_sync,
        repo_name,
        workflow_name,
        branch,
        run_url,
        analysis,
        pr_url,
    )
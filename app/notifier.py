import os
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
):
    """SMTP හරහා HTML සහ Plain-Text Email පණිවිඩය යවයි."""
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))
    sender = os.getenv("SMTP_EMAIL")
    password = os.getenv("SMTP_APP_PASSWORD")
    receivers_raw = os.getenv("ALERT_RECEIVER_EMAIL")

    if not all([sender, password, receivers_raw]):
        return

    receivers = [email.strip() for email in receivers_raw.split(",") if email.strip()]

    msg = EmailMessage()
    msg["Subject"] = f"🚨 CI/CD Build Failed: {repo_name} ({branch})"
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)

    # 1. Plain-text fallback
    plain_body = f"""CI/CD Workflow Failure Detected

Repository : {repo_name}
Workflow   : {workflow_name}
Branch     : {branch}
GitHub Run : {run_url}

🔍 ROOT CAUSE:
{analysis.root_cause}

🛠️ SUGGESTED FIX:
{analysis.suggested_fix}

💻 CODE PATCH / COMMAND:
{analysis.code_patch}
"""
    msg.set_content(plain_body)

    # 2. Formatted HTML Email Body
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
              <a href="{html.escape(run_url)}" style="background-color: #dc2626; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 6px; font-weight: bold;">
                View Failed Run on GitHub
              </a>
            </div>
          </div>
        </div>
      </body>
    </html>
    """
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP_SSL(smtp_host, smtp_port) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)


async def send_notifications(
    repo_name: str,
    workflow_name: str,
    branch: str,
    run_url: str,
    analysis: LogAnalysisResult,
):
    slack_url = os.getenv("SLACK_WEBHOOK_URL")
    discord_url = os.getenv("DISCORD_WEBHOOK_URL")

    async with httpx.AsyncClient(timeout=15.0) as client:
        # 1. Slack Notification
        if slack_url:
            slack_payload = {
                "blocks": [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": f"🚨 CI/CD Build Failed: {repo_name}",
                        },
                    },
                    {
                        "type": "section",
                        "fields": [
                            {"type": "mrkdwn", "text": f"*Workflow:*\n{workflow_name}"},
                            {"type": "mrkdwn", "text": f"*Branch:*\n`{branch}`"},
                        ],
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"*🔍 Root Cause:*\n{analysis.root_cause}\n\n*🛠️ Suggested Fix:*\n{analysis.suggested_fix}",
                        },
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"*💻 Code Patch / Command:*\n```{analysis.code_patch}```",
                        },
                    },
                    {
                        "type": "actions",
                        "elements": [
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": "View Failed Run on GitHub"},
                                "url": run_url,
                                "style": "danger",
                            }
                        ],
                    },
                ]
            }
            await client.post(slack_url, json=slack_payload)

        # 2. Discord Notification
        if discord_url:
            discord_payload = {
                "embeds": [
                    {
                        "title": f"🚨 CI/CD Build Failed: {repo_name}",
                        "url": run_url,
                        "color": 15158332,
                        "fields": [
                            {"name": "Workflow", "value": workflow_name, "inline": True},
                            {"name": "Branch", "value": f"`{branch}`", "inline": True},
                            {"name": "🔍 Root Cause", "value": analysis.root_cause[:1024], "inline": False},
                            {"name": "🛠️ Suggested Fix", "value": analysis.suggested_fix[:1024], "inline": False},
                            {
                                "name": "💻 Code Patch",
                                "value": f"```\n{analysis.code_patch[:1000]}\n```",
                                "inline": False,
                            },
                        ],
                    }
                ]
            }
            await client.post(discord_url, json=discord_payload)

    # 3. Email Notification (Non-blocking thread එකකින් යවයි)
    await asyncio.to_thread(
        _send_email_sync,
        repo_name,
        workflow_name,
        branch,
        run_url,
        analysis,
    )
import os
import base64
import httpx
from app.ai_analyzer import LogAnalysisResult


def _github_headers() -> dict:
    token = os.getenv("GITHUB_TOKEN", "").strip().strip('"').strip("'")
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def fetch_repo_source_files(repo_name: str, branch: str) -> dict[str, str]:
    """AI එකට කේතය කියවා නිවැරදි කිරීමට repo එකේ code files ලබා ගනී."""
    headers = _github_headers()
    files_content = {}
    allowed_ext = (".py", ".js", ".ts", ".jsx", ".tsx", ".yml", ".yaml", ".json", ".java", ".go")

    async with httpx.AsyncClient(timeout=20.0) as client:
        tree_url = f"https://api.github.com/repos/{repo_name}/git/trees/{branch}?recursive=1"
        resp = await client.get(tree_url, headers=headers)
        if resp.status_code != 200:
            print(f"Warning: Could not fetch repo tree ({resp.status_code})")
            return files_content

        for item in resp.json().get("tree", []):
            path = item.get("path", "")
            if item.get("type") == "blob" and path.endswith(allowed_ext) and item.get("size", 0) < 50000:
                file_url = f"https://api.github.com/repos/{repo_name}/contents/{path}?ref={branch}"
                f_resp = await client.get(file_url, headers=headers)
                if f_resp.status_code == 200:
                    encoded = f_resp.json().get("content", "")
                    files_content[path] = base64.b64decode(encoded).decode("utf-8", errors="ignore")

    return files_content


async def create_auto_fix_pr(
    repo_name: str,
    base_branch: str,
    run_id: int,
    analysis: LogAnalysisResult,
) -> str | None:
    """AI සැකසූ fix එක නව branch එකකට commit කර Pull Request එකක් සාදයි."""
    target_file = analysis.target_file.strip()
    if not target_file or not analysis.fixed_file_content.strip():
        print("No target file edit suggested by AI; skipping PR creation.")
        return None

    headers = _github_headers()
    fix_branch = f"ai-fix/run-{run_id}"

    async with httpx.AsyncClient(timeout=20.0) as client:
        # 1. Base branch එකේ නවතම commit SHA එක ලබා ගැනීම
        ref_url = f"https://api.github.com/repos/{repo_name}/git/ref/heads/{base_branch}"
        ref_resp = await client.get(ref_url, headers=headers)
        if ref_resp.status_code != 200:
            print(f"Failed to get base branch ref: {ref_resp.text}")
            return None
        base_sha = ref_resp.json()["object"]["sha"]

        # 2. අලුත් branch එකක් සෑදීම
        create_ref_url = f"https://api.github.com/repos/{repo_name}/git/refs"
        branch_resp = await client.post(
            create_ref_url,
            headers=headers,
            json={"ref": f"refs/heads/{fix_branch}", "sha": base_sha},
        )
        if branch_resp.status_code not in (200, 201, 422):
            print(f"Failed to create fix branch: {branch_resp.text}")
            return None

        # 3. වෙනස් කරන file එකේ දැනට පවතින SHA එක ලබා ගැනීම
        file_url = f"https://api.github.com/repos/{repo_name}/contents/{target_file}?ref={fix_branch}"
        file_resp = await client.get(file_url, headers=headers)
        if file_resp.status_code != 200:
            print(f"Target file '{target_file}' not found in repo: {file_resp.text}")
            return None
        file_sha = file_resp.json()["sha"]

        # 4. නිවැරදි කළ code එක commit කිරීම
        encoded_content = base64.b64encode(analysis.fixed_file_content.encode("utf-8")).decode("utf-8")
        update_resp = await client.put(
            f"https://api.github.com/repos/{repo_name}/contents/{target_file}",
            headers=headers,
            json={
                "message": f"fix: AI auto-fix for workflow run #{run_id}",
                "content": encoded_content,
                "sha": file_sha,
                "branch": fix_branch,
            },
        )
        if update_resp.status_code not in (200, 201):
            print(f"Failed to commit fixed file: {update_resp.text}")
            return None

        # 5. Pull Request (PR) එකක් විවෘත කිරීම
        pr_url = f"https://api.github.com/repos/{repo_name}/pulls"
        pr_resp = await client.post(
            pr_url,
            headers=headers,
            json={
                "title": f"🤖 AI Auto-Fix: {analysis.root_cause[:60]}",
                "head": fix_branch,
                "base": base_branch,
                "body": (
                    f"### 🔍 Root Cause\n{analysis.root_cause}\n\n"
                    f"### 🛠️ Suggested Fix\n{analysis.suggested_fix}\n\n"
                    f"*Generated automatically by CI/CD AI Log Analyzer Bot for Run #{run_id}.*"
                ),
            },
        )
        if pr_resp.status_code in (200, 201):
            created_pr_url = pr_resp.json().get("html_url")
            print(f"Auto-fix Pull Request created: {created_pr_url}")
            return created_pr_url

        print(f"Failed to create Pull Request: {pr_resp.text}")
    return None
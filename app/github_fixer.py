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

ALLOWED_DEFAULT_EXTENSIONS = (".py", ".js", ".ts", ".jsx", ".tsx", ".yml", ".yaml", ".json", ".java", ".go")


def is_file_path_allowed(target_file: str) -> bool:
    """Path traversal (../) සහ .github/workflows වැනි අවදානම් files වළක්වන allowlist පරීක්ෂාව."""
    cleaned = (target_file or "").strip()
    if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
        return False
    if cleaned.startswith(".github/"):
        return False

    raw_allow = os.getenv("ALLOWED_FIX_PATHS", "").strip()
    allowed_exts = tuple(x.strip() for x in raw_allow.split(
        ",") if x.strip()) or ALLOWED_DEFAULT_EXTENSIONS
    return cleaned.endswith(allowed_exts)


async def merge_github_pr(repo_name: str, pr_number: int, expected_head_sha: str | None = None) -> dict:
    """
    GitHub Merge API අමතයි. Branch protection, status checks සහ repository policies
    GitHub මගින්ම enforce වන අතර, GitHub 200 OK දුන් විට පමණක් සාර්ථක ලෙස සලකයි.
    """
    headers = _github_headers()
    url = f"https://api.github.com/repos/{repo_name}/pulls/{pr_number}/merge"
    payload = {"merge_method": "squash"}
    if expected_head_sha:
        payload["sha"] = expected_head_sha

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.put(url, headers=headers, json=payload)
        if resp.status_code == 200 and resp.json().get("merged") is True:
            return {"merged": True, "sha": resp.json().get("sha"), "message": resp.json().get("message")}

        # 405 = Branch protection / checks failed, 409 = Merge conflict
        detail = resp.json().get(
            "message", resp.text) if resp.content else "Merge rejected by GitHub"
        return {"merged": False, "status_code": resp.status_code, "error": detail}


async def close_github_pr_and_optional_branch(
    repo_name: str,
    pr_number: int,
    run_id: int,
    delete_branch: bool = False,
) -> dict:
    """
    1. PR එක close කරයි.
    2. delete_branch=True නම්, එය bot විසින් සෑදූ 'ai-fix/run-{run_id}' branch එකම බව තහවුරු කර මකා දමයි.
    3. Branch deletion අසාර්ථක වුවහොත් PR close වීම ආපසු නොහරවා branch_delete_error වෙනම පෙන්වයි.
    """
    headers = _github_headers()
    expected_branch = f"ai-fix/run-{run_id}"
    pr_url = f"https://api.github.com/repos/{repo_name}/pulls/{pr_number}"

    async with httpx.AsyncClient(timeout=20.0) as client:
        # පළමුව PR එකේ head branch නම පරීක්ෂා කිරීම
        pr_info_resp = await client.get(pr_url, headers=headers)
        if pr_info_resp.status_code != 200:
            return {"closed": False, "error": f"Could not fetch PR #{pr_number}: {pr_info_resp.text}"}

        pr_data = pr_info_resp.json()
        actual_head_branch = pr_data.get("head", {}).get("ref", "")
        actual_head_repo = pr_data.get("head", {}).get(
            "repo", {}).get("full_name", "")

        # PR එක close කිරීම
        close_resp = await client.patch(pr_url, headers=headers, json={"state": "closed"})
        if close_resp.status_code != 200:
            return {"closed": False, "error": f"Failed to close PR #{pr_number}: {close_resp.text}"}

        result = {
            "closed": True,
            "branch_deleted": False,
            "branch_delete_error": None,
        }

        # පරිශීලකයා වෙනම තහවුරු කළ විට පමණක් branch එක මකා දැමීම
        if delete_branch:
            if actual_head_repo != repo_name or actual_head_branch != expected_branch:
                result["branch_delete_error"] = (
                    f"Safety check blocked deletion: branch '{actual_head_branch}' does not match "
                    f"expected bot branch '{expected_branch}'."
                )
                return result

            del_url = f"https://api.github.com/repos/{repo_name}/git/refs/heads/{expected_branch}"
            del_resp = await client.delete(del_url, headers=headers)
            if del_resp.status_code in (200, 204):
                result["branch_deleted"] = True
            else:
                result["branch_delete_error"] = f"PR closed, but branch deletion failed ({del_resp.status_code}): {del_resp.text}"

        return result


async def fetch_github_pr_state(repo_name: str, pr_number: int) -> dict | None:
    """GitHub හි PR එකේ වත්මන් state (open / merged / closed) පරීක්ෂා කරයි (Reconciliation සඳහා)."""
    headers = _github_headers()
    url = f"https://api.github.com/repos/{repo_name}/pulls/{pr_number}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return {
            "state": data.get("state"),
            "merged": bool(data.get("merged")),
            "head_sha": data.get("head", {}).get("sha"),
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


async def create_or_update_auto_fix_pr(
    repo_name: str,
    base_branch: str,
    failed_commit_sha: str,
    run_id: int,
    analysis: LogAnalysisResult,
    is_reanalysis: bool = False,
    expected_prev_new_code: str | None = None,
) -> dict:
    """
    1. Failed commit එකේ මුල් file content එක (old_code) සහ AI fix එක (new_code) සුරකී.
    2. PR එක සෑදූ පසු pr_url සහ pr_number ලබා දෙයි.
    3. Re-analysis එකකදී base branch හෝ PR branch වෙනස් වී ඇත්නම් overwrite නොකර conflict පෙන්වයි.
    """
    target_file = (analysis.target_file or "").strip()
    proposed_new_code = analysis.fixed_file_content or ""

    if not target_file or not analysis.fixed_file_content.strip():
        print("No target file edit suggested by AI; skipping PR creation.")
        return None

    headers = _github_headers()
    fix_branch = f"ai-fix/run-{run_id}"
    commit_ref = failed_commit_sha if failed_commit_sha and failed_commit_sha != "unknown" else base_branch

    async with httpx.AsyncClient(timeout=20.0) as client:
        # 1. AI වෙත ලබා දුන් failed commit එකේ මුල් file content එක (old_code) ලබා ගැනීම
        orig_file_resp = await client.get(
            f"https://api.github.com/repos/{repo_name}/contents/{target_file}?ref={commit_ref}",
            headers=headers,
        )
        if orig_file_resp.status_code != 200:
            return {
                "status": "FAILED",
                "conflict": False,
                "error": f"Target file '{target_file}' not found at commit {commit_ref}",
            }

        old_code = base64.b64decode(orig_file_resp.json().get("content", "")).decode("utf-8", errors="ignore")

        # 2. Base branch එකේ වත්මන් HEAD SHA එක පරීක්ෂා කිරී
        base_ref_resp = await client.get(
            f"https://api.github.com/repos/{repo_name}/git/ref/heads/{base_branch}",
            headers=headers,
        )
        if base_ref_resp.status_code != 200:
            return {"status": "FAILED", "conflict": False, "error": "Base branch not found"}

        current_base_sha = base_ref_resp.json()["object"]["sha"]

        # 3. PR branch (ai-fix/run-{run_id}) එක දැනටමත් තිබේදැයි පරීක්ෂා කිරීම
        fix_ref_resp = await client.get(
            f"https://api.github.com/repos/{repo_name}/git/ref/heads/{fix_branch}",
            headers=headers,
        )
        branch_exists = fix_ref_resp.status_code == 200

        # 4. Re-analysis Conflict Check: Failed commit එක හෝ PR branch එක වෙනස් වී ඇත්දැයි බැලීම
        if is_reanalysis or branch_exists:
            if (
                failed_commit_sha
                and failed_commit_sha != "unknown"
                and current_base_sha != failed_commit_sha
            ):
                return {
                    "status": "CONFLICT",
                    "conflict": True,
                    "conflict_reason": (
                        f"Base branch '{base_branch}' has moved from failed commit "
                        f"{failed_commit_sha[:7]} to {current_base_sha[:7]}. Silent overwrite aborted."
                    ),
                    "old_code": old_code,
                    "new_code": proposed_new_code,
                }

            if branch_exists:
                branch_file_resp = await client.get(
                    f"https://api.github.com/repos/{repo_name}/contents/{target_file}?ref={fix_branch}",
                    headers=headers,
                )
                if branch_file_resp.status_code == 200:
                    current_pr_branch_code = base64.b64decode(
                        branch_file_resp.json().get("content", "")
                    ).decode("utf-8", errors="ignore")

                    if (
                        expected_prev_new_code is not None
                        and current_pr_branch_code != expected_prev_new_code
                    ):
                        return {
                            "status": "CONFLICT",
                            "conflict": True,
                            "conflict_reason": (
                                f"PR branch '{fix_branch}' was modified after the previous AI fix. "
                                "Silent overwrite aborted."
                            ),
                            "old_code": old_code,
                            "new_code": proposed_new_code,
                        }
       
        # 5. Branch එක නොමැති නම් failed_commit_sha මත පදනම්ව අලුත් branch එක සෑදීම
        if not branch_exists:
            create_ref_resp = await client.post(
                f"https://api.github.com/repos/{repo_name}/git/refs",
                headers=headers,
                json={
                    "ref": f"refs/heads/{fix_branch}",
                    "sha": failed_commit_sha or current_base_sha,
                },
            )
            if create_ref_resp.status_code not in (200, 201):
                return {
                    "status": "FAILED",
                    "conflict": False,
                    "error": create_ref_resp.text,
                }

            # 6. Fix branch එකේ file SHA එක ගෙන new_code commit කිරීම
        target_file_resp = await client.get(
            f"https://api.github.com/repos/{repo_name}/contents/{target_file}?ref={fix_branch}",
            headers=headers,
        )
        if target_file_resp.status_code != 200:
            return {"status": "FAILED", "conflict": False, "error": "Cannot read target file on fix branch"}

        file_sha = target_file_resp.json()["sha"]
        encoded_content = base64.b64encode(proposed_new_code.encode("utf-8")).decode("utf-8")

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
            return {"status": "FAILED", "conflict": False, "error": update_resp.text}

        # 6. Fix branch එකේ file SHA එක ගෙන new_code commit කිරීම
        target_file_resp = await client.get(
            f"https://api.github.com/repos/{repo_name}/contents/{target_file}?ref={fix_branch}",
            headers=headers,
        )
        if target_file_resp.status_code != 200:
            return {
                "status": "FAILED",
                "conflict": False,
                "error": "Cannot read target file on fix branch",
            }

        file_sha = target_file_resp.json()["sha"]
        encoded_content = base64.b64encode(proposed_new_code.encode("utf-8")).decode(
            "utf-8"
        )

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
            return {"status": "FAILED", "conflict": False, "error": update_resp.text}

        # 7. PR එකක් දැනටමත් විවෘතව ඇත්නම් එහි pr_url සහ pr_number ගැනීම
        owner = repo_name.split("/")[0]
        existing_prs = await client.get(
            f"https://api.github.com/repos/{repo_name}/pulls?head={owner}:{fix_branch}&state=open",
            headers=headers,
        )
        if existing_prs.status_code == 200 and existing_prs.json():
            pr_data = existing_prs.json()[0]
            return {
                "status": "PR_OPEN",
                "conflict": False,
                "pr_url": pr_data.get("html_url"),
                "pr_number": pr_data.get("number"),
                "old_code": old_code,
                "new_code": proposed_new_code,
            }

        # 8. අලුත් PR එකක් සාදා response එකෙන් pr_url සහ pr_number සටහන් කිරීම
        pr_resp = await client.post(
            f"https://api.github.com/repos/{repo_name}/pulls",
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
            pr_data = pr_resp.json()
            return {
                "status": "PR_OPEN",
                "conflict": False,
                "pr_url": pr_data.get("html_url"),
                "pr_number": pr_data.get("number"),
                "old_code": old_code,
                "new_code": proposed_new_code,
            }

        return {"status": "FAILED", "conflict": False, "error": pr_resp.text}
import os
import time
from google import genai
from google.genai import types
from pydantic import BaseModel


class LogAnalysisResult(BaseModel):
    root_cause: str
    suggested_fix: str
    code_patch: str
    target_file: str
    fixed_file_content: str


EXCLUDED_KEYWORDS = ("embedding", "imagen", "veo", "tts", "audio", "robotics", "computer-use", "image")


def get_cheapest_suitable_models(client: genai.Client) -> list[str]:
    """Fetches active Gemini models and ranks them from lowest cost to highest capability."""
    preferred_override = os.getenv("GEMINI_MODEL")
    flash_lite_models = []
    flash_models = []
    pro_models = []
    other_models = []

    try:
        for model in client.models.list():
            name = (model.name or "").replace("models/", "")
            actions = model.supported_actions or []

            if "gemini" not in name.lower():
                continue
            if "generateContent" not in actions:
                continue
            if any(bad in name.lower() for bad in EXCLUDED_KEYWORDS):
                continue

            lower_name = name.lower()
            if "flash-lite" in lower_name:
                flash_lite_models.append(name)
            elif "flash" in lower_name:
                flash_models.append(name)
            elif "pro" in lower_name:
                pro_models.append(name)
            else:
                other_models.append(name)
    except Exception as e:
        print(f"Warning: Could not list models dynamically ({e}), using defaults.")

    # Cheapest tier first: flash-lite -> flash -> pro
    ranked = (
        sorted(flash_lite_models)
        + sorted(flash_models)
        + sorted(pro_models)
        + sorted(other_models)
    )

    if preferred_override:
        ranked = [preferred_override] + [m for m in ranked if m != preferred_override]

    if not ranked:
        ranked = [
            "gemini-3.1-flash-lite",
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
        ]

    return list(dict.fromkeys(ranked))


def analyze_failure_log(repo_name: str, workflow_name: str, filtered_log: str,repo_files: dict[str, str] | None = None) -> LogAnalysisResult:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set in environment variables.")

    client = genai.Client(api_key=api_key)
    models_to_try = get_cheapest_suitable_models(client)
    print(f"Models ordered by lowest cost: {models_to_try}")

    if repo_files:
        files_context = "\n\n".join(
            f"--- FILE: {path} ---\n{content}" for path, content in repo_files.items()
        )
    else:
        files_context = "No source files provided."

    prompt = f"""
    You are an expert DevOps and Senior Software Engineer.
    A GitHub Actions CI/CD workflow failed. Analyze the filtered build log and repository files below.

    Provide:
    1. root_cause: Clear explanation of why the build/test failed.
    2. suggested_fix: Step-by-step instructions to resolve the issue.
    3. code_patch: Short snippet showing the exact fix.
    4. target_file: The exact relative path of the file that needs to be modified (e.g., "calculator.py"). Leave empty "" if no file edit can fix it.
    5. fixed_file_content: The COMPLETE updated content of target_file with the bug fixed (do not truncate or use placeholders). Leave empty "" if target_file is empty.

    Repository: {repo_name}
    Workflow: {workflow_name}

    --- FILTERED LOGS ---
    {filtered_log}

    --- REPOSITORY FILES ---
    {files_context}
    """

    cycle = 0
    # Keep trying continuously until an available model succeeds
    while True:
        cycle += 1
        invalid_models = []

        for model_name in models_to_try:
            try:
                print(f"[Cycle {cycle}] Trying model: {model_name}...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=LogAnalysisResult,
                        temperature=0.1,
                    ),
                )
                print(f"Success using model: {model_name}")
                return LogAnalysisResult.model_validate_json(response.text)

            except Exception as e:
                err_str = str(e)
                # Remove models that do not exist or are restricted (404 / 403) so we don't retry them
                if "404" in err_str or "NOT_FOUND" in err_str or "403" in err_str:
                    print(f"Model {model_name} unavailable for this key, removing from list.")
                    invalid_models.append(model_name)
                else:
                    # 503 (high demand) or 429 (rate limit): move immediately to the next model
                    print(f"Model {model_name} busy ({err_str[:80]}...), trying next model...")
                    time.sleep(1)

        # Clean out any permanently invalid models before the next cycle
        models_to_try = [m for m in models_to_try if m not in invalid_models]
        if not models_to_try:
            models_to_try = get_cheapest_suitable_models(client)

        wait_seconds = min(5 * cycle, 30)
        print(f"All models currently busy. Waiting {wait_seconds}s before retrying...")
        time.sleep(wait_seconds)
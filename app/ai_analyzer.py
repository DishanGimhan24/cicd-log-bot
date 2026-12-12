import os
import time
from google import genai
from google.genai import types
from pydantic import BaseModel
import json

class LogAnalysisResult(BaseModel):
    root_cause: str
    suggested_fix: str
    code_patch: str
    target_file: str
    fixed_file_content: str


class AnalysisMetadata(BaseModel):
    model_used: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    estimated_cost_usd: float | None = None
    usage_status: str = "unavailable"


EXCLUDED_KEYWORDS = (
    "embedding",
    "imagen",
    "veo",
    "tts",
    "audio",
    "robotics",
    "computer-use",
    "image",
)

# Official Gemini Developer API Standard Paid-Tier Rates (USD per 1M text tokens, Dec 2026)
# Note: Free Tier usage is $0.00 within rate limits; output includes thinking tokens.
DEFAULT_MODEL_PRICING_PER_1M = {
    # Flash-Lite models (Free tier available)
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50, "cached_input": 0.025},
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50, "cached_input": 0.03},
    "gemini-2.5-flash-lite": {
        "input": 0.10,
        "output": 0.40,
        "cached_input": 0.01,
    },  # Legacy 2.5 projects only
    # Flash models (Free tier available; introductory rates valid through Dec 31, 2026)
    "gemini-3.8-flash": {"input": 0.75, "output": 3.75, "cached_input": 0.075},
    "gemini-3.6-flash": {"input": 0.75, "output": 3.75, "cached_input": 0.075},
    # Gemini 4 & Pro models (for complex multi-file re-analysis)
    "gemini-4-hydrogen": {
        "input": 1.50,
        "output": 7.50,
        "cached_input": 0.075,
    },  # Free tier available
    "gemini-3.1-pro-preview": {
        "input": 2.00,
        "output": 12.00,
        "cached_input": 0.20,
    },  # Up to 200K prompt tokens
    "gemini-4-neon": {"input": 3.00, "output": 15.00, "cached_input": 0.15},
    "gemini-4-carbon": {"input": 4.00, "output": 20.00, "cached_input": 0.20},
    "gemini-4-argon": {
        "input": 4.00,
        "output": 20.00,
        "cached_input": 0.20,
    },  # Routes to gemini-4-carbon
}


def _load_pricing_table() -> dict:
    """Config Vars හරහා (GEMINI_PRICING_JSON) යාවත්කාලීන මිල ගණන් දී ඇත්නම් ඒවා භාවිතා කරයි."""
    raw_override = os.getenv("GEMINI_PRICING_JSON", "").strip()
    if raw_override:
        try:
            return json.loads(raw_override)
        except json.JSONDecodeError:
            print(
                "Warning: Invalid GEMINI_PRICING_JSON; falling back to default pricing table."
            )
    return DEFAULT_MODEL_PRICING_PER_1M


def calculate_cost_usd(
    model_name: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_tokens: int | None = None,
) -> float | None:
    """
    Token categories (input, cached_input, output) අනුව ඇස්තමේන්තුගත වියදම ගණනය කරයි.
    Token counts හෝ අදාළ model pricing නොමැති නම් 0 වෙනුවට None return කරයි.
    """
    if not model_name or input_tokens is None or output_tokens is None:
        return None

    pricing_table = _load_pricing_table()
    matched_rates = None
    lower_name = model_name.lower()

    for key, rates in pricing_table.items():
        if key.lower() in lower_name:
            matched_rates = rates
            break

    # Model එකට නිශ්චිත pricing නොමැති නම් අනුමාන නොකර None (unavailable) ලබා දෙයි
    if not matched_rates:
        return None

    cached = cached_tokens or 0
    billable_input = max(0, input_tokens - cached)
    cached_rate = matched_rates.get("cached_input", matched_rates["input"])

    cost = (
        (billable_input / 1_000_000) * matched_rates["input"]
        + (cached / 1_000_000) * cached_rate
        + (output_tokens / 1_000_000) * matched_rates["output"]
    )
    return round(cost, 6)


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


def analyze_failure_log(
    repo_name: str,
    workflow_name: str,
    filtered_log: str,
    repo_files: dict[str, str] | None = None,
    preferred_model: str | None = None,
) -> tuple[LogAnalysisResult, AnalysisMetadata]:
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
                # Response එකෙන් model ID සහ usage_metadata නිවැරදිව ලබා ගැනීම
                actual_model = getattr(response, "model_version", None) or model_name
                usage = getattr(response, "usage_metadata", None)

                raw_in = getattr(usage, "prompt_token_count", None) if usage else None
                raw_out = (
                    getattr(usage, "candidates_token_count", None) if usage else None
                )
                raw_thoughts = (
                    getattr(usage, "thoughts_token_count", None) if usage else None
                )
                raw_cached = (
                    getattr(usage, "cached_content_token_count", None)
                    if usage
                    else None
                )

                if raw_in is not None and raw_out is not None:
                    input_tokens = int(raw_in)
                    output_tokens = int(raw_out) + int(raw_thoughts or 0)
                    cached_tokens = int(raw_cached) if raw_cached is not None else None
                    usage_status = "available"
                else:
                    # usage_metadata නොමැති නම් 0 ලෙස උපකල්පනය නොකර unavailable (None) ලෙස තබයි
                    input_tokens = None
                    output_tokens = None
                    cached_tokens = None
                    usage_status = "unavailable"

                estimated_cost = calculate_cost_usd(
                    actual_model, input_tokens, output_tokens, cached_tokens
                )

                result = LogAnalysisResult.model_validate_json(response.text)
                metadata = AnalysisMetadata(
                    model_used=actual_model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_tokens=cached_tokens,
                    estimated_cost_usd=estimated_cost,
                    usage_status=usage_status,
                )
                return result, metadata

            except Exception as e:
                err_str = str(e)
                # Remove models that do not exist or are restricted (404 / 403) so we don't retry them
                if "404" in err_str or "NOT_FOUND" in err_str or "403" in err_str:
                    print(
                        f"Model {model_name} unavailable for this key, removing from list."
                    )
                    invalid_models.append(model_name)
                else:
                    # 503 (high demand) or 429 (rate limit): move immediately to the next model
                    print(
                        f"Model {model_name} busy ({err_str[:80]}...), trying next model..."
                    )
                    time.sleep(1)

        # Clean out any permanently invalid models before the next cycle
        models_to_try = [m for m in models_to_try if m not in invalid_models]
        if not models_to_try:
            models_to_try = get_cheapest_suitable_models(client)

        wait_seconds = min(5 * cycle, 30)
        print(f"All models currently busy. Waiting {wait_seconds}s before retrying...")
        time.sleep(wait_seconds)

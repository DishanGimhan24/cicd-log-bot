import re

def extract_relevant_logs(raw_log: str, max_lines: int = 120) -> str:
    """
    Raw CI/CD log එකෙන් වැදගත් error lines සහ ඒ අවට context එක පමණක් වෙන් කරගනී.
    """
    lines = raw_log.splitlines()
    if not lines:
        return "No logs available."

    # දෝෂ හඳුනාගැනීමට භාවිතා කරන Regex patterns
    error_patterns = re.compile(
        r"(error|exception|failed|fatal|traceback|npm err!|exit code [1-9]|syntaxerror|typeerror|modulenotfounderror)",
        re.IGNORECASE,
    )

    matched_indices = set()
    for idx, line in enumerate(lines):
        if error_patterns.search(line):
            # Error line එකට පෙර පේළි 5ක් සහ පසු පේළි 10ක් context එක ලෙස ගනී
            start = max(0, idx - 5)
            end = min(len(lines), idx + 11)
            for i in range(start, end):
                matched_indices.add(i)

    # Error keywords හමු නොවුණහොත් log එකේ අවසාන පේළි 100 ලබා ගනී (බොහෝ විට error එක ඇත්තේ අගටයි)
    if not matched_indices:
        selected_lines = lines[-100:]
    else:
        sorted_indices = sorted(matched_indices)[-max_lines:]
        selected_lines = [lines[i] for i in sorted_indices]

    # GitHub Actions timestamps ඉවත් කර log එක පිරිසිදු කිරීම
    cleaned_lines = [
        re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z\s*", "", line)
        for line in selected_lines
    ]

    return "\n".join(cleaned_lines)
#!/usr/bin/env python3
"""
iOS Test Reporter — Custom GitHub Action

Combines mikepenz-style annotations with EnricoMi-style PR comments, plus:
- Flaky test detection (uses fastlane retry data from JUnit XML)
- Crash classification with xcresult call stack enrichment
- Test grouping by class
- Slow test highlighting
- Delta comparison vs base branch
"""

import json
import gzip
import base64
import re
import os
import sys
import subprocess
import xml.etree.ElementTree as ET
import urllib.request
import urllib.error
import urllib.parse
from dataclasses import dataclass
from typing import Optional

# ── Config ────────────────────────────────────────────────────────────────

JUNIT_PATH = os.environ.get("INPUT_JUNIT_PATH", "")
XCRESULT_PATH = os.environ.get("INPUT_XCRESULT_PATH", "")
TOKEN = os.environ.get("INPUT_GITHUB_TOKEN", "")
CHECK_NAME = os.environ.get("INPUT_CHECK_NAME", "iOS Test Results")
SLOW_THRESHOLD = float(os.environ.get("INPUT_SLOW_TEST_THRESHOLD_SECONDS", "5.0"))
MAX_SLOW = int(os.environ.get("INPUT_MAX_SLOW_TESTS", "10"))

REPO = os.environ.get("GITHUB_REPOSITORY", "")
HEAD_SHA = os.environ.get("GITHUB_SHA", "")
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "")
EVENT_PATH = os.environ.get("GITHUB_EVENT_PATH", "")
SERVER_URL = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com")
WORKSPACE = os.environ.get("GITHUB_WORKSPACE", "")

DIGEST_MARKER = "[ios-test-results]:data:application/gzip;base64,"
PR_COMMENT_MARKER = "<!-- ios-test-reporter -->"


# ── Data models ───────────────────────────────────────────────────────────

@dataclass
class Attempt:
    failure_message: Optional[str]
    failure_text: Optional[str]
    duration: float

    @property
    def is_crash(self) -> bool:
        if not self.failure_message:
            return False
        msg = self.failure_message.lower()
        return "crashed with signal" in msg or "test process crashed" in msg


@dataclass
class TestResult:
    classname: str
    name: str
    filepath: Optional[str]
    line: Optional[int]
    attempts: list
    crash_stack: Optional[str] = None

    @property
    def class_short(self) -> str:
        return self.classname.rsplit(".", 1)[-1]

    @property
    def display_name(self) -> str:
        return f"{self.class_short}.{self.name}"

    @property
    def is_crash(self) -> bool:
        return any(a.is_crash for a in self.attempts if a.failure_message)

    @property
    def is_flaky(self) -> bool:
        failures = [a for a in self.attempts if a.failure_message]
        return bool(failures) and len(failures) < len(self.attempts)

    @property
    def is_broken(self) -> bool:
        return (
            all(a.failure_message for a in self.attempts)
            and bool(self.attempts)
            and not self.is_crash
        )

    @property
    def passed(self) -> bool:
        return all(a.failure_message is None for a in self.attempts)

    @property
    def best_failure(self) -> Optional[Attempt]:
        return next((a for a in self.attempts if a.failure_message), None)

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def failure_count(self) -> int:
        return sum(1 for a in self.attempts if a.failure_message)

    @property
    def total_duration(self) -> float:
        return sum(a.duration for a in self.attempts)


# ── JUnit XML parsing ──────────────────────────────────────────────────────

def extract_file_line(text: str) -> tuple:
    """
    Extract file path and line number from xcresultparser failure text.
    xcresultparser appends '(absolute/path/to/File.swift:N)' at end of text.
    Returns (relative_path, line) or (None, None).
    """
    if not text:
        return None, None
    match = re.search(r'\(([^)\s]+\.swift):(\d+)\)[^)]*$', text.strip())
    if not match:
        return None, None
    abs_path = match.group(1)
    line_num = int(match.group(2))
    # Make relative to workspace root
    workspace = WORKSPACE.rstrip("/") + "/"
    if workspace != "/" and abs_path.startswith(workspace):
        return abs_path[len(workspace):], line_num
    # Fallback: strip absolute prefix, keep from first known source directory
    parts = abs_path.lstrip("/").split("/")
    for i, part in enumerate(parts):
        if part in ("Sources", "Tests", "Modules", "UnitTests", "UITests"):
            return "/".join(parts[i:]), line_num
    return abs_path.lstrip("/"), line_num

def parse_junit(path: str) -> list:
    """
    Parse JUnit XML preserving ALL retry attempts per test.
    xcresultparser emits one <testcase> per test per retry attempt,
    which is what we need for flakiness detection.
    """
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        print(f"::warning::JUnit XML not found or empty: {path}")
        return []

    try:
        tree = ET.parse(path)
    except ET.ParseError as e:
        print(f"::error::Failed to parse JUnit XML: {e}")
        return []

    root = tree.getroot()

    # Group all attempts by (classname, name)
    groups: dict = {}  # key -> list[Attempt]
    meta: dict = {}    # key -> (filepath, line)

    for testcase in root.findall(".//testcase"):
        classname = testcase.get("classname", "")
        name = testcase.get("name", "")
        key = (classname, name)

        # File path: prefer explicit file attr, fall back to classname-derived path
        filepath = testcase.get("file") or None
        try:
            line = int(testcase.get("line", "0") or "0") or None
        except (ValueError, TypeError):
            line = None

        if key not in meta:
            meta[key] = (filepath, line)

        duration = float(testcase.get("time", "0") or "0")
        failure = testcase.find("failure")

        if failure is not None:
            raw_msg = failure.get("message", "") or ""
            raw_text = (failure.text or "").strip()

            # xcresultparser puts "Uncategorized: ClassName.testName" in message.
            # Extract the real reason from the text content instead.
            if raw_msg.startswith("Uncategorized:") or not raw_msg:
                if raw_text:
                    short = re.sub(
                        r"\s*\([^)]+\.swift:\d+\)\s*\.?\s*$", "", raw_text
                    ).strip()
                    msg = (short or raw_text)[:300]
                else:
                    msg = raw_msg
            else:
                msg = raw_msg

            # Try to extract file:line from failure text (xcresultparser embeds it)
            # and upgrade the meta entry if we didn't already have a precise location
            _, cur_line = meta[key]
            if not cur_line:
                extracted_path, extracted_line = extract_file_line(raw_text)
                if extracted_path:
                    meta[key] = (extracted_path, extracted_line)

            attempt = Attempt(
                failure_message=msg,
                failure_text=raw_text if raw_text else None,
                duration=duration,
            )
        else:
            attempt = Attempt(failure_message=None, failure_text=None, duration=duration)

        if key not in groups:
            groups[key] = []
        groups[key].append(attempt)

    results = []
    for (classname, name), attempts in groups.items():
        filepath, line = meta[(classname, name)]
        results.append(
            TestResult(
                classname=classname,
                name=name,
                filepath=filepath,
                line=line,
                attempts=attempts,
            )
        )

    return results


# ── xcresult crash enrichment ──────────────────────────────────────────────

def _xcresult_value(obj, key: str) -> Optional[str]:
    """Extract _value from xcresulttool JSON typed objects."""
    val = obj.get(key, {})
    if isinstance(val, dict):
        return val.get("_value")
    return val


def _xcresult_list(obj, key: str) -> list:
    """Extract list from xcresulttool JSON (handles both list and {_values:[...]} formats)."""
    val = obj.get(key, [])
    if isinstance(val, dict):
        return val.get("_values", [])
    return val if isinstance(val, list) else []


def load_xcresult_crash_stacks(xcresult_path: str) -> dict:
    """
    Run xcresulttool and extract crash call stacks from the xcresult bundle.
    Returns dict mapping normalized test name -> formatted call stack string.
    """
    if not xcresult_path or not os.path.exists(xcresult_path):
        return {}

    def run_xcresulttool(*extra_args):
        return subprocess.run(
            ["xcrun", "xcresulttool", "get", "--path", xcresult_path, "--format", "json"] + list(extra_args),
            capture_output=True,
            text=True,
            timeout=60,
        )

    try:
        result = run_xcresulttool()
        if result.returncode != 0:
            # Xcode 16+ may require --legacy
            result = run_xcresulttool("--legacy")
        if result.returncode != 0:
            print(f"::warning::xcresulttool failed: {result.stderr[:200]}")
            return {}
        data = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError) as e:
        print(f"::warning::Could not load xcresult: {e}")
        return {}

    # Navigate to issues.testFailureSummaries
    issues = data.get("issues", {})
    summaries = _xcresult_list(issues, "testFailureSummaries")

    crash_stacks: dict = {}

    for summary in summaries:
        issue_type = _xcresult_value(summary, "issueType") or ""
        if "uncaught" not in issue_type.lower() and "crash" not in issue_type.lower():
            continue

        test_case_name = _xcresult_value(summary, "testCaseName") or ""
        # xcresult format: "ClassName.testMethodName()" → normalize to "ClassName.testMethodName"
        test_key = test_case_name.rstrip("()")

        source_ctx = summary.get("sourceCodeContext", {})
        frames = _xcresult_list(source_ctx, "callStack")
        if not frames:
            continue

        lines = []
        for i, frame in enumerate(frames[:30]):
            addr = _xcresult_value(frame, "addressString") or "0x?"
            sym_info = frame.get("symbolInfo", {})
            symbol = _xcresult_value(sym_info, "symbolName") or "???"
            image = _xcresult_value(sym_info, "imageName") or "???"
            loc = sym_info.get("location", {})
            file_path = _xcresult_value(loc, "filePath") or ""
            line_num = _xcresult_value(loc, "lineNumber") or ""

            loc_str = f"  {file_path}:{line_num}" if file_path and line_num else ""
            lines.append(f"  {i:<3} {image:<28} {addr}  {symbol}{loc_str}")

        if lines:
            crash_stacks[test_key] = "\n".join(lines)

    return crash_stacks


def enrich_crashes(results: list, xcresult_path: str) -> None:
    """Attach crash call stacks from xcresult to crashed TestResult objects."""
    crash_stacks = load_xcresult_crash_stacks(xcresult_path)
    if not crash_stacks:
        return

    for r in results:
        if not r.is_crash:
            continue
        # Try multiple candidate keys to match xcresult test names
        candidates = [
            f"{r.class_short}.{r.name}",
            f"{r.classname}.{r.name}",
            r.name,
        ]
        for candidate in candidates:
            if candidate in crash_stacks:
                r.crash_stack = crash_stacks[candidate]
                break


# ── Stats ──────────────────────────────────────────────────────────────────

def compute_stats(results: list) -> dict:
    crashed = [r for r in results if r.is_crash]
    broken = [r for r in results if r.is_broken]
    flaky = [r for r in results if r.is_flaky and not r.is_crash]
    passed = [r for r in results if r.passed]
    return {
        "total": len(results),
        "passed": len(passed),
        "failed": len(broken),
        "crashed": len(crashed),
        "flaky": len(flaky),
        "skipped": 0,
        "duration": round(sum(r.total_duration for r in results), 1),
    }


# ── Delta / digest ─────────────────────────────────────────────────────────

def serialize_digest(stats: dict) -> str:
    payload = {k: v for k, v in stats.items() if k != "duration"}
    compressed = gzip.compress(json.dumps(payload).encode("utf-8"), compresslevel=9)
    return base64.encodebytes(compressed).decode("utf-8").replace("\n", "")


def deserialize_digest(digest: str) -> dict:
    return json.loads(gzip.decompress(base64.decodebytes(digest.encode("utf-8"))))


def append_digest(summary_md: str, stats: dict) -> str:
    return summary_md + f"\n\n{DIGEST_MARKER}{serialize_digest(stats)}"


# ── GitHub API ─────────────────────────────────────────────────────────────

def gh_request(method: str, path: str, body=None) -> Optional[dict]:
    url = f"{API_URL}/{path.lstrip('/')}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ios-test-reporter/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")[:500]
        print(f"::warning::GitHub API {method} {url} → {e.code}: {err}")
        return None
    except urllib.error.URLError as e:
        print(f"::warning::GitHub API request failed: {e}")
        return None


def create_check_run() -> Optional[int]:
    resp = gh_request(
        "POST",
        f"repos/{REPO}/check-runs",
        {"name": CHECK_NAME, "head_sha": HEAD_SHA, "status": "in_progress"},
    )
    return resp.get("id") if resp else None


def finalize_check_run(
    check_id: int,
    conclusion: str,
    title: str,
    summary: str,
    annotations: list,
) -> None:
    """Complete the check run and upload all annotations in batches of 50."""
    first_batch = annotations[:50]
    gh_request(
        "PATCH",
        f"repos/{REPO}/check-runs/{check_id}",
        {
            "status": "completed",
            "conclusion": conclusion,
            "output": {
                "title": title,
                "summary": summary,
                "annotations": first_batch,
            },
        },
    )
    for i in range(50, len(annotations), 50):
        gh_request(
            "PATCH",
            f"repos/{REPO}/check-runs/{check_id}",
            {"output": {"title": title, "summary": summary, "annotations": annotations[i : i + 50]}},
        )


def get_check_run_url(check_id: int) -> str:
    return f"{SERVER_URL}/{REPO}/runs/{check_id}"


def get_previous_stats(base_sha: str) -> Optional[dict]:
    resp = gh_request(
        "GET",
        f"repos/{REPO}/commits/{base_sha}/check-runs?check_name={urllib.parse.quote(CHECK_NAME)}&per_page=10",
    )
    if not resp:
        return None
    for run in resp.get("check_runs", []):
        summary = (run.get("output") or {}).get("summary") or ""
        if DIGEST_MARKER in summary:
            start = summary.index(DIGEST_MARKER) + len(DIGEST_MARKER)
            digest = summary[start:].split("\n")[0].strip()
            try:
                return deserialize_digest(digest)
            except Exception:
                continue
    return None


def find_pr_comment(pr_number: int) -> Optional[int]:
    resp = gh_request(
        "GET",
        f"repos/{REPO}/issues/{pr_number}/comments?per_page=100",
    )
    if not resp:
        return None
    for comment in resp:
        if PR_COMMENT_MARKER in (comment.get("body") or ""):
            return comment.get("id")
    return None


def post_or_update_comment(pr_number: int, comment_id: Optional[int], body: str) -> None:
    if comment_id:
        gh_request("PATCH", f"repos/{REPO}/issues/comments/{comment_id}", {"body": body})
    else:
        gh_request("POST", f"repos/{REPO}/issues/{pr_number}/comments", {"body": body})


# ── Annotations ────────────────────────────────────────────────────────────

def build_annotations(crashed: list, broken: list) -> list:
    annotations = []
    for r in crashed + broken:
        failure = r.best_failure
        if not failure:
            continue

        # raw_details: crash stack (from xcresult) > JUnit stack trace > message
        if r.crash_stack:
            raw = f"{failure.failure_message}\n\nCall stack:\n{r.crash_stack}"
        elif failure.failure_text:
            raw = failure.failure_text
        else:
            raw = failure.failure_message or ""

        annotation: dict = {
            "annotation_level": "failure",
            "title": r.display_name,
            "message": failure.failure_message or "Test failed",
            "raw_details": raw,
        }

        # Resolve file + line for inline annotation positioning
        if r.filepath:
            # Strip leading slash and make relative to repo root
            rel_path = r.filepath.lstrip("/")
            annotation["path"] = rel_path
            annotation["start_line"] = r.line or 1
            annotation["end_line"] = r.line or 1
        else:
            # Best-effort fallback: derive path from classname
            annotation["path"] = r.class_short.replace(".", "/") + ".swift"
            annotation["start_line"] = 1
            annotation["end_line"] = 1

        annotations.append(annotation)
    return annotations


# ── Check Run summary ──────────────────────────────────────────────────────

def build_check_summary(stats: dict, prev_stats: Optional[dict]) -> str:
    lines = [
        "| Tests | Passed | Failed | Crashed | Flaky | Duration |",
        "|---|---|---|---|---|---|",
        f"| {stats['total']} | {stats['passed']} ✅ | {stats['failed']} ❌ | {stats['crashed']} 💥 | {stats['flaky']} ⚠️ | {stats['duration']}s |",
    ]
    if prev_stats:
        d_failed = stats["failed"] - prev_stats.get("failed", 0)
        d_crashed = stats["crashed"] - prev_stats.get("crashed", 0)
        d_passed = stats["passed"] - prev_stats.get("passed", 0)
        delta_parts = []
        if d_failed != 0:
            delta_parts.append(f"{'+'if d_failed>0 else ''}{d_failed} failed")
        if d_crashed != 0:
            delta_parts.append(f"{'+'if d_crashed>0 else ''}{d_crashed} crashed")
        if d_passed != 0:
            delta_parts.append(f"{'+'if d_passed>0 else ''}{d_passed} passed")
        if delta_parts:
            lines.append(f"\n**Δ vs base:** {', '.join(delta_parts)}")
    return "\n".join(lines)


# ── PR comment ─────────────────────────────────────────────────────────────

def build_pr_comment(
    results: list,
    stats: dict,
    prev_stats: Optional[dict],
    check_run_url: str,
) -> str:
    crashed = [r for r in results if r.is_crash]
    broken = [r for r in results if r.is_broken]
    flaky = [r for r in results if r.is_flaky and not r.is_crash]

    # Headline
    total_bad = stats["failed"] + stats["crashed"]
    if total_bad == 0 and stats["flaky"] == 0:
        headline = "## iOS Unit Tests — ✅ All passed"
    else:
        parts = []
        if stats["crashed"]:
            parts.append(f"💥 {stats['crashed']} crashed")
        if stats["failed"]:
            parts.append(f"❌ {stats['failed']} failed")
        if stats["flaky"]:
            parts.append(f"⚠️ {stats['flaky']} flaky")
        headline = f"## iOS Unit Tests — {' · '.join(parts)}"

    lines = [headline, ""]

    # Stats line
    stat_parts = [f"**{stats['total']} tests**"]
    stat_parts.append(f"{stats['passed']} ✅")
    if stats["failed"]:
        stat_parts.append(f"**{stats['failed']} ❌**")
    if stats["crashed"]:
        stat_parts.append(f"**{stats['crashed']} 💥**")
    if stats["flaky"]:
        stat_parts.append(f"{stats['flaky']} ⚠️ flaky")
    if stats["skipped"]:
        stat_parts.append(f"{stats['skipped']} 💤")
    lines.append(" · ".join(stat_parts))

    # Delta vs base
    if prev_stats:
        d_failed = stats["failed"] - prev_stats.get("failed", 0)
        d_crashed = stats["crashed"] - prev_stats.get("crashed", 0)
        d_passed = stats["passed"] - prev_stats.get("passed", 0)
        d_total = stats["total"] - prev_stats.get("total", 0)
        delta_parts = []
        if d_failed > 0:
            delta_parts.append(f"+{d_failed} ❌")
        elif d_failed < 0:
            delta_parts.append(f"{d_failed} ❌")
        if d_crashed > 0:
            delta_parts.append(f"+{d_crashed} 💥")
        elif d_crashed < 0:
            delta_parts.append(f"{d_crashed} 💥")
        if d_passed != 0:
            delta_parts.append(f"{'+'if d_passed>0 else ''}{d_passed} ✅")
        if d_total != 0:
            delta_parts.append(f"{'+'if d_total>0 else ''}{d_total} total")
        if delta_parts:
            lines.append(f"Δ vs base: {' · '.join(delta_parts)} · commit `{HEAD_SHA[:7]}`")

    lines += ["", "---", ""]

    # 💥 Crashed section
    if crashed:
        lines.append("<details>")
        lines.append(f"<summary>💥 Crashed ({len(crashed)})</summary>")
        lines.append("")
        lines.append("| Test | Class |")
        lines.append("|---|---|")
        for r in crashed:
            lines.append(f"| `{r.name}` | `{r.class_short}` |")
            failure = r.best_failure
            if failure and failure.failure_message:
                lines.append(f"> {failure.failure_message}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    # ❌ Broken section — grouped by class
    if broken:
        max_att = max((r.attempt_count for r in broken), default=1)
        lines.append("<details>")
        lines.append(f"<summary>❌ Failed consistently ({len(broken)}) — {max_att}/{max_att} attempts</summary>")
        lines.append("")
        # Group by class
        by_class: dict = {}
        for r in broken:
            by_class.setdefault(r.class_short, []).append(r)
        for class_name, tests in by_class.items():
            if len(by_class) > 1:
                lines.append(f"\n**{class_name}**")
            lines.append("| Test | Failure |")
            lines.append("|---|---|")
            for r in tests:
                failure = r.best_failure
                msg = (failure.failure_message or "")[:120] if failure else ""
                lines.append(f"| `{r.name}` | {msg} |")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    # ⚠️ Flaky section
    if flaky:
        lines.append("<details>")
        lines.append(f"<summary>⚠️ Flaky ({len(flaky)}) — failed on some attempts, eventually passed</summary>")
        lines.append("")
        lines.append("| Test | Class | Failed / Total |")
        lines.append("|---|---|---|")
        for r in flaky:
            lines.append(f"| `{r.name}` | `{r.class_short}` | {r.failure_count}/{r.attempt_count} attempts |")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    # ⏱️ Slow tests section
    slow = sorted(
        [r for r in results if r.total_duration >= SLOW_THRESHOLD],
        key=lambda r: r.total_duration,
        reverse=True,
    )[:MAX_SLOW]
    if slow:
        lines.append("<details>")
        lines.append(f"<summary>⏱️ Slowest tests ({len(slow)} over {SLOW_THRESHOLD:.0f}s)</summary>")
        lines.append("")
        lines.append("| Test | Class | Duration |")
        lines.append("|---|---|---|")
        for r in slow:
            lines.append(f"| `{r.name}` | `{r.class_short}` | {r.total_duration:.1f}s |")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    lines.append(f"🔍 [Full annotation details]({check_run_url})")
    lines.append("")
    lines.append(PR_COMMENT_MARKER)

    return "\n".join(lines)


# ── Main ───────────────────────────────────────────────────────────────────

def main():
    if not JUNIT_PATH:
        print("::error::INPUT_JUNIT_PATH is required")
        sys.exit(1)
    if not TOKEN:
        print("::error::INPUT_GITHUB_TOKEN is required")
        sys.exit(1)

    # 1. Parse JUnit (preserves all retry attempts)
    print(f"Parsing JUnit XML: {JUNIT_PATH}")
    results = parse_junit(JUNIT_PATH)
    if not results:
        print("No test results found. Skipping report.")
        return
    print(f"Found {len(results)} unique tests")

    # 2. Enrich crashes from xcresult
    if XCRESULT_PATH:
        print(f"Enriching crash stack traces from: {XCRESULT_PATH}")
        enrich_crashes(results, XCRESULT_PATH)

    # 3. Classify
    crashed = [r for r in results if r.is_crash]
    broken = [r for r in results if r.is_broken]
    flaky = [r for r in results if r.is_flaky and not r.is_crash]
    enriched = [r for r in crashed if r.crash_stack]
    print(
        f"Classification: {len([r for r in results if r.passed])} passed, "
        f"{len(broken)} failed, {len(crashed)} crashed ({len(enriched)} with stack trace), "
        f"{len(flaky)} flaky"
    )

    # 4. Compute stats
    stats = compute_stats(results)

    # 5. Load GitHub event
    event: dict = {}
    if EVENT_PATH and os.path.exists(EVENT_PATH):
        with open(EVENT_PATH) as f:
            event = json.load(f)

    pr_number: Optional[int] = None
    base_sha: Optional[str] = None
    if EVENT_NAME == "pull_request":
        pr = event.get("pull_request", {})
        pr_number = pr.get("number")
        base_sha = pr.get("base", {}).get("sha")

    # 6. Delta vs base branch
    prev_stats: Optional[dict] = None
    if base_sha:
        print(f"Looking for previous run on base: {base_sha[:7]}")
        prev_stats = get_previous_stats(base_sha)
        if prev_stats:
            print(f"Previous stats found: {prev_stats}")
        else:
            print("No previous stats found (first run or new check name)")

    # 7. Create Check Run
    print("Creating Check Run...")
    check_id = create_check_run()
    if not check_id:
        print("::warning::Failed to create Check Run — annotations will not appear")

    check_run_url = get_check_run_url(check_id) if check_id else f"{SERVER_URL}/{REPO}"

    # 8. Build annotations and summary
    annotations = build_annotations(crashed, broken)
    print(f"Built {len(annotations)} annotations ({len(crashed)} crashes + {len(broken)} failures)")

    conclusion = "success" if not crashed and not broken else "failure"
    total_bad = len(crashed) + len(broken)
    title = (
        f"{stats['total']} tests: {stats['passed']} passed"
        + (f", {total_bad} failed" if total_bad else "")
        + (f", {len(flaky)} flaky" if flaky else "")
    )

    check_summary = build_check_summary(stats, prev_stats)
    check_summary_with_digest = append_digest(check_summary, stats)

    # 9. Finalize Check Run
    if check_id:
        print(f"Finalizing Check Run {check_id} (conclusion: {conclusion})...")
        finalize_check_run(check_id, conclusion, title, check_summary_with_digest, annotations)

    # 10. PR comment
    if pr_number:
        print(f"Posting comment on PR #{pr_number}...")
        comment_body = build_pr_comment(results, stats, prev_stats, check_run_url)
        existing_id = find_pr_comment(pr_number)
        post_or_update_comment(pr_number, existing_id, comment_body)
        action = "updated" if existing_id else "created"
        print(f"PR comment {action} (comment_id={existing_id or 'new'})")
    else:
        print(f"Event is '{EVENT_NAME}' — skipping PR comment")

    print("Done!")


if __name__ == "__main__":
    main()

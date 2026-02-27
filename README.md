# iOS Test Reporter

A GitHub Action that publishes iOS unit test results directly into your pull requests — combining inline Check Run annotations with a detailed, auto-updating PR comment.

Built entirely on Python stdlib (no Docker, no Node.js dependencies).

---

## Features

| Feature | Description |
|---|---|
| **Check Run annotations** | Inline failure markers on the PR diff, pointing to the exact file and line |
| **PR comment** | Auto-created on first run, silently updated on every subsequent push |
| **Crash classification** | Separates signal crashes (`EXC_BAD_ACCESS`, force-unwrap nil, etc.) from regular assertion failures |
| **Flaky test detection** | Identifies tests that failed on some xcodebuild retry attempts but eventually passed |
| **Test grouping** | Failures grouped by test class for readability |
| **Slow test highlighting** | Lists tests that exceeded a configurable duration threshold |
| **Delta comparison** | Shows `Δ vs base branch` — how many tests newly broke or were fixed compared to the target branch |
| **No external storage** | Delta state is persisted as a gzip+base64 digest inside the Check Run summary itself |

---

## What the PR comment looks like

**Crash + failures:**
![Crash and failures](assets/crash.png)

**Failures only (updated comment on second push):**
![Failures only](assets/failures.png)

**Flaky only:**
![Flaky](assets/flaky.png)

Each section is collapsible — click the header to expand. The comment is created on the first push and silently updated on every subsequent push to the same PR.

---

## How flaky detection works

Flaky detection works at the JUnit XML level. When xcodebuild retries are enabled, `xcresultparser` produces **one `<testcase>` entry per attempt** in the JUnit XML. This action reads all entries for a given test and classifies it based on the pattern of passes and failures across attempts.

Retries can be enabled via:
- **fastlane** `run_tests(number_of_retries: 5, ...)`
- **xcodebuild directly** with `-test-iterations N` or `-retry-tests-on-failure`

This action reads all attempts and classifies each test as:

- **Crashed** — any attempt contains a signal crash message (`EXC_BAD_ACCESS`, force-unwrap nil, etc.)
- **Failed consistently** — every attempt has a `<failure>` element
- **Flaky** — some attempts failed, at least one passed
- **Passed** — no attempt has a `<failure>` element

A test is only shown as **flaky** (not failed) if it ultimately passed on a retry, allowing CI to still go green for intermittent failures. Note that crashed tests are always reported as crashed even if a subsequent retry passed — a crash is never silently downgraded to flaky.

---

## How delta comparison works

On every run, the action embeds a compressed snapshot of the current test stats (gzip + base64) into the Check Run summary body. On the next run for a PR, it looks up the most recent Check Run on the **base branch** commit and deserializes that snapshot to compute the delta — no external database or storage required.

---

## Prerequisites

### 1. `xcresultparser` — converts `.xcresult` to JUnit XML

The action reads JUnit XML as input. You need `xcresultparser` installed on your runner to produce it:

```bash
# Install via Homebrew
brew install chargepoint/xcparse/xcresultparser

# Or via Mint
mint install ChargePoint/xcresultparser
```

Add this step **before** the action in your workflow:

```yaml
- name: Convert xcresult to JUnit
  if: always()
  run: xcresultparser -o junit ./fastlane/test_output/result_bundle.xcresult > TestResults.xml || true
```

> The `|| true` ensures this step never fails even if the `.xcresult` is missing (e.g. build failed before tests ran).

### 2. Test retries (optional, for flaky detection)

Flaky detection requires that xcodebuild retries failing tests. Without retries, every test either passes or fails — there's nothing to detect as flaky.

**With fastlane:**
```ruby
run_tests(
  workspace: "MyApp.xcworkspace",
  scheme: "MyApp",
  number_of_retries: 5,   # ← enables flaky detection
  output_directory: "./fastlane/test_output",
)
```

**With raw xcodebuild:**
```bash
xcodebuild test -workspace MyApp.xcworkspace -scheme MyApp \
  -retry-tests-on-failure -test-iterations 5 \
  -resultBundlePath ./test_output/result_bundle.xcresult
```

### 3. Workflow permissions

The action calls the GitHub Checks API and PR Comments API. The job needs:

```yaml
permissions:
  contents: read
  checks: write
  pull-requests: write
```

---

## Setup

### Step 1 — Add the action to your workflow

```yaml
name: iOS Unit Tests

on:
  pull_request:
    types: [opened, synchronize, reopened]
  workflow_dispatch: {}

concurrency:
  group: ${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.event.pull_request.number || github.ref_name }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  test:
    runs-on: macos-latest
    permissions:
      contents: read
      checks: write
      pull-requests: write

    steps:
      - name: Checkout
        uses: actions/checkout@v4

      # Run tests — adjust the command and xcresult path to match your setup
      - name: Run tests
        run: fastlane test
        # xcodebuild alternative:
        # run: xcodebuild test -workspace MyApp.xcworkspace -scheme MyApp
        #        -retry-tests-on-failure -test-iterations 5
        #        -resultBundlePath ./test_output/result_bundle.xcresult

      - name: Convert xcresult to JUnit
        if: always()
        # Update the path below to match where your runner writes the .xcresult
        # fastlane default: ./fastlane/test_output/result_bundle.xcresult
        # xcodebuild default: inside DerivedData or wherever -resultBundlePath points
        run: xcresultparser -o junit ./fastlane/test_output/result_bundle.xcresult > TestResults.xml || true

      - name: Publish iOS test results
        uses: Renatdz/gha-ios-test-reporter@v1
        if: always()
        with:
          junit_path: TestResults.xml
          xcresult_path: ./fastlane/test_output/result_bundle.xcresult
          github_token: ${{ secrets.GITHUB_TOKEN }}
```

> **`if: always()`** is important on both the convert and publish steps — they must run even when tests fail.
>
> The `.xcresult` path in the example above assumes fastlane with `output_directory: "./fastlane/test_output"`. Adjust it to match your actual setup.

### Step 2 — Tag a release (required for `@v1` to resolve)

After pushing your workflow file, create a version tag so other repos can pin to a stable release:

```bash
git tag -a v1.0.0 -m "v1.0.0"
git push origin v1.0.0

# Optional: create a floating major tag so @v1 always points to latest v1.x
git tag -fa v1 -m "v1"
git push origin v1 --force
```

---

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `junit_path` | ✅ | — | Path to the JUnit XML file produced by `xcresultparser` |
| `xcresult_path` | | `''` | Path to the `.xcresult` bundle. Used to extract crash call stacks for Check Run annotation details |
| `github_token` | ✅ | — | GitHub token. Use `${{ secrets.GITHUB_TOKEN }}` — must have `checks:write` and `pull-requests:write` |
| `check_name` | | `iOS Test Results` | Display name of the GitHub Check Run |
| `slow_test_threshold_seconds` | | `5.0` | Tests with total duration above this value appear in the slow tests section |
| `max_slow_tests` | | `10` | Maximum number of slow tests listed in the PR comment |

---

## Outputs

This action produces no step outputs. All results are published directly to:

- **GitHub Check Run** — visible in the PR Checks tab and as inline annotations on the Files Changed tab
- **PR comment** — created on first run, updated (not replaced) on every subsequent push to the same PR

---

## Compatibility

| Requirement | Version |
|---|---|
| Python | 3.8+ (stdlib only, no pip install needed) |
| Xcode | 14+ (xcresulttool format) |
| GitHub Actions runner | Any macOS runner with Python 3 |
| xcresultparser | Any version that outputs standard JUnit XML |

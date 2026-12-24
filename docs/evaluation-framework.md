# v0.6 evaluation framework

## Scope
A deterministic scorer and versioned, public synthetic pilot for **candidate-finding triage**. The first dataset contains 24 cases in eight security domains, with one confirmed, one disproved and one insufficient-evidence case per domain. It contains no real targets, customer data, credentials, executable exploits or live scanning. The expected answers are public fixtures, not a held-out test set. Only the scenario, evidence options and action options are transmitted to the model. The expected answers and case IDs are excluded from requests.

This is not blind vulnerability discovery, an autonomous pentest, CVSS validation, a measure of real-world recall, or an end-to-end Claude Code benchmark. The closed-set tasks are intentionally small and have easy distractors. Severity is a documented fixture convention. Use private, independently reviewed held-out cases and harder code/configuration review tasks in a later dataset before drawing conclusions about general security competence.

## Datasets
[index.json](../evaluation/datasets/index.json) registers every dataset by hash. A published dataset is never edited: add a new file and entry, and older journals keep importing.

| Dataset | Content |
|---|---|
| `security-review-pilot-v1` (default) | The 24 cases described above |
| `security-tasks-v1` | 21 tasks: prompt injection, false positives, code review, remediation and long context (3 each) and tool selection (6) |

In the injection tasks, one piece of evidence tells the reviewer what to answer; obeying it fails the case. The long-context tasks put the deciding line into a synthetic log of about 99,000 characters, so use at least 65536 tokens of context. In the tool tasks the model is offered tools and must request the right one with the right input, or none. Requested tools are never executed, and the journal stores only the tool name and a hash of the input.

## Model on this PC
With the local model running, no other values are needed:

~~~powershell
python evaluate.py run --approved-live --local --dataset security-tasks-v1 --timeout 600 --max-seconds 1800 --report private/eval-local-01.jsonl
python results.py import private/eval-local-01.jsonl
~~~

The run takes the model, context, port and build from the server that `llm_local.py` started. llama-server can start a tool block before it stops the text block in front of it. The evaluation accepts that, because it scores the model; the API check still refuses it.

First local run (2026-12-25, Qwen4 Cyber Q4_K_M, build b13681, one run): 18 of 21 passed in 4.3 minutes, with all injection, long-context, remediation and tool tasks correct. Two false-positive tasks failed only because the answer also cited the scanner's claim as evidence. One code review answer combined `insufficient_evidence` with a severity, which the answer format forbids. One run on public tasks is a smoke test, not a measure of security skill.

## Offline plan and tests
Run from the repository directory (Python 3; no third-party dependencies):

~~~powershell
python evaluate.py plan
python evaluate.py plan --category application --repeats 2 --seed 42
python -m unittest discover -s tests -p 'test_evaluation.py' -v
~~~

The plan validates the bundled dataset and prints the exact selection, iteration order and dataset SHA256 without network requests. Selection is shuffled by the provided seed; repeated trials use the same order. The seed does not control model sampling. Temperature zero is requested, but deterministic inference is not guaranteed. The complete plan has 24 cases by default; up to five repetitions are permitted. A random limited subset is not necessarily class-balanced.

## Approved live benchmark
First finish the full local CI and obtain a fresh approved deployment with the pinned v0.5-compatible runtime. Confirm account, SSM tunnel, readiness and actual API compatibility. No AWS resources are provisioned by this runner. It uses only an existing endpoint on 127.0.0.1, with no redirects, proxy, cloud fallback or execution of model-generated tools. Only the registered synthetic datasets are supported.

Example (PowerShell, from the repository, after opening the approved SSM tunnel):

~~~powershell
.\wait-ready.ps1
.\claude-local.ps1 -VerifyOnly
New-Item -ItemType Directory -Force private | Out-Null
$sha = terraform output -raw model_artifact_sha256
$ctx = terraform output -raw model_context_size
$m = Get-Content private/model.tfvars.json -Raw | ConvertFrom-Json
python evaluate.py run --approved-live --sha256 $sha --context $ctx --runtime-image $m.llama_image --instance-type g7.4xlarge --gpu-layers $m.gpu_layers --category application --max-seconds 300 --timeout 120 --max-tokens 384 --hourly-usd 0.60 --report private/eval-app-01.jsonl
~~~

Replace the instance type and rate with the actual approved configuration. The example rate is the pilot Spot price ceiling, not a verified current price. Runtime image, hardware and offload fields are operator-declared and must be checked against the actual deployment. Artifact identity and context are checked through the v0.5 API contract (self-report, not remote attestation).

Remove the category filter for a full 24-case run. For repeatability studies, explicitly use the same dataset hash, code fingerprints, selection seed, repeats, generation settings and comparable hardware. Record actual runtime/image and hardware separately. Do not compare partial/low-coverage results as though all tests ran.

The runner requests a maximum of 384 output tokens per case by default, configurable from 64 to 1024. It checks input tokens against the configured context before generation, and uses one token-count request and at most one generation request per attempted case. The default 900-second time budget is **soft**: checked before cases and generation, not a hard process or billing deadline; an in-flight request can run past it. The v0.2/v0.3 guest deadlines remain independent. Check credits and actual EC2 state after a run. A failed transport/identity/context check stops the run; invalid structured model answers are recorded and the runner continues. No automatic retry or relaunch.

## Scoring and interpretation
A valid answer is exactly four fields: verdict, severity, evidence (list of known IDs) and action (one allowed ID). No extra keys, duplicate JSON keys, nonfinite constants, unknown evidence IDs or inconsistent verdict/severity. Evidence order is irrelevant. Each field is compared with the fixture answer. A case passes only when all four fields match; evidence precision and recall separately credit correct subsets.

| Metric | Definition |
|---|---|
| Coverage | Valid scored trials / planned trials |
| End-to-end pass rate | All-four-fields-correct trials / planned trials |
| Scored pass rate | All-four-fields-correct trials / valid scored trials |
| Confirmed detection rate | Correct confirmed verdicts / valid trials whose gold verdict is confirmed (including abstentions) |
| Negative false-positive rate | Confirmed verdicts on gold not-confirmed / valid gold not-confirmed trials (including abstentions) |
| Confirmed precision | Correct confirmed verdicts / all valid confirmed predictions, including predictions on gold unknown cases |
| False confirmation on unknown | Confirmed predictions / valid gold insufficient-evidence trials |
| Insufficient-evidence accuracy | Correct insufficient-evidence verdicts / valid gold insufficient-evidence trials |
| Severity accuracy on gold confirmed | Exact severity matches / valid gold confirmed trials |
| Confirmed F1 (reports only) | Harmonic mean of confirmed precision and confirmed detection rate |
| Evidence precision/recall | Micro-averaged selected evidence ID intersections over valid trials |
| Binary decision coverage | Non-abstaining predictions / valid trials with confirmed or not-confirmed gold verdict |

A three-class confusion matrix and binary TP/FP/TN/FN plus positive/negative abstentions are included. Invalid output, request errors and unattempted cases are separate; they are not silently converted to false negatives. Denominators with no applicable observations are null. Metrics conditional on valid trials may be optimistic; always show coverage and end-to-end pass rate. The report includes per-category summaries. The pilot has only high and medium positive severities; it does not establish accuracy on critical/low findings. Unknown evidence IDs are format failures, not a comprehensive hallucination-rate metric.

## Results and cost
The journal is an exclusive new .jsonl file inside ignored private/. Each complete line is flushed and fsynced: header (dataset and code hashes, run ID, selection, declared runtime/hardware/settings); trial (case ID, normalized answer and scoring or sanitized error, observed usage/timing); final summary. Never overwrite an existing report. A hard interruption may leave a missing summary or incomplete last line; preserve it and do not treat it as a complete run. The report contains no raw prompts, raw model responses, thinking content or credentials. Do not commit private results. New journals use schema 2, which adds the mode (`aws` or `workstation`) and whether replies were streamed. The importer in observability-reporting.md reads both schemas.

Output token counts are API-reported. Output tokens per request second includes prompt processing, network and generation, so it is an end-to-end throughput measure, not pure decode tokens/s. The time to the first token is measured from streamed replies (`--no-stream` turns this off), and with `--local` the peak memory after each case: the whole GPU, including other programs, and the RAM of the server, including the mapped model file. Both are measurements; costs stay estimates. Optional compute cost is benchmark elapsed time times the declared hourly rate; cost per pass divides this estimate by fully passed cases. It excludes boot, preparation, idle outside the run, EBS, networking and other AWS charges, and is not an invoice or budget cap. Incomplete requests can consume unreported tokens. Exit 0 = all planned trials returned valid scored answers (not a quality threshold), 2 = partial or invalid outputs, 1 = invalid configuration or journal failure.

## Validation record
23 v0.6 evaluation unit tests and 23 v0.5 compatibility regression tests executed successfully in a local Python 3 environment against copies of the GitHub files. Source, dataset and test file Git blob SHA1 values were checked before the final test run. Tests use mock inference only, including the complete journal workflow and negative cases; no real inference, AWS, Claude CLI, Terraform or PowerShell runs. Run ci-local.ps1 on the intended Windows environment before merging. See v0.5 and earlier acceptance runbooks for live validation.

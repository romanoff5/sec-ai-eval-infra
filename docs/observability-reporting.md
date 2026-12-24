# v0.7 Observability and Reporting

## Scope and trust boundary
An offline SQLite results store and static HTML dashboard for the v0.6 synthetic candidate-finding triage benchmark. No AWS calls, inference requests, cloud adapters, remote CI, background service or deployment. Python 3.9+ (standard library only). It does not collect actual AWS billing or Claude Code agent activity. Time to first token and peak memory come from the journal when the run measured them. Those require separate approved instrumentation. The dashboard compares benchmark observations, not the general security competence of models.

The importer validates journals against the registered dataset with the same hash and reconstructs scores, aggregate metrics, category metrics and confusion matrices. It checks declared code hashes for format and includes them in the comparison cohort, but does not authenticate historical code, the runtime, timings or model output. A consistent fabricated journal can still pass; this is integrity checking against fixture ground truth, not signed evidence or attestation.

## Workflow (PowerShell)
Run from the repository directory. Create or obtain journals using the v0.6 workflow, and keep them in the ignored private directory. Import completed files rather than importing a currently active writer.

~~~powershell
python results.py import private/eval-app-01.jsonl
python results.py list
python results.py compare
python results.py show RUN_UUID
python results.py dashboard --out private/dashboard-01.html
Start-Process private/dashboard-01.html
~~~

Default database: private/results.sqlite3. To use a different local database, put the global --db option before the subcommand. Example:

~~~powershell
python results.py --db private/experiment.sqlite3 import private/eval-app-01.jsonl
python results.py --db private/experiment.sqlite3 dashboard --out private/experiment-dashboard.html
~~~

Use --cohort FULL_SHA256 on compare or dashboard to isolate a comparison group. list and compare emit JSON; show includes normalized per-trial observations. Dashboard is an exclusive new HTML file (never overwrites), with no scripts, external assets or HTTP server. Regenerate under a new filename after import. A missing database is not created by read-only commands. Exit 0 = success, 1 = operation failure.

## Import and recovery
- Accepts only registered dataset hashes, journal schema 1 or 2 and at most 8 MiB / 502 complete records / 512 KiB per record. Selection order, repeat structure, case identity, score, summary metrics and usage are checked. Costs are recomputed from elapsed time and declared rate with a small rounding tolerance.
- Complete imports are transactional. Same run ID and identical complete-line prefix: unchanged. Changed data under the same run ID: rejected. A previously interrupted journal with no summary may be extended only if the stored complete-line prefix is byte-identical.
- Missing summary or a torn trailing line requires --allow-partial. A journal with a final summary marked partial also requires that flag. A summary followed by extra bytes or another record is rejected. Malformed complete lines are never silently skipped.
- Interrupted without summary has unknown total run duration and cost; these remain null. Coverage and error counts are still calculated from complete trials. Original journal remains unchanged. Keep originals as the source for rebuilding the derived database.

~~~powershell
python results.py import private/interrupted-01.jsonl --allow-partial
~~~

## Comparison method
Cohort fingerprint includes dataset SHA256, declared evaluation code fingerprints, exact ordered trial selection, temperature, output token limit, request timeout, soft time budget, Python version and, for schema 2, whether replies were streamed. Runs on this PC and on AWS can share a cohort. Different cohorts are separate sections. A cohort permits comparison of different model artifacts, runtime images, context sizes, offload and hardware, all of which are explicitly reported and may confound performance. For a controlled model-only comparison keep these other parameters fixed. No automatic cross-cohort ranking, pooled average or claim of statistical significance.

Status complete means the runner reached its completion condition, not that every answer was correct or valid. Complete-comparison eligibility additionally requires full scored coverage. Partial/low-coverage results remain visible and clearly marked. Always interpret end-to-end pass rate with scored pass rate and coverage. See evaluation-framework.md for metric definitions.

## Latency and cost analytics
- Attempted-trial latency: mean, nearest-rank p50 and p95 from recorded trial elapsed time; sample count is shown in run details.
- Generation request latency: same statistics from responses with recorded API usage. Missing/failed requests are not imputed; small-sample quantiles are descriptive only.
- Output tokens per benchmark second = observed output tokens divided by final full benchmark elapsed time, not pure decode throughput or TTFT.
- Estimated benchmark compute USD = final elapsed seconds times declared hourly rate / 3600. Estimated USD per pass divides by fully correct trials. Missing rate, missing final elapsed time or zero passes yields N/A for the corresponding metric. No boot, idle outside benchmark, EBS, network, GPU reservation, discounts or other fees are included. No sum of overlapping runs is presented as an AWS bill.

## Storage and privacy
SQLite schema v1 with application ID, indexed runs/trials, foreign keys, transactional imports, parameterized lookups and read-only report connections. Store and dashboard are derived local artifacts, not tamper-proof storage. Keep the private directory under appropriate OS ACLs and encrypted storage; do not use an untrusted or shared writable directory/database. No raw prompts, raw model responses, thinking content or credentials are retained by the importer; unknown input fields are discarded. Do not commit the journal, database, HTML, or any database sidecar. Retain the source journals and regenerate the database when needed.

## Validation
19 v0.7 results tests and 46 regression tests from v0.5-v0.6 passed in local Python 3.13.5 (65 total); all 15 Python/dataset files used by these suites matched GitHub blob SHA1. Tests use actual SQLite, temporary directories, real v0.6 journal generation with mocked inference, and offline HTML rendering. No live model, AWS or Claude CLI used. Full local Terraform, PowerShell and older bootstrap/model-manager test suites still need to run in the target environment.

~~~powershell
python -m unittest discover -s tests -p 'test_results.py' -v
.\ci-local.ps1
~~~

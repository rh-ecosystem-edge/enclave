---
name: debug-ci
description: >-
  Investigate failed Enclave GitHub Actions runs, including failing PR checks,
  validation jobs, and connected or disconnected E2E deployments.
---

# Debug CI failures

Use `gh` and consult the [CI troubleshooting guide](../../../ci/docs/CI_TROUBLESHOOTING.md)
for commands, the artifact map, and failure signatures.

1. Use the supplied run or job ID, or find the failed check from the PR with
   `gh pr checks`. Inspect the failed step log and identify the failing job and task.
2. For an E2E deployment failure, list the run's artifacts and download the diagnostics
   bundle for the failing job before diagnosing the cause. Match the run and cluster if
   several bundles are available.
3. Follow the guide's failure-signature table to inspect the relevant files. If the
   bundle is missing, expired, or inaccessible, use the logs and any available
   diagnostics, and say what evidence is missing and what remains uncertain.
   For a validation failure, use the guide's matching local check when reproduction
   would help isolate the cause.
4. Report the failed job and step, the cause or best-supported hypothesis, and the log
   lines or artifact paths that support it. Omit sensitive values from excerpts.


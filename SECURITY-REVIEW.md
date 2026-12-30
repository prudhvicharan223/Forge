# Security Review

This report summarizes the security review of the current worktree and the
mitigations included with it.

## Current findings

The command approval classifier is a best-effort policy check, not a complete
shell parser or an execution sandbox. In `--yolo` mode, the following command
forms were confirmed to bypass the destructive-action approval gate:

| Severity | Location | Finding | Confidence |
|---|---|---|---:|
| Medium | `tools.py:857-882` | Newline-separated commands are not treated as command boundaries. `echo harmless\nnohup sh -c 'touch marker'` is classified as non-destructive, so the later detached command runs without explicit approval. | 9/10 |
| Medium | `tools.py:857-882` | Command substitution is not recursively inspected. `echo "$(nohup sh -c 'touch marker')"` is classified as non-destructive while the substitution executes. | 9/10 |
| Medium | `tools.py:857-882` | Interpreter code-evaluation modes are not classified as destructive. For example, `python3 -c "import pathlib; pathlib.Path('marker').write_text('ran')"` can modify files without approval. | 9/10 |

The approval decision is made in `tools.py:993-1000`; auto-approve permits
commands that the classifier does not recognize as destructive. Suggested
remediation is to require approval for command strings containing newlines or
command substitution and interpreter inline-evaluation flags, or replace this
heuristic gate with a stricter execution policy. These controls do not provide
filesystem or network isolation.

## Previously identified and addressed

- A shell could exit while redirected background jobs remained in its process
  group. Subprocess execution now waits for the group and kills it on timeout;
  a regression test covers the case.
- Known detached launchers, shell interpreters, command indirection and
  pipelines now trigger destructive approval, including escaped launcher
  names and common wrappers. This remains a best-effort list and does not
  address the current findings above.
- Documentation was narrowed to distinguish process-group cleanup from
  isolation and note that other detachment mechanisms can escape.
- Live benchmark test execution now requires the explicit
  `--allow-model-code-execution` opt-in and only approves the detected unittest
  command. This is user consent, not a sandbox: model-authored code still runs
  with the current user's permissions.
- Benchmark results no longer include the configured connection URL, avoiding
  credential leakage from userinfo or URL parameters.

## Scope and limitations

This review focused on command approval, subprocess timeouts and resource
limits, and the related documentation. POSIX commands use `prlimit` when
available to cap CPU time and individual file size; output and wall-clock
execution are bounded. No filesystem, network, memory, or process-count
isolation is provided, and Windows resource limits were not verified here.

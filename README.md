# dsh-persistent-agents

A DSH plugin that exposes **Claude Code CLI** and **Codex CLI** as native DSH background jobs with persistent, resumable sessions.

`start` / `resume` return immediately. When a job finishes, DSH delivers the result through its built-in background-job notification path. No user message is injected into the conversation. The session can be resumed later with its native session id.

> Version 0.3.3 · MIT · Node ESM host + bundled Python 3 helpers (standard library only).

## Features

- One tool interface for two providers: `claude` and `codex`.
- Persistent native sessions: Claude UUID or Codex thread id, with `--resume` / `exec resume`.
- Native DSH background jobs: completion notifications, `job_output`, `job_list`, `job_kill`, and owner lifecycle are handled by DSH.
- Background start with immediate return; optional manual status/result inspection.
- Default total timeout of 1800 seconds, overridable per job.
- Reliable process identity checks and stop semantics, recoverable file locks, stale-state refresh, and safe pruning.
- Configurable allowed project roots.
- Works in non-Git project directories: `codex exec` is started with `--skip-git-repo-check` (sandbox and approval policy unchanged).

## Requirements

- DSH with the tools and jobs services (`dsh-jobs-local` and `dsh-tool-jobs`; included in the standard DSH composition).
- Python 3 on `PATH`, or set `PERSISTENT_AGENTS_PYTHON`.
- Claude Code CLI and/or Codex CLI installed and authenticated for the providers you use.
- No third-party npm packages are required.

## Tools

| Tool | Purpose |
|---|---|
| `agent_session_start` | Start a new persistent session as a native DSH background job. Returns native `job_id` and `internal_job_id`. |
| `agent_session_resume` | Resume an existing Claude UUID or Codex thread id as a native background job; earlier settled job records of that session are removed from the DSH job list. |
| `agent_session_status` | Inspect status, provider, PID, timing, errors, and log paths. |
| `agent_session_result` | Read the final result (running jobs report `running`); failures include a readable reason. |
| `agent_session_list` | List known persistent sessions for a project, optionally filtered by provider. |
| `agent_session_stop` | Request cancellation through native `ctx.jobs.kill`; idempotent after completion. |

Main arguments:

- `provider`: `"claude"` or `"codex"`.
- `project_root`: absolute path to an existing project directory.
- `prompt`: task text, up to 2 MB.
- `timeout_seconds`: optional hard timeout; defaults to 1800 seconds for both providers.
- `max_tool_calls`: optional tool-call budget.
- `scope_paths` (Claude only): optional list of relative paths used for out-of-scope auditing; this is not an OS write sandbox.
- `title`: optional session label.

`job_id` returned by `start` / `resume` is the native DSH job id, such as `claude-<16 hex>` or `codex-<16 hex>`. The native id works with DSH `job_output`, `job_list`, and `job_kill`, as well as this plugin's status/result/stop tools. `internal_job_id` identifies the Python job directory.

After a successful resume, earlier settled native job records of the same session are removed from the DSH job list (through the jobs registry's `remove`); running jobs are left untouched. Results and logs under `.team/` are kept, so older output remains on disk.

## Install from source

```sh
git clone https://github.com/kikyouovo/dsh-persistent-agents.git
```

Then, in your DSH profile directory:

1. Add this package as a local dependency (pnpm `link:` is recommended while developing):

   ```sh
   pnpm add "link:<path-to-clone>/dsh-persistent-agents"
   ```

2. Add `dsh-persistent-agents` to `dsh.profile.bundles` in the profile's `package.json`.
3. Restart DSH, or apply the profile change through DSH's normal plugin/HMR mechanism.
4. In YAML plugin configuration, set at least `allowedProjectRoots` for the trusted project directories this plugin may access.

Example profile patch entry:

```yaml
- id: dsh-persistent-agents
  config:
    allowedProjectRoots:
      - /absolute/path/to/trusted-projects
```

The plugin's own `cordis.patch.yml` inserts the bundle row (`id` and `name` are both `dsh-persistent-agents`).

## How background completion works

`start` and `resume` identify the calling DSH session as the job owner and register the work with `ctx.jobs.start()` using `kind: "claude" | "codex"` and a one-line label.

Inside the producer hook:

1. Node synchronously invokes the bundled `python/agent_jobs.py start|resume`, which launches a detached persistent worker and returns its internal id, PID, provider, and status.
2. The returned promise (`done`) watches the worker until a terminal state and maps it to a native job outcome:

   | Worker state | Native outcome |
   |---|---|
   | `completed` | `completed` |
   | `failed` / non-cancel `interrupted` | `failed` |
   | `stopped` | `killed` |

3. The native job result includes provider, provider session id, status, duration, exit code, and the final text (large results are truncated in the notification; use `agent_session_result` for the stored full result). Failures include the error, stderr excerpt, and log paths.
4. Cancellation calls the Python stop path asynchronously and is idempotent. A cancellation request never reports `killed` before the worker is confirmed stopped.

DSH's `dsh-tool-jobs` delivers completion as an internal background-job notification to the owning agent. It appears as a system/tool background job, not as a message authored by the user.

### Lifecycle and retention

- Native jobs belong to the DSH session that started them. Closing or archiving that session cancels its owned jobs; normal DSH teardown also requests cancellation.
- An abrupt host crash or power loss may leave a detached worker behind. Such jobs are not automatically reattached after restart; inspect the job directory and stop manually if needed.
- After plugin hot reload, already-running native jobs remain controllable through DSH's native job tools, but this plugin's in-memory native-id mapping is lost.
- Job directories are never deleted automatically. Use the prune command below after reviewing what to keep.

## Configuration

| Option | Description |
|---|---|
| `python` | Python executable path. Equivalent env var: `PERSISTENT_AGENTS_PYTHON`. |
| `defaultProjectRoot` | Optional default when `project_root` is omitted. |
| `allowedProjectRoots` | Optional array of absolute trusted directories. When configured, every tool validates the caller-supplied `project_root` (after symlink resolution) against this list; `status`, `result`, and `stop` also require it to match the job's project. |

**Security:** If `allowedProjectRoots` is omitted, the tools accept any existing directory for compatibility. This is not recommended for shared or untrusted environments. Configure it to the smallest set of project roots you need, and only expose the plugin/tools to trusted callers.

Environment variables for executable discovery:

- `PERSISTENT_AGENTS_PYTHON`
- `PERSISTENT_CLAUDE_BIN`, `CLAUDE_CODE_BIN`, `CLAUDE_CODE_EXE`
- `PERSISTENT_CODEX_BIN`, `SMP_CODEX_BIN`

Without explicit variables, Claude CLI is discovered through DSH profiles / `PATH`, and Codex CLI through `PATH` and the per-user LocalAppData Codex installation directory.

## Data and logs

All job and session data is stored inside the target project:

```text
<project_root>/.team/
  persistent_agent_jobs/<internal_job_id>/   job.json, stdout.txt, stderr.txt, result.txt, prompt.txt
  claude_sessions/                           Claude metadata, logs, progress
  codex_sessions/                            Codex metadata, logs, progress
```

Job states: `starting → running → completed | failed | stopped | interrupted`.

Success is based on the wrapper's final JSON result, not merely on process exit. In particular, a nonzero wrapper exit with valid `ok: true` JSON is treated as completed. Missing final JSON is treated as failed, with stderr and log paths preserved.

Querying a running job does not rewrite its state file. Default timeouts are recorded as `timeout_seconds: 1800` with `timeout_source: "default"`; explicit values are recorded as `explicit`.

### Prune old jobs

```sh
# Dry run (default): show terminal jobs older than 30 days
python python/agent_jobs.py prune --project-root <project-root>

# Delete confirmed candidates
python python/agent_jobs.py prune --project-root <project-root> --yes
python python/agent_jobs.py prune --project-root <project-root> --older-than-days 7 --yes
python python/agent_jobs.py prune --project-root <project-root> --job-id <internal-job-id> --yes
```

`prune` touches only `.team/persistent_agent_jobs/<job-id>/`. Running jobs, jobs with unverifiable state, newer jobs, and provider session directories are retained. Back up anything needed before deleting.

## Process safety

- A worker is stopped only after its process is confirmed gone. If termination fails or times out, the job remains `running` with stop-attempt metadata and can be retried.
- Before stopping, the engine verifies the wrapper command line and a process creation-time token. If identity cannot be read, stop fails closed rather than targeting an unverified PID.
- Active-state checks distinguish alive, gone, and unknown identity. PID reuse is treated as gone and the job is settled from its recorded output.
- File locks are created atomically, recover stale locks safely, and are released only by their owner.
- Launch preparation reserves the internal job id before spawning; any failure after the worker may have started triggers cleanup, and an unconfirmed cleanup is reported explicitly with the job id and paths.

## Platform notes

Windows is the primary tested platform (process-tree termination uses `taskkill /T /F` without a window). POSIX process-group handling is implemented but is less exercised. Not intended for mobile use.

## Development and tests

From the repository root:

```sh
python -m unittest discover -s tests -v
node tests/plugin_unit.mjs
node tests/plugin_tools_smoke.mjs
node tests/plugin_native_jobs.mjs
node tests/plugin_start_failure_leak.mjs
node tests/plugin_hardening.mjs
```

The test suite uses fake CLI wrappers and a fake `ctx.jobs` implementation; it does not call real models or modify real project data.

## Limitations

- Completion notifications require an owner session that can be reached by DSH. Session removal cancels owned jobs; unclaimed notifications do not outlive the owner.
- Stop is refused when process identity cannot be verified (for example due to OS permissions); inspect logs and stop manually in that case.
- `allowedProjectRoots` is a tool-level directory boundary. Child processes still run with the OS permissions of the DSH host user; `scope_paths` is advisory auditing, not hard filesystem isolation.
- DSH hot reload drops this plugin's in-memory native-id mapping, though DSH's own job tools continue to manage running jobs.
- Only the two bundled provider wrappers are launched. No arbitrary command or executable can be supplied through tool arguments.

## License

MIT. See [LICENSE](LICENSE).

// dsh-persistent-agents 0.3.3：把本机 Claude Code / Codex CLI 的持久会话包装成六个 DSH 工具。
// 依赖：DSH 的 tools 与 jobs 服务、本机 Python 3（随包 python/agent_jobs.py + python/vendor/*）。
// start/resume 通过 DSH 原生后台任务（ctx.jobs.start）登记作业：完成后由 DSH 原生
// 后台任务通知（dsh-tool-jobs）送达模型，不再向用户会话注入任何自定义回执消息。
import { execFile, spawnSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { mkdtempSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'dsh-persistent-agents'
export const inject = ['tools', 'jobs']

const MAX_BUFFER = 16 * 1024 * 1024
const PROMPT_LIMIT_BYTES = 2 * 1024 * 1024
const SHORT_TIMEOUT_MS = 120000          // 元数据/启动作业：启动脚本本身只负责起进程，必须快
const LONG_TIMEOUT_MS = 180000           // list 会调用封装脚本的 list（只读）
const START_TIMEOUT_MS = 60000           // run() 内同步启动 Python 作业的上限
const STOP_TIMEOUT_MS = 60000            // cancel 钩子里异步 stop 的上限（不阻塞 done）
const STOP_CLEANUP_TIMEOUT_MS = 45000    // 启动失败兜底停止：Python stop 最多等 15s 进程退出，这里给足但有限
const CLEANUP_HANDLED = Symbol('dsh-persistent-agents.cleanupHandled')
const POLL_INTERVAL_MS = 700             // done 轮询 Python 作业状态的间隔
const RESULT_MAX_CHARS = 200000          // 交给原生通知/job_output 的结果正文上限
const MAX_CONSECUTIVE_POLL_ERRORS = 60   // 连续读不到状态时，最终转为 failed，避免 done 永挂
const CANCEL_RETRY_POLLS = 15            // 取消后 stop 未成功时，每隔这么久重试一次（不伪终态）
const DEFAULT_TIMEOUT_SECONDS = 1800     // 与引擎一致：未指定 timeout 时的默认总超时（30 分钟）
const JOB_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/
const ACTIVE_STATUSES = new Set(['running', 'starting'])
const TERMINAL_JOB_STATUSES = new Set(['completed', 'killed', 'failed'])
const TOOL_NAMES = [
  'agent_session_start',
  'agent_session_resume',
  'agent_session_status',
  'agent_session_result',
  'agent_session_list',
  'agent_session_stop',
]

const OUTPUT = {
  schema: {
    type: 'object',
    properties: { text: { type: 'string' } },
    required: ['text'],
    additionalProperties: false,
  },
  render: (_args, value) => [{ type: 'text', text: String(value?.text ?? '') }],
}

function schema(properties = {}, required = []) {
  return { type: 'object', properties, required, additionalProperties: false }
}

const PROJECT_ROOT_SCHEMA = {
  type: 'string',
  description: '目标项目绝对路径（必须是已存在的目录，例如 /path/to/project）。作业与会话数据都记在该项目的 .team/ 下。',
}

const PROVIDER_SCHEMA = {
  type: 'string',
  enum: ['claude', 'codex'],
  description: 'claude = 本机 Claude Code CLI；codex = 本机 Codex CLI。',
}

const LAUNCH_PROPERTIES = () => ({
  provider: PROVIDER_SCHEMA,
  project_root: PROJECT_ROOT_SCHEMA,
  prompt: {
    type: 'string',
    description: '任务正文（非空，最大 2MB）。长中文/多行都没问题。',
  },
  title: { type: 'string', description: '可选：会话标题（Claude 首轮生效）' },
  timeout_seconds: {
    type: 'number',
    description: `可选：硬超时秒数（Claude 为 --timeout，Codex 为 --deadline-seconds）。` +
      `省略时默认 ${DEFAULT_TIMEOUT_SECONDS} 秒（30 分钟）总超时。`,
  },
  max_tool_calls: {
    type: 'integer',
    description: '可选：工具调用上限，达到即终止进程树。',
  },
  scope_paths: {
    type: 'array',
    items: { type: 'string' },
    description: '可选：允许写入的项目相对路径/前缀（仅 Claude 生效，用于越界体检）。',
  },
})

function outputText(payload) {
  const lines = []
  const status = payload?.status || (payload?.ok ? 'ok' : 'failed')
  lines.push(`状态：${status}${payload?.provider ? ` · ${payload.provider}` : ''}` +
    `${payload?.job_id ? ` · 作业 ${payload.job_id}` : ''}`)
  if (payload?.native_job_id) lines.push(`原生作业 id：${payload.native_job_id}`)
  if (payload?.internal_job_id) lines.push(`内部作业 id：${payload.internal_job_id}`)
  if (payload?.session_id) lines.push(`会话 id：${payload.session_id}`)
  if (payload?.pid) lines.push(`进程 PID：${payload.pid}`)
  if (payload?.duration_seconds != null) lines.push(`耗时：${payload.duration_seconds} 秒`)
  if (payload?.exit_code != null) lines.push(`退出码：${payload.exit_code}`)
  if (payload?.result) {
    lines.push('', '结果：', String(payload.result))
  }
  if (payload?.message) lines.push('', `说明：${payload.message}`)
  if (payload?.error) lines.push('', `错误：${payload.error}`)
  const warnings = Array.isArray(payload?.warnings) ? payload.warnings : []
  if (warnings.length) lines.push('', '警告：', ...warnings.map((one) => `- ${one}`))
  if (payload?.log_paths) {
    lines.push('', '日志：')
    for (const [key, value] of Object.entries(payload.log_paths)) {
      lines.push(`- ${key}: ${value}`)
    }
  }
  if (payload?.progress_path) lines.push(`进度摘要：${payload.progress_path}`)
  if (Array.isArray(payload?.items)) {
    lines.push('', `会话（${payload.count ?? payload.items.length} 条）：`)
    if (!payload.items.length) lines.push('- （空）')
    for (const item of payload.items) {
      if (item.error) {
        lines.push(`- [${item.provider || '?'}] 读取失败：${item.error}`)
        continue
      }
      lines.push(
        `- [${item.provider || '?'}] ${item.session_id} · ${item.title || '(无标题)'} · ` +
        `${item.turns ?? '?'} 轮 · 更新 ${item.updated_at || item.job_started_at || '?'}` +
        `${item.job_id ? ` · 作业 ${item.job_id}（${item.job_status}）` : ''}`,
      )
    }
  }
  if (Array.isArray(payload?.errors) && payload.errors.length) {
    lines.push('', '部分读取失败：', ...payload.errors.map((one) => `- ${one}`))
  }
  return lines.join('\n')
}

// 异步调用随包 Python 作业引擎（轮询/查询/列表/停止用，不阻塞其它任务）。
function runPython(python, script, args, { cwd, timeout = SHORT_TIMEOUT_MS, env } = {}) {
  return new Promise((resolve, reject) => {
    execFile(
      python,
      [script, ...args],
      {
        cwd,
        encoding: 'utf8',
        windowsHide: true,
        timeout,
        maxBuffer: MAX_BUFFER,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1', ...(env || {}) },
      },
      (error, stdout, stderr) => {
        const text = String(stdout || '')
        let payload = null
        try {
          payload = text ? JSON.parse(text) : null
        } catch {
          payload = null
        }
        if (error && !payload) {
          const detail = String(stderr || error.message || error).trim().slice(0, 1200)
          reject(new Error(detail || 'agent_jobs.py 调用失败'))
          return
        }
        if (!payload) {
          reject(new Error('agent_jobs.py 没有返回可解析的 JSON'))
          return
        }
        resolve(payload)
      },
    )
  })
}

function findOnPath(names) {
  const dirs = String(process.env.PATH || process.env.Path || '').split(path.delimiter)
  const exts = process.platform === 'win32'
    ? ['', ...String(process.env.PATHEXT || '.EXE;.CMD;.BAT').split(';')]
    : ['']
  for (const name of names) {
    for (const dir of dirs) {
      if (!dir) continue
      for (const ext of exts) {
        const candidate = path.join(dir, name + ext.toLowerCase())
        try {
          if (statSync(candidate).isFile()) return candidate
        } catch {
          /* 下一个候选 */
        }
      }
    }
  }
  return ''
}

function resolvePython(config) {
  const given = String(config.python || process.env.PERSISTENT_AGENTS_PYTHON || '').trim()
  if (given) return given
  const found = findOnPath(process.platform === 'win32' ? ['python', 'python3'] : ['python3', 'python'])
  return found || (process.platform === 'win32' ? 'python' : 'python3')
}

// 允许根目录：配置非空时 project_root（解析符号链接后）必须等于其中之一或在其之下。
// 用 path.relative 判断，避免 D:\Proj 与 D:\Proj-evil 这种前缀同名绕过。
function normalizeAllowedRoots(config) {
  const raw = config.allowedProjectRoots
  if (raw == null) return []
  if (!Array.isArray(raw)) throw new Error('allowedProjectRoots 必须是字符串数组（绝对路径）')
  return raw.map((one) => {
    const text = String(one || '').trim()
    if (!text || !path.isAbsolute(text)) {
      throw new Error(`allowedProjectRoots 里的路径必须是绝对路径：${JSON.stringify(one)}`)
    }
    try {
      return realpathSync.native(text)
    } catch {
      throw new Error(`allowedProjectRoots 里的路径不存在：${text}`)
    }
  })
}

function withinAllowedRoot(realRoot, allowedRoots) {
  return allowedRoots.some((allowed) => {
    const rel = path.relative(allowed, realRoot)
    return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel))
  })
}

function resolveProjectRoot(args, config, allowedRoots = []) {
  const raw = String(args?.project_root || config.defaultProjectRoot || '').trim()
  if (!raw) throw new Error('缺少 project_root（且插件没有配置 defaultProjectRoot）')
  const resolved = path.resolve(raw)
  let stat
  try {
    stat = statSync(resolved)
  } catch {
    throw new Error(`project_root 不存在：${resolved}`)
  }
  if (!stat.isDirectory()) throw new Error(`project_root 不是目录：${resolved}`)
  // 用真实路径（解析符号链接）做边界检查，防止符号链接逃逸。
  let realRoot
  try {
    realRoot = realpathSync.native(resolved)
  } catch {
    throw new Error(`project_root 无法解析真实路径：${resolved}`)
  }
  if (allowedRoots.length && !withinAllowedRoot(realRoot, allowedRoots)) {
    throw new Error(`project_root 不在允许的根目录内：${realRoot}（allowedProjectRoots 限制）`)
  }
  return realRoot
}

function checkPrompt(prompt) {
  const text = String(prompt ?? '')
  if (!text.trim()) throw new Error('prompt 不能为空')
  const bytes = Buffer.byteLength(text, 'utf8')
  if (bytes > PROMPT_LIMIT_BYTES) {
    throw new Error(`prompt 超过 2MB 上限（${bytes} 字节）`)
  }
  return text
}

// 发起本次工具调用的 DSH 会话 id：原生后台任务的 owner，必须存在才能收到完成通知。
function callerSessionId(exec) {
  const raw = String(exec?.agent?.id || exec?.agent?.session?.id || exec?.sessionId || exec?.session?.id || '')
  return raw.trim()
}

function requireOwner(exec) {
  const owner = callerSessionId(exec)
  if (!owner) {
    throw new Error('当前调用没有可归属的会话，无法注册原生后台任务（完成通知需要 owner 会话）')
  }
  return owner
}

function writePromptFile(prompt) {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'dsh-persistent-agents-'))
  const file = path.join(dir, 'prompt.txt')
  writeFileSync(file, prompt, 'utf8')
  return { dir, file }
}

function cleanup(dir) {
  try {
    rmSync(dir, { recursive: true, force: true })
  } catch {
    /* 临时文件清理失败不影响结果 */
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function safeProgress(job, line) {
  try {
    job.updateProgress(line)
  } catch {
    /* 作业结算后写入会被丢弃，不影响主流程 */
  }
}

function safeAppend(job, text, channel) {
  try {
    job.append(text, channel ? { channel } : undefined)
  } catch {
    /* 同上 */
  }
}

function makeLabel(args, provider) {
  const title = String(args?.title || '').trim()
  const firstLine = String(args?.prompt || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .find(Boolean) || ''
  const raw = title || firstLine || `${provider} session`
  return raw.replace(/\s+/g, ' ').slice(0, 120) || `${provider} session`
}

function resolveMapping(nativeJobs, jobId) {
  const text = String(jobId ?? '').trim()
  if (!text) return null
  const direct = nativeJobs.get(text)
  if (direct) return direct
  for (const mapping of nativeJobs.values()) {
    if (mapping.pythonJobId === text) return mapping
  }
  return null
}

function readRecordedSessionId(projectRoot, pythonJobId) {
  try {
    const file = path.join(projectRoot, '.team', 'persistent_agent_jobs', pythonJobId, 'job.json')
    const data = JSON.parse(readFileSync(file, 'utf8'))
    return String(data?.session_id || '') || null
  } catch {
    return null
  }
}

// 续聊成功后清掉同一会话上一轮已结束的原生作业记录：只动 DSH 作业列表，
// 不删除 .team 里的结果与日志。任何失败都放弃清理，绝不影响续聊本身。
function cleanupPreviousNativeJobs({ nativeJobs, jobs, owner, provider, projectRoot, sessionId, keepNativeId }) {
  const removed = []
  if (!sessionId) return removed
  if (typeof jobs.get !== 'function' || typeof jobs.remove !== 'function') return removed
  for (const [nativeId, mapping] of [...nativeJobs]) {
    if (nativeId === keepNativeId) continue
    if (mapping.owner !== owner || mapping.provider !== provider) continue
    if (!sameDirectory(mapping.projectRoot, projectRoot)) continue
    let view
    try {
      view = jobs.get(nativeId, owner)
    } catch {
      continue
    }
    if (!view || !TERMINAL_JOB_STATUSES.has(String(view.status))) continue
    const mappedSession = mapping.sessionId || readRecordedSessionId(mapping.projectRoot, mapping.pythonJobId)
    if (mappedSession !== sessionId) continue
    try {
      jobs.remove(nativeId, owner)
      nativeJobs.delete(nativeId)
      removed.push(nativeId)
    } catch {
      /* 保留记录：清理失败不能影响续聊 */
    }
  }
  return removed
}

function unknownNativeMessage(jobId) {
  return `找不到原生作业 ${jobId || '(空)'} 的映射：它可能来自旧版本，或插件热重载后内存映射已丢失。` +
    '可用 DSH 原生 job_list / job_output 查看该作业的结果；若知道内部作业 id，也可直接用它查询。'
}

function statusWord(status) {
  return {
    completed: '完成', failed: '失败', stopped: '已停止', interrupted: '已中断',
    running: '运行中', starting: '启动中',
  }[status] || status
}

// 模型侧结果正文：走原生 jobs 的通知 / job_output，不是用户消息。
function resultText(mapping, payload, outcomeStatus) {
  const status = String(payload?.status || outcomeStatus)
  const provider = String(payload?.provider || mapping.provider)
  const lines = [`[持久会话${statusWord(status)} · ${provider} · 原生作业 ${mapping.nativeJobId}]`]
  lines.push(`provider：${provider}`)
  lines.push(`原生作业 id：${mapping.nativeJobId}`)
  lines.push(`内部作业 id：${mapping.pythonJobId}`)
  if (payload?.session_id) lines.push(`持久会话 session_id：${payload.session_id}`)
  lines.push(`状态：${status}（原生作业状态：${outcomeStatus}）`)
  if (payload?.duration_seconds != null) lines.push(`耗时：${payload.duration_seconds} 秒`)
  if (payload?.exit_code != null) lines.push(`退出码：${payload.exit_code}`)
  if (status === 'completed') {
    const result = String(payload?.result ?? '')
    if (result) {
      const capped = result.length > RESULT_MAX_CHARS
        ? result.slice(0, RESULT_MAX_CHARS) +
          `\n…（已截断，共 ${result.length} 字符；全文用 agent_session_result(job_id="${mapping.nativeJobId}") 获取）`
        : result
      lines.push('', '结果：', capped)
    } else {
      lines.push('', '（作业完成但没有结果正文；可用 agent_session_result 查看）')
    }
  } else {
    lines.push('', `错误：${payload?.error || '无详细错误'}`)
    const tail = String(payload?.stderr_tail || '').trim()
    if (tail) lines.push('', 'stderr 摘要：', tail.slice(-1500))
  }
  const logs = payload?.log_paths
  if (logs && typeof logs === 'object') {
    lines.push('', '日志：')
    for (const [key, value] of Object.entries(logs)) lines.push(`- ${key}: ${value}`)
  }
  return lines.join('\n')
}

// 只信任 Python 的终态：killed 只来自 stopped，绝不因为“发过取消请求”就伪 killed。
// 取消后 worker 实际 completed 就 completed，failed 就 failed；无法判定时上层继续等待。
function outcomeFrom(mapping, payload, cancelRequested) {
  const raw = String(payload?.status || 'failed')
  let status
  if (raw === 'completed') status = 'completed'
  else if (raw === 'stopped') status = 'killed'
  else if (raw === 'interrupted') status = 'failed'
  else status = 'failed'
  const detail = status === 'completed'
    ? `${mapping.provider} 持久会话完成`
    : status === 'killed'
      ? `持久会话已停止${cancelRequested ? '（收到取消请求）' : ''}`
      : `持久会话失败：${payload?.error || '无详细错误'}`
  const outcome = {
    status,
    detail: String(detail).slice(0, 2000),
    result: resultText(mapping, payload, status),
  }
  if (payload?.exit_code != null) outcome.exitCode = Number(payload.exit_code)
  return outcome
}

// done：异步轮询 Python 作业状态直到终态。绝不 reject，所有错误都转成 failed outcome。
function pollJob({ job, mapping, python, jobsScript, isCancelRequested }) {
  const root = mapping.projectRoot
  const pythonJobId = mapping.pythonJobId
  const failure = (message) => ({
    status: 'failed',
    detail: String(message).slice(0, 2000),
    result: `[持久会话状态未知 · ${mapping.provider} · 原生作业 ${mapping.nativeJobId}]\n` +
      `内部作业 id：${pythonJobId}\n状态：failed\n错误：${message}\n` +
      `日志目录：${root}/.team/persistent_agent_jobs/${pythonJobId}`,
  })
  const loop = async () => {
    let errors = 0
    let lastError = ''
    let cancelWaits = 0
    for (;;) {
      let snapshot
      try {
        snapshot = await runPython(python, jobsScript,
          ['status', '--project-root', root, '--job-id', pythonJobId, '--no-refresh'],
          { cwd: root })
        errors = 0
      } catch (error) {
        errors += 1
        lastError = String(error?.message || error).slice(0, 1500)
        if (errors >= MAX_CONSECUTIVE_POLL_ERRORS) {
          return failure(`连续 ${errors} 次读取作业状态失败：${lastError}`)
        }
        await sleep(POLL_INTERVAL_MS)
        continue
      }
      const status = String(snapshot?.status || '')
      if (isCancelRequested() && ACTIVE_STATUSES.has(status)) {
        // 已请求取消但 Python 还是 running：说明 stop 没有成功（进程仍在）。
        // 不伪造 killed，也不永远卡住：定期重试 stop，直到 Python 写入真实终态。
        cancelWaits += 1
        if (cancelWaits % CANCEL_RETRY_POLLS === 0) {
          safeProgress(job, '停止未生效，正在重试…')
          void runPython(python, jobsScript,
            ['stop', '--project-root', root, '--job-id', pythonJobId],
            { cwd: root, timeout: STOP_TIMEOUT_MS })
            // stop 未成功时以非零 ok 返回但仍会 resolve：要如实记录，不能当成已停止。
            .then((stopped) => safeAppend(job,
              `${stopped?.ok ? '重试停止成功' : '重试停止未成功'}：${stopped?.status || 'unknown'}` +
              `${stopped?.message ? ` · ${stopped.message}` : ''}`, stopped?.ok ? 'log' : 'stderr'))
            .catch((error) => safeAppend(job,
              `重试停止失败（作业可能仍在运行）：${String(error?.message || error)}`, 'stderr'))
        }
        safeProgress(job, '正在停止…')
        await sleep(POLL_INTERVAL_MS)
        continue
      }
      if (ACTIVE_STATUSES.has(status) && snapshot?.process_alive !== false) {
        safeProgress(job, `运行中 · ${mapping.provider}${snapshot?.session_id ? ` · ${snapshot.session_id}` : ''}`)
        await sleep(POLL_INTERVAL_MS)
        continue
      }
      // 进程已退出或快照非运行态：完整刷新一次，用刷新后的终态与结果结算。
      let final = snapshot
      try {
        final = await runPython(python, jobsScript,
          ['result', '--project-root', root, '--job-id', pythonJobId,
            '--max-chars', String(RESULT_MAX_CHARS)],
          { cwd: root })
      } catch {
        /* 刷新失败：下一轮再试 */
      }
      const finalStatus = String(final?.status || '')
      if (ACTIVE_STATUSES.has(finalStatus) && final?.process_alive !== false) {
        await sleep(POLL_INTERVAL_MS)
        continue
      }
      return outcomeFrom(mapping, final, isCancelRequested())
    }
  }
  return loop().catch((error) => failure(String(error?.message || error)))
}

export function apply(ctx, config = {}) {
  const here = path.dirname(fileURLToPath(import.meta.url))
  const packageRoot = path.resolve(here, '..')
  const python = resolvePython(config)
  const jobsScript = path.join(packageRoot, 'python', 'agent_jobs.py')
  const registry = typeof ctx.get === 'function' ? ctx.get('tools') : ctx.tools
  if (!registry?.register) throw new Error('dsh-persistent-agents: tools 服务不可用')
  const jobs = (typeof ctx.get === 'function' ? ctx.get('jobs') : undefined) || ctx.jobs
  if (!jobs?.start || !jobs?.kill) {
    throw new Error('dsh-persistent-agents: jobs 服务不可用（需要 DSH 原生后台任务服务 dsh-jobs / dsh-tool-jobs）')
  }
  // 原生 job id → 本插件作业信息（MVP 内存映射；HMR 后旧原生作业仍由 DSH 管理）。
  const nativeJobs = new Map()
  // 权限边界：配置了 allowedProjectRoots 就严格限制所有工具入口；未配置保持兼容但不推荐。
  const allowedRoots = normalizeAllowedRoots(config)

  const rootField = config.defaultProjectRoot
    ? { ...PROJECT_ROOT_SCHEMA, description: `${PROJECT_ROOT_SCHEMA.description} 省略时默认 ${config.defaultProjectRoot}。` }
    : PROJECT_ROOT_SCHEMA
  const requiredWith = (fields) => (config.defaultProjectRoot
    ? fields.filter((field) => field !== 'project_root')
    : fields)

  const commonArgs = (args) => {
    const projectRoot = resolveProjectRoot(args, config, allowedRoots)
    const out = ['--project-root', projectRoot]
    if (args.provider) out.push('--provider', String(args.provider))
    return out
  }

  // 在 spawn 之前就确定 Python 作业 id：即使启动输出损坏/超时，也能据此兜底停止已起的 worker。
  const reserveJobId = () => `n${Date.now().toString(36)}-${randomBytes(4).toString('hex')}`

  // 启动失败后的兜底清理：同步调用 agent_jobs.py stop（最多重试一次，窗口隐藏、有超时）。
  // 返回 { cleaned, detail }；cleaned 只在底层确认已停止/终态时为 true。
  const stopReservedJob = (projectRoot, jobId, reserved) => {
    const jid = String(jobId || '')
    // 非法 id 不可能对应任何作业目录（Python 同样会拒绝）：不浪费两次 stop。
    if (!JOB_ID_RE.test(jid) || jid.includes('..')) {
      return { cleaned: true, nothingStarted: true, detail: `非法作业 id：${jid}` }
    }
    let last = null
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const done = spawnSync(python,
        [jobsScript, 'stop', '--project-root', projectRoot, '--job-id', jid],
        {
          cwd: projectRoot,
          encoding: 'utf8',
          windowsHide: true,
          timeout: STOP_CLEANUP_TIMEOUT_MS,
          maxBuffer: MAX_BUFFER,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
        })
      const stdout = String(done.stdout || '')
      let payload = null
      try {
        payload = stdout ? JSON.parse(stdout) : null
      } catch {
        payload = null
      }
      const errorText = String(payload?.error || done.error?.message || done.stderr || '').trim()
      if (!payload) {
        last = { cleaned: false, detail: errorText || 'stop 没有返回可解析的 JSON' }
        continue
      }
      // 调用方预留的 id 但目录从未创建：说明 worker 根本没起来，无需误报泄漏。
      if (!reserved && /作业不存在/.test(errorText)) {
        return { cleaned: true, nothingStarted: true, detail: errorText }
      }
      const status = String(payload.status || '')
      // 底层 stop 在进程仍在时会返回 stopped + ok:false + error：必须当作未清理。
      if (status === 'stopped' && payload.ok === true) {
        return { cleaned: true, detail: payload.message || status }
      }
      if (['completed', 'failed', 'interrupted'].includes(status)) {
        return { cleaned: true, detail: payload.message || status }
      }
      last = { cleaned: false, detail: errorText || payload.message || `停止后状态仍为 ${status || 'unknown'}` }
    }
    return last || { cleaned: false, detail: '未知原因' }
  }

  // 同步启动 Python 作业（只负责起 detached 持久进程，通常 <1s），解析它的 JSON。
  // 任何失败（包括 worker 已起但输出损坏/超时）都会先兜底停止预留的作业，再把可读错误抛出。
  const spawnLaunch = (args, mode, projectRoot, promptFile) => {
    const provider = String(args.provider || '')
    // 测试注入点：只从插件配置读取（工具参数无法控制），默认每次预留新 id。
    const jobId = String(config.reserveJobId || reserveJobId())
    const argv = [jobsScript, mode, '--provider', provider,
      '--project-root', projectRoot, '--prompt-file', promptFile, '--job-id', jobId]
    if (mode === 'resume') argv.push('--session-id', String(args.session_id || '').trim())
    if (args.title) argv.push('--title', String(args.title))
    if (args.timeout_seconds != null) argv.push('--timeout-seconds', String(args.timeout_seconds))
    if (args.max_tool_calls != null) argv.push('--max-tool-calls', String(args.max_tool_calls))
    for (const scope of Array.isArray(args.scope_paths) ? args.scope_paths : []) {
      argv.push('--scope-paths', String(scope))
    }
    let done = null
    try {
      done = spawnSync(python, argv, {
        cwd: projectRoot,
        encoding: 'utf8',
        windowsHide: true,
        timeout: START_TIMEOUT_MS,
        maxBuffer: MAX_BUFFER,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
      })
    } catch (error) {
      // spawnSync 同步抛错：进程没有起来，没有 worker 可清理。
      throw preSpawnError(`启动进程出错：${error?.message || error}`)
    }
    const stdout = String(done?.stdout || '')
    let payload = null
    try {
      payload = stdout ? JSON.parse(stdout) : null
    } catch {
      payload = null
    }
    // spawn 本身失败（ENOENT/EACCES 等）且没有任何输出：Python 根本没运行，不可能有 worker。
    if (done?.error && !stdout.trim() && !String(done?.stderr || '').trim()) {
      const code = done.error.code ? `（${done.error.code}）` : ''
      throw preSpawnError(`启动进程失败${code}：${done.error.message || done.error}`)
    }
    let failure = null
    if (done?.error) failure = `启动进程失败：${done.error.message || done.error}`
    else if (!payload) failure = String(done?.stderr || '').trim().slice(0, 1200) || 'agent_jobs.py 没有返回可解析的 JSON'
    else if (!payload.job_id) failure = payload.error || '没有返回 job_id'
    else if (payload.status && !ACTIVE_STATUSES.has(String(payload.status))) {
      failure = payload.error || `作业状态 ${payload.status}`
    }
    // 到这里 Python 已经跑过：worker 可能已启动，必须兜底停止后再报错。
    if (failure) throw cleanupLaunchError(projectRoot, jobId, failure)
    return payload
  }

  // 启动前就明确失败：没有 worker，不要误报“可能仍有后台进程”。
  const preSpawnError = (failure) => {
    const error = new Error(`启动后台会话失败：${failure}（未启动任何后台进程）`)
    error[CLEANUP_HANDLED] = true
    return error
  }

  // 启动 worker 之后才发现的失败：必须停止它，错误文本说明是否已清理。
  const cleanupLaunchError = (projectRoot, jobId, failure) => {
    // 预留 id 意味着可能已建目录/已起 worker：按“可能已启动”处理（reserved=true）。
    const stopped = stopReservedJob(projectRoot, jobId, true)
    const error = stopped.cleaned
      ? new Error(`启动后台会话失败且已清理后台进程：${failure}（作业 ${jobId}）`)
      : new Error(`启动后台会话失败，可能仍有后台进程：${failure}（作业 ${jobId}；` +
        `兜底停止未确认：${stopped.detail}；请检查 .team/persistent_agent_jobs/${jobId} 并手动停止）`)
    error[CLEANUP_HANDLED] = true
    return error
  }

  const launch = (args, mode, exec) => {
    checkPrompt(args?.prompt)
    const projectRoot = resolveProjectRoot(args, config, allowedRoots)
    const owner = requireOwner(exec)
    const provider = String(args.provider || '')
    if (mode === 'resume' && !String(args.session_id || '').trim()) {
      throw new Error('resume 需要 session_id')
    }
    const label = makeLabel(args, provider)
    const { dir, file } = writePromptFile(String(args.prompt))
    try {
      let payload = null
      const nativeId = jobs.start({
        kind: provider,
        label,
        owner,
        run(job) {
          payload = spawnLaunch(args, mode, projectRoot, file)
          const pythonJobId = String(payload.job_id)
          try {
            const mapping = {
              nativeJobId: job.id,
              pythonJobId,
              projectRoot,
              provider,
              owner,
              sessionId: payload.session_id || null,
              startedAt: new Date().toISOString(),
            }
            nativeJobs.set(job.id, mapping)
            safeProgress(job, `运行中 · ${provider} · ${mapping.pythonJobId}`)
            const cancelFlag = { requested: false }
            const cancel = (reason) => {
              if (cancelFlag.requested) return
              cancelFlag.requested = true
              safeProgress(job, '正在停止…')
              // 异步请求 Python 停止，绝不阻塞 cancel；done 等到真实终态才结算。
              void runPython(python, jobsScript,
                ['stop', '--project-root', projectRoot, '--job-id', mapping.pythonJobId],
                { cwd: projectRoot, timeout: STOP_TIMEOUT_MS })
                .then((stopped) => safeAppend(job,
                  `停止请求已处理：${stopped?.status || 'unknown'}${reason ? `（${reason}）` : ''}` +
                  `${stopped?.message ? ` · ${stopped.message}` : ''}`, 'log'))
                .catch((error) => safeAppend(job,
                  `停止请求失败（作业可能仍在运行）：${String(error?.message || error)}`, 'stderr'))
            }
            const done = pollJob({
              job, mapping, python, jobsScript,
              isCancelRequested: () => cancelFlag.requested,
            })
            return { cancel, done }
          } catch (error) {
            // worker 已启动但后续同步步骤失败：绝不能把无主进程留在后台。
            nativeJobs.delete(job.id)
            const stopped = stopReservedJob(projectRoot, pythonJobId, true)
            const wrapped = new Error(stopped.cleaned
              ? `启动后台会话失败且已清理后台进程：${error?.message || error}（作业 ${pythonJobId}）`
              : `启动后台会话失败，可能仍有后台进程：${error?.message || error}（作业 ${pythonJobId}；` +
                `兜底停止未确认：${stopped.detail}；请手动停止）`)
            wrapped[CLEANUP_HANDLED] = true
            throw wrapped
          }
        },
      })
      payload.job_id = String(nativeId)            // 主 id：DSH 原生后台作业 id
      payload.internal_job_id = mappingOrNull(nativeJobs, nativeId)?.pythonJobId
      payload.native_job_id = String(nativeId)
      const cleaned = mode === 'resume'
        ? cleanupPreviousNativeJobs({
          nativeJobs, jobs, owner, provider, projectRoot,
          sessionId: String(args.session_id).trim(),
          keepNativeId: String(nativeId),
        })
        : []
      payload.message = '作业已作为 DSH 原生后台任务启动；完成后由 DSH 后台任务自动通知' +
        '（不是用户消息），可用原生 job_output 或 agent_session_result 取结果。' +
        (cleaned.length ? `；已清理同一会话上一轮的原生作业记录：${cleaned.join('、')}` : '')
      return { text: outputText(payload) }
    } finally {
      cleanup(dir)
    }
  }

  const tools = [
    {
      name: 'agent_session_start',
      description:
        '仅在先用 agent_session_list 确认没有「合适且空闲」的已有会话（旧会话都在忙或确实不可用）时才调用；否则优先用 agent_session_resume 继续已有会话。' +
        '异步启动一个新的持久会话作业（Claude Code CLI 或 Codex CLI），注册为 DSH 原生后台任务并立即返回原生 job_id 与 running 状态，不等待任务完成。' +
        '完成后由 DSH 后台任务自动通知（不是用户消息），无需轮询值守；也可用原生 job_output / job_kill 或 agent_session_status / agent_session_result 查看。' +
        'provider：claude=Claude Code CLI，codex=Codex CLI。',
      parameters: schema({ ...LAUNCH_PROPERTIES(), project_root: rootField },
        requiredWith(['provider', 'project_root', 'prompt'])),
      output: OUTPUT,
      execute(args, exec) {
        return launch(args, 'start', exec)
      },
    },
    {
      name: 'agent_session_resume',
      description:
        '优先于 agent_session_start：已有会话对口且空闲时，用它继续该会话。' +
        '异步恢复一个已有的持久会话（Claude 用会话 UUID，Codex 用 thread id）并执行新任务，注册为 DSH 原生后台任务并立即返回原生 job_id 与 running 状态。' +
        '完成后由 DSH 后台任务自动通知（不是用户消息）；也可用原生 job_output / job_kill 或 agent_session_status / agent_session_result 查看。无效的 session_id 会得到可读的失败说明。',
      parameters: schema({
        ...LAUNCH_PROPERTIES(),
        project_root: rootField,
        session_id: { type: 'string', description: '要恢复的会话 id（Claude UUID 或 Codex thread id）' },
      }, requiredWith(['provider', 'project_root', 'session_id', 'prompt'])),
      output: OUTPUT,
      execute(args, exec) {
        return launch(args, 'resume', exec)
      },
    },
    {
      name: 'agent_session_status',
      description:
        '快速查询作业状态：status、provider、session_id、pid、开始/结束时间、耗时、exit_code、error、日志与进度路径。' +
        '接受 start/resume 返回的原生 job_id（也兼容内部作业 id）；不会返回完整长文本（结果请用 agent_session_result）。' +
        '进程退出后会自动解析封装脚本的最终 JSON 并更新作业状态。',
      parameters: schema({
        project_root: rootField,
        job_id: { type: 'string', description: 'start/resume 返回的原生 job_id（或内部作业 id）' },
      }, requiredWith(['project_root', 'job_id'])),
      output: OUTPUT,
      async execute(args) {
        const requestedRoot = resolveProjectRoot(args, config, allowedRoots)
        const mapping = resolveMapping(nativeJobs, args.job_id)
        if (!mapping) throw new Error(unknownNativeMessage(args.job_id))
        if (!sameDirectory(mapping.projectRoot, requestedRoot)) {
          throw new Error(`project_root 与该作业所属项目不一致：${requestedRoot}`)
        }
        const payload = await runPython(python, jobsScript,
          ['status', '--project-root', mapping.projectRoot, '--job-id', mapping.pythonJobId],
          { cwd: mapping.projectRoot })
        payload.native_job_id = mapping.nativeJobId
        return { text: outputText(payload) }
      },
    },
    {
      name: 'agent_session_result',
      description:
        '取作业最终结果：仍在运行会返回 running（可看 progress 摘要路径）；结束则返回 status、exit_code、session_id、结果文本、' +
        'error、warnings 与预算使用情况。接受原生 job_id（也兼容内部作业 id）；失败会给可读原因和日志路径，日志不会静默丢失。',
      parameters: schema({
        project_root: rootField,
        job_id: { type: 'string', description: 'start/resume 返回的原生 job_id（或内部作业 id）' },
      }, requiredWith(['project_root', 'job_id'])),
      output: OUTPUT,
      async execute(args) {
        const requestedRoot = resolveProjectRoot(args, config, allowedRoots)
        const mapping = resolveMapping(nativeJobs, args.job_id)
        if (!mapping) throw new Error(unknownNativeMessage(args.job_id))
        if (!sameDirectory(mapping.projectRoot, requestedRoot)) {
          throw new Error(`project_root 与该作业所属项目不一致：${requestedRoot}`)
        }
        const payload = await runPython(python, jobsScript,
          ['result', '--project-root', mapping.projectRoot, '--job-id', mapping.pythonJobId,
            '--max-chars', String(RESULT_MAX_CHARS)],
          { cwd: mapping.projectRoot })
        payload.native_job_id = mapping.nativeJobId
        return { text: outputText(payload) }
      },
    },
    {
      name: 'agent_session_list',
      description:
        '在 agent_session_start 之前先调用它找已有会话：用每条的 job_status 判断忙闲（running/starting 为忙，其余为空闲或未运行）。' +
        '列出目标项目里已有的持久会话（复用封装脚本的只读列表），并附带已知的最新作业状态；provider 省略时合并 Claude 与 Codex，' +
        '按最新在前，最多约 20 条。只读，不会启动任何任务。',
      parameters: schema({
        project_root: rootField,
        provider: { ...PROVIDER_SCHEMA, description: '可选：只列某一种；省略合并两种。' },
      }, requiredWith(['project_root'])),
      output: OUTPUT,
      async execute(args) {
        const projectRoot = resolveProjectRoot(args, config, allowedRoots)
        const argv = ['list', '--project-root', projectRoot, '--limit', '20']
        if (args.provider) argv.push('--provider', String(args.provider))
        const payload = await runPython(python, jobsScript, argv,
          { cwd: projectRoot, timeout: LONG_TIMEOUT_MS })
        return { text: outputText(payload) }
      },
    },
    {
      name: 'agent_session_stop',
      description:
        '停止一个运行中的原生后台作业：对 start/resume 返回的原生 job_id 调用 DSH 原生 job_kill 语义（ctx.jobs.kill），' +
        '由 DSH 触发取消钩子并异步终止底层进程树。已结束的作业会得到幂等的状态说明；不会绕过原生作业直接杀进程。',
      parameters: schema({
        project_root: rootField,
        job_id: { type: 'string', description: '要停止的原生 job_id（或内部作业 id）' },
        reason: { type: 'string', description: '可选：停止原因，会记录并转发给作业。' },
      }, requiredWith(['project_root', 'job_id'])),
      output: OUTPUT,
      async execute(args, exec) {
        const owner = requireOwner(exec)
        const requestedRoot = resolveProjectRoot(args, config, allowedRoots)
        const given = String(args.job_id || '').trim()
        if (!given) throw new Error('缺少 job_id')
        const mapping = resolveMapping(nativeJobs, given)
        if (mapping && !sameDirectory(mapping.projectRoot, requestedRoot)) {
          throw new Error(`project_root 与该作业所属项目不一致：${requestedRoot}`)
        }
        const nativeId = mapping?.nativeJobId || given
        const reason = args.reason ? String(args.reason) : 'agent_session_stop'
        const outcome = jobs.kill(nativeId, owner, reason)
        const lines = [`原生后台作业：${nativeId}`]
        if (mapping) {
          lines.push(`provider：${mapping.provider}`)
          lines.push(`内部作业 id：${mapping.pythonJobId}`)
        }
        if (outcome === 'requested') {
          lines.push('结果：已请求停止（cancellation-requested）')
          lines.push('说明：DSH 会在作业真正停止后把它结算为 killed；可继续用原生 job_output 查看。')
        } else {
          lines.push('结果：作业已结束，无需停止（already-finished，幂等）')
        }
        return { text: lines.join('\n') }
      },
    },
  ]

  for (const definition of tools) registry.register(definition)
}

function mappingOrNull(nativeJobs, nativeId) {
  return nativeJobs.get(String(nativeId)) || null
}

function sameDirectory(a, b) {
  const left = path.resolve(String(a || ''))
  const right = path.resolve(String(b || ''))
  return process.platform === 'win32'
    ? left.toLowerCase() === right.toLowerCase()
    : left === right
}

// 导出的常量给自检/测试用（不影响 DSH 加载）。
export const toolNames = TOOL_NAMES

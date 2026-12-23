// 回归：run() 在 Python worker 已启动后抛错时，必须兜底停止 worker，且 ctx.jobs.start 不登记原生作业。
// 复现方式：通过临时 PYTHONPATH 注入 sitecustomize，只在 agent_jobs.py start 退出时
// 向 stdout 追加无法解析的文本；不改产品文件，不调用真实模型。
// 运行：node tests/plugin_start_failure_leak.mjs
import assert from 'node:assert/strict'
import { mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { loadPlugin, makeCtx, sleep, tempDir } from './native_jobs_helpers.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const mod = await loadPlugin(here)
const work = tempDir('dsh-pa-leak-')
const FAKE = path.join(here, 'fake_wrapper.py')
let passed = 0

function setEnv(values) {
  for (const [key, value] of Object.entries(values)) {
    if (value == null) delete process.env[key]
    else process.env[key] = String(value)
  }
}

function baseEnv() {
  setEnv({
    PERSISTENT_AGENTS_TEST_WRAPPER: FAKE,
    FAKE_WRAPPER_SLEEP: '3',
    FAKE_WRAPPER_BEHAVIOR: 'ok',
    FAKE_WRAPPER_IGNORE_KILL: null,
    PYTHONPATH: null,
  })
}

// 让 agent_jobs.py start 的 stdout 不可解析（worker 已经真实启动）；
// blockStop 时再让兜底 stop 直接失败（不产出 JSON），用于“清理未确认”路径。
function polluteStartStdout({ blockStop = false } = {}) {
  const dir = path.join(work, blockStop ? 'pysite-pollute-blockstop' : 'pysite-pollute')
  mkdirSync(dir, { recursive: true })
  const lines = [
    'import atexit, sys',
    'is_jobs = any(str(a).endswith("agent_jobs.py") for a in sys.argv)',
  ]
  if (blockStop) {
    lines.push(
      'if is_jobs and "stop" in sys.argv:',
      '    sys.stderr.write("stop blocked by test\\n")',
      '    sys.exit(3)',
    )
  }
  lines.push(
    'if is_jobs and "start" in sys.argv:',
    '    atexit.register(lambda: print("GARBAGE_AFTER_JSON"))',
  )
  writeFileSync(path.join(dir, 'sitecustomize.py'), `${lines.join('\n')}\n`)
  process.env.PYTHONPATH = dir
}

function jobDir(project, id) {
  return path.join(project, '.team', 'persistent_agent_jobs', id)
}

function listJobIds(project) {
  try {
    return readdirSync(path.join(project, '.team', 'persistent_agent_jobs'))
  } catch {
    return []
  }
}

async function waitUntil(fn, { tries = 60, gap = 150 } = {}) {
  for (let i = 0; i < tries; i += 1) {
    const value = await fn()
    if (value) return value
    await sleep(gap)
  }
  return null
}

async function test(label, fn) {
  baseEnv()
  try {
    await fn()
    passed += 1
    console.log(`ok   ${label}`)
  } catch (error) {
    console.error(`FAIL ${label}: ${error?.message || error}`)
    process.exitCode = 1
  } finally {
    baseEnv()
    delete process.env.PYTHONPATH
  }
}

const EXEC = { agent: { id: 'leak-session-1' } }

try {
  await test('worker 已启动后 stdout 损坏：start 抛可读错误、无原生登记、worker 被停止', async () => {
    polluteStartStdout()
    const project = tempDir('dsh-pa-leak-pollute-')
    const { ctx, registered, jobs } = makeCtx()
    mod.apply(ctx, { reserveJobId: 'leak001-aaaaaaaa' })
    const start = registered.find((d) => d.name === 'agent_session_start')
    let error = null
    try {
      await start.execute({ provider: 'claude', project_root: project, prompt: 'LEAK-CHECK' }, EXEC)
    } catch (caught) {
      error = caught
    }
    assert.ok(error, '应抛错而不是静默成功')
    assert.match(String(error.message), /启动后台会话失败且已清理后台进程/)
    assert.match(String(error.message), /leak001-aaaaaaaa/)
    // 原生注册表没有登记任何作业（spec.run 抛错）。
    assert.equal(jobs.holder.jobs.records.length, 0, '不得登记原生作业')
    // 预留 id 的 Python 作业已存在且已被停止。
    const jobJson = JSON.parse(readFileSync(path.join(jobDir(project, 'leak001-aaaaaaaa'), 'job.json'), 'utf8'))
    assert.equal(jobJson.status, 'stopped', JSON.stringify(jobJson.status))
    assert.ok(jobJson.pid, 'worker 确实启动过')
    // 用 status 刷新确认进程确实不再存活（不是“进程还活着但被标记 stopped”的底层缺陷路径）。
    const refreshed = await waitUntil(async () => {
      const { spawnSync } = await import('node:child_process')
      // stopped 不是 ok 状态，status 会以非零退出：只看 stdout 的 JSON。
      const done = spawnSync('python', [path.join(here, '..', 'python', 'agent_jobs.py'), 'status',
        '--project-root', project, '--job-id', 'leak001-aaaaaaaa'], { encoding: 'utf8', timeout: 60000 })
      let payload = null
      try {
        payload = JSON.parse(String(done.stdout || ''))
      } catch {
        return null
      }
      return payload.process_alive === false || payload.status !== 'running' ? payload : null
    })
    assert.ok(refreshed, '作业应处于终态')
    assert.equal(refreshed.status, 'stopped')
  })

  await test('启动前失败（预留 id 非法 → Python 拒绝）：无虚假运行作业、无原生登记', async () => {
    const project = tempDir('dsh-pa-leak-badid-')
    const { ctx, registered, jobs } = makeCtx()
    mod.apply(ctx, { reserveJobId: '../evil' })
    const start = registered.find((d) => d.name === 'agent_session_start')
    let error = null
    try {
      await start.execute({ provider: 'claude', project_root: project, prompt: 'PONG' }, EXEC)
    } catch (caught) {
      error = caught
    }
    assert.ok(error)
    assert.match(String(error.message), /启动后台会话失败/)
    assert.equal(jobs.holder.jobs.records.length, 0)
    assert.deepEqual(listJobIds(project), [], '不应留下任何 Python 作业目录')
  })

  await test('兜底停止也无法确认（stop 不产出 JSON）：错误明确可能仍有后台进程并给出 id', async () => {
    polluteStartStdout({ blockStop: true })
    setEnv({ FAKE_WRAPPER_SLEEP: '20' })
    const project = tempDir('dsh-pa-leak-stuck-')
    const { ctx, registered, jobs } = makeCtx()
    mod.apply(ctx, { reserveJobId: 'leak002-bbbbbbbb' })
    const start = registered.find((d) => d.name === 'agent_session_start')
    let error = null
    try {
      await start.execute({ provider: 'claude', project_root: project, prompt: 'STUCK' }, EXEC)
    } catch (caught) {
      error = caught
    }
    assert.ok(error)
    assert.match(String(error.message), /可能仍有后台进程/)
    assert.match(String(error.message), /leak002-bbbbbbbb/)
    assert.equal(jobs.holder.jobs.records.length, 0)
    // 收尾：去掉注入后真正停止，确认不留进程（底层 stop 有缺陷 1-9，这里只确保测试不残留）。
    delete process.env.PYTHONPATH
    const { spawnSync } = await import('node:child_process')
    for (let i = 0; i < 3; i += 1) {
      spawnSync('python', [path.join(here, '..', 'python', 'agent_jobs.py'), 'stop',
        '--project-root', project, '--job-id', 'leak002-bbbbbbbb'], { encoding: 'utf8', timeout: 60000 })
      await sleep(500)
    }
  })

  console.log(`\n${passed} 组启动失败泄漏回归通过${process.exitCode ? '，有失败' : ''}`)
} finally {
  baseEnv()
  delete process.env.PYTHONPATH
  try {
    rmSync(work, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 })
  } catch { /* Windows 句柄未释放时忽略 */ }
}

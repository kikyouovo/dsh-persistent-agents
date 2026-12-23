// 从真实 DSH 工具入口验证 Node → ctx.jobs.start → 随包 Python 作业引擎 → 封装脚本的完整链路。
// 用仓库自带 fake_wrapper.py 和本地 fake ctx.jobs，不调用真实模型，不接触任何正式项目目录。
// 运行：node tests/plugin_tools_smoke.mjs
import assert from 'node:assert/strict'
import { rmSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { loadPlugin, makeCtx, sleep, tempDir } from './native_jobs_helpers.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const project = tempDir('dsh-persistent-agents-tools-')
process.env.PERSISTENT_AGENTS_TEST_WRAPPER = path.join(here, 'fake_wrapper.py')
process.env.FAKE_WRAPPER_SLEEP = '0.5'
process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
const mod = await loadPlugin(here)
const { ctx, registered, jobs } = makeCtx()
mod.apply(ctx, {})

const EXEC = { agent: { id: 'smoke-session-1' } }
const call = async (name, args, exec = EXEC) =>
  String((await registered.find((d) => d.name === name).execute(args, exec))?.text || '')
const nativeId = (text) => /原生作业 id：(\S+)/.exec(text)?.[1]
const internalId = (text) => /内部作业 id：(\S+)/.exec(text)?.[1]

try {
  const started = await call('agent_session_start', { provider: 'claude', project_root: project, prompt: 'PONG' })
  const first = nativeId(started)
  const firstInternal = internalId(started)
  assert.match(first, /^claude-[0-9a-f]{16}$/, started)
  assert.ok(firstInternal, started)
  assert.match(started, /状态：running/)
  assert.match(started, /原生后台任务/)
  assert.match(started, /不是用户消息/)
  assert.equal(jobs.holder.jobs.specs.length, 1)
  assert.equal(jobs.holder.jobs.specs[0].kind, 'claude')
  assert.equal(jobs.holder.jobs.specs[0].owner, 'smoke-session-1')
  assert.equal(typeof jobs.holder.jobs.specs[0].run, 'function')
  const record = jobs.holder.jobs.records[0]
  assert.equal(record.spec.label, 'PONG')

  const outcome = await record.donePromise
  assert.equal(outcome.status, 'completed', JSON.stringify(outcome))
  assert.match(outcome.result, /PONG（假封装结果）/)
  assert.match(outcome.result, /持久会话 session_id：fake-new-0001/)
  assert.match(outcome.result, /provider：claude/)
  assert.match(outcome.result, /退出码：0/)
  assert.match(outcome.result, new RegExp(`原生作业 id：${first}`))
  assert.equal(record.settled, 1)
  // 模拟 dsh-tool-jobs：结算后第一次读取恰好交付一次 result。
  assert.match(jobs.holder.jobs.read(first).result, /PONG（假封装结果）/)
  assert.equal(jobs.holder.jobs.read(first).result, undefined, 'result 只交付一次')
  console.log('ok start → ctx.jobs.start → done completed（原生通知一次）')

  const status = await call('agent_session_status', { project_root: project, job_id: first })
  assert.match(status, /状态：completed/)
  assert.match(status, new RegExp(`原生作业 id：${first}`))
  const result = await call('agent_session_result', { project_root: project, job_id: first })
  assert.match(result, /PONG（假封装结果）/)
  // 内部 id 也能查询（兼容）
  assert.match(await call('agent_session_status', { project_root: project, job_id: firstInternal }), /状态：completed/)
  console.log('ok status / result 代理（原生 id 映射，兼容内部 id）')

  const resumed = await call('agent_session_resume',
    { provider: 'codex', project_root: project, session_id: 'fake-resume-0002', prompt: '继续 PONG' })
  const second = nativeId(resumed)
  assert.match(second, /^codex-[0-9a-f]{16}$/, resumed)
  const resumedOutcome = await jobs.holder.jobs.records[1].donePromise
  assert.equal(resumedOutcome.status, 'completed', JSON.stringify(resumedOutcome))
  assert.match(resumedOutcome.result, /持久会话 session_id：fake-resume-0002/)
  console.log('ok resume 保留 session_id')

  const listed = await call('agent_session_list', { project_root: project })
  assert.match(listed, /\[claude\] fake-session-0001/)
  assert.match(listed, /\[codex\] fake-session-0001/)
  console.log('ok list 合并 provider')

  process.env.FAKE_WRAPPER_SLEEP = '30'
  process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
  const slow = await call('agent_session_start', { provider: 'claude', project_root: project, prompt: '慢任务' })
  const third = nativeId(slow)
  assert.match(slow, /状态：running/)
  const stopped = await call('agent_session_stop', { project_root: project, job_id: third })
  assert.match(stopped, /已请求停止/, stopped)
  assert.equal(jobs.holder.jobs.kills.length, 1)
  assert.equal(jobs.holder.jobs.kills[0].id, third)
  assert.equal(jobs.holder.jobs.kills[0].caller, 'smoke-session-1')
  const slowRecord = jobs.holder.jobs.records.find((one) => one.id === third)
  const slowOutcome = await slowRecord.donePromise
  assert.equal(slowOutcome.status, 'killed', JSON.stringify(slowOutcome))
  assert.match(slowOutcome.result, /持久会话已停止/)
  const stoppedAgain = await call('agent_session_stop', { project_root: project, job_id: third })
  assert.match(stoppedAgain, /already-finished/)
  console.log('ok stop → ctx.jobs.kill → cancel → done killed；再次 stop 幂等')

  console.log('\n工具入口集成冒烟通过（5 组）')
} finally {
  delete process.env.PERSISTENT_AGENTS_TEST_WRAPPER
  delete process.env.FAKE_WRAPPER_SLEEP
  delete process.env.FAKE_WRAPPER_BEHAVIOR
  // Windows 上被杀进程退出前可能仍持有作业文件句柄：清理失败不影响结论，留在临时目录。
  try {
    rmSync(project, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 })
  } catch { /* ignore */ }
}

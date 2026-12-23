// 原生后台任务生命周期自检（替代旧的自动回执测试）：
// 真实工具入口 + 随包 Python 引擎 + fake_wrapper.py + 本地 fake ctx.jobs。
// 不提供 sessionController，验证完成通知只走 DSH 原生 jobs 通道；不调用真实模型。
// 运行：node tests/plugin_native_jobs.mjs
import assert from 'node:assert/strict'
import { rmSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { loadPlugin, makeCtx, sleep, tempDir } from './native_jobs_helpers.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const mod = await loadPlugin(here)
const work = tempDir('dsh-persistent-agents-native-')
let passed = 0
const cleanups = []

process.env.PERSISTENT_AGENTS_TEST_WRAPPER = path.join(here, 'fake_wrapper.py')

function newEnv(name) {
  const project = tempDir(`dsh-pa-${name}-`)
  const { ctx, registered, jobs } = makeCtx()
  mod.apply(ctx, {})
  const call = async (tool, args, exec) =>
    String((await registered.find((d) => d.name === tool).execute(args, exec))?.text || '')
  // Windows 上被杀进程退出前可能仍持有作业文件句柄：清理失败不影响结论。
  cleanups.push(() => {
    try {
      rmSync(project, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 })
    } catch { /* ignore */ }
  })
  return { project, registered, jobs, call }
}

async function test(label, fn) {
  try {
    await fn()
    passed += 1
    console.log(`ok   ${label}`)
  } catch (error) {
    console.error(`FAIL ${label}: ${error?.message || error}`)
    process.exitCode = 1
  }
}

const EXEC = { agent: { id: 'native-session-1' } }
const nativeId = (text) => /原生作业 id：(\S+)/.exec(text)?.[1]

try {
  await test('成功作业：start 立即返回，ctx.jobs.start 收到 kind/label/owner/run，done 完成且只结算一次', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '0.5'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    const { project, call, jobs } = newEnv('success')
    const started = await call('agent_session_start',
      { provider: 'claude', project_root: project, prompt: 'PONG', title: '冒烟标题' }, EXEC)
    const id = nativeId(started)
    assert.ok(id, started)
    assert.match(id, /^claude-[0-9a-f]{16}$/)
    assert.match(started, /状态：running/)
    assert.match(started, /原生后台任务/)
    assert.equal(jobs.specs.length, 1)
    const spec = jobs.specs[0]
    assert.equal(spec.kind, 'claude')
    assert.equal(spec.label, '冒烟标题')
    assert.equal(spec.owner, 'native-session-1')
    assert.equal(typeof spec.run, 'function')

    const record = jobs.records[0]
    const outcome = await record.donePromise
    assert.equal(outcome.status, 'completed', JSON.stringify(outcome))
    assert.match(outcome.result, /PONG（假封装结果）/)
    assert.match(outcome.result, /fake-new-0001/)
    assert.match(outcome.result, /provider：claude/)
    assert.match(outcome.result, /退出码：0/)
    assert.ok(record.progress.some((line) => /运行中/.test(line)), JSON.stringify(record.progress))
    await sleep(200)
    assert.equal(record.settled, 1, '原生完成通知只应有一次')
  })

  await test('失败作业：映射 failed，result 含错误与日志', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '0.3'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'fail'
    const { project, call, jobs } = newEnv('failure')
    const started = await call('agent_session_start', { provider: 'codex', project_root: project, prompt: '会失败' }, EXEC)
    const id = nativeId(started)
    assert.match(id, /^codex-/)
    const outcome = await jobs.records[0].donePromise
    assert.equal(outcome.status, 'failed', JSON.stringify(outcome))
    assert.match(outcome.result, /持久会话失败/)
    assert.match(outcome.result, /假封装脚本报告失败/)
    assert.match(outcome.result, /日志：/)
  })

  await test('崩溃作业：无最终 JSON 时也映射 failed 并带 stderr 摘要', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '0.3'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'crash'
    const { project, call, jobs } = newEnv('crash')
    await call('agent_session_start', { provider: 'claude', project_root: project, prompt: '会崩溃' }, EXEC)
    const outcome = await jobs.records[0].donePromise
    assert.equal(outcome.status, 'failed', JSON.stringify(outcome))
    assert.match(outcome.result, /boom|封装脚本异常退出|无法解析/)
  })

  await test('原生 kill → hooks.cancel → Python stop → done 结算 killed', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '60'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    const { project, call, jobs } = newEnv('kill')
    const started = await call('agent_session_start', { provider: 'claude', project_root: project, prompt: '慢任务' }, EXEC)
    const id = nativeId(started)
    const record = jobs.records[0]
    // 模拟 DSH 原生 job_kill：调用 hooks.cancel，且必须同步返回（不能等 Python）。
    const t0 = Date.now()
    record.hooks.cancel('用户要求停止')
    assert.ok(Date.now() - t0 < 2000, 'cancel 必须同步、不阻塞')
    record.hooks.cancel('重复请求')   // 幂等：第二次不再触发 stop
    const outcome = await record.donePromise
    assert.equal(outcome.status, 'killed', JSON.stringify(outcome))
    assert.match(outcome.result, /持久会话已停止/)
    assert.match(outcome.result, /状态：stopped/)
  })

  await test('agent_session_stop 调用 ctx.jobs.kill（不绕过原生），已终态时 already-finished 幂等', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '60'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    const { project, call, jobs } = newEnv('stop')
    const started = await call('agent_session_start', { provider: 'claude', project_root: project, prompt: '慢任务' }, EXEC)
    const id = nativeId(started)
    const stopped = await call('agent_session_stop', { project_root: project, job_id: id }, EXEC)
    assert.match(stopped, /已请求停止/)
    assert.equal(jobs.kills.length, 1)
    assert.equal(jobs.kills[0].id, id)
    assert.equal(jobs.kills[0].caller, 'native-session-1')
    await jobs.records[0].donePromise
    const again = await call('agent_session_stop', { project_root: project, job_id: id }, EXEC)
    assert.match(again, /already-finished/)
    assert.equal(jobs.kills.length, 2, '第二次仍走 ctx.jobs.kill，由它返回 already-finished')
  })

  await test('续聊成功后清理同一会话上一轮已结束的原生作业记录（保留 .team 结果）', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '0.2'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    const { project, call, jobs } = newEnv('cleanup')
    const first = nativeId(await call('agent_session_start',
      { provider: 'claude', project_root: project, prompt: '第一轮' }, EXEC))
    await jobs.records[0].donePromise
    // 刷新 job.json，确保上一轮已记录 session_id 与终态。
    await call('agent_session_status', { project_root: project, job_id: first }, EXEC)
    const second = nativeId(await call('agent_session_resume',
      { provider: 'claude', project_root: project, session_id: 'fake-new-0001', prompt: '第二轮' }, EXEC))
    assert.notEqual(second, first)
    assert.deepEqual(jobs.removals.map((one) => one.id), [first])
    assert.equal(jobs.removals[0].caller, 'native-session-1')
    assert.ok(jobs.records.find((one) => one.id === second && !one.removed), '新作业不能被清理')
    await jobs.records[1].donePromise
  })

  await test('续聊时仍在运行的上一轮作业不会被清理', async () => {
    process.env.FAKE_WRAPPER_SLEEP = '60'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    const { project, call, jobs } = newEnv('cleanup-live')
    const first = nativeId(await call('agent_session_start',
      { provider: 'claude', project_root: project, prompt: '慢任务' }, EXEC))
    const second = nativeId(await call('agent_session_resume',
      { provider: 'claude', project_root: project, session_id: 'fake-new-0001', prompt: '续聊' }, EXEC))
    assert.notEqual(second, first)
    assert.equal(jobs.removals.length, 0)
    jobs.records[0].hooks.cancel('测试结束')
    jobs.records[1].hooks.cancel('测试结束')
    await jobs.records[0].donePromise
    await jobs.records[1].donePromise
  })

  await test('agent_session_stop 未知 id：原生错误可读透传', async () => {
    const { project, call, jobs } = newEnv('stop-unknown')
    await assert.rejects(call('agent_session_stop', { project_root: project, job_id: 'claude-unknown' }, EXEC),
      /unknown job claude-unknown/)
    assert.equal(jobs.kills.length, 0)
  })

  await test('agent_session_stop 无 owner：拒绝', async () => {
    const { project, call } = newEnv('stop-owner')
    await assert.rejects(call('agent_session_stop', { project_root: project, job_id: 'claude-x' }, {}),
      /没有可归属的会话/)
  })

  await test('status / result 对未知原生 id 给可读错误（HMR 后映射丢失场景）', async () => {
    const { project, call } = newEnv('unknown')
    await assert.rejects(call('agent_session_status', { project_root: project, job_id: 'claude-gone' }),
      /找不到原生作业.*job_output/s)
    await assert.rejects(call('agent_session_result', { project_root: project, job_id: 'claude-gone' }),
      /找不到原生作业/)
  })

  console.log(`\n${passed} 组原生后台任务测试通过${process.exitCode ? '，有失败' : ''}`)
} finally {
  for (const fn of cleanups.reverse()) {
    try { fn() } catch { /* 清理失败不影响结论 */ }
  }
  delete process.env.PERSISTENT_AGENTS_TEST_WRAPPER
  delete process.env.FAKE_WRAPPER_SLEEP
  delete process.env.FAKE_WRAPPER_BEHAVIOR
  try {
    rmSync(work, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 })
  } catch { /* ignore */ }
}

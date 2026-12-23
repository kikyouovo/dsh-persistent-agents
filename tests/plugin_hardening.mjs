// 0.3.0 插件侧回归：allowedProjectRoots 权限边界、默认超时说明、启动前失败文案、
// 以及 done 结算只信任 Python 真实终态（取消后不伪 killed）。
// 运行：node tests/plugin_hardening.mjs
import assert from 'node:assert/strict'
import { mkdirSync, rmSync, symlinkSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { loadPlugin, makeCtx, sleep, tempDir } from './native_jobs_helpers.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const mod = await loadPlugin(here)
let passed = 0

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

const EXEC = { agent: { id: 'hardening-session-1' } }
const FAKE = path.join(here, 'fake_wrapper.py')

function fresh({ config = {} } = {}) {
  const { ctx, registered, jobs } = makeCtx()
  mod.apply(ctx, config)
  const call = async (tool, args, exec = EXEC) =>
    String((await registered.find((d) => d.name === tool).execute(args, exec))?.text || '')
  return { registered, jobs, call }
}

const work = tempDir('dsh-pa-hardening-')
const inside = path.join(work, 'inside')
const sibling = path.join(work, 'inside-evil')      // 前缀同名但不是子目录
const outside = path.join(work, 'outside')
for (const dir of [sibling, outside]) {
  mkdirSync(dir, { recursive: true })
}
const child = path.join(inside, 'child')
mkdirSync(child, { recursive: true })

try {
  await test('allowedProjectRoots：允许根目录本身与内部子路径', async () => {
    const { call } = fresh({ config: { allowedProjectRoots: [inside] } })
    for (const root of [inside, child]) {
      const text = await call('agent_session_list', { project_root: root })
      assert.match(text, /会话/, `${root}: ${text}`)
    }
  })

  await test('allowedProjectRoots：拒绝外部目录、../ 父路径、前缀同名目录', async () => {
    const { call } = fresh({ config: { allowedProjectRoots: [inside] } })
    for (const root of [outside, path.join(inside, '..', 'outside'), sibling]) {
      await assert.rejects(call('agent_session_list', { project_root: root }),
        /不在允许的根目录内/, root)
    }
  })

  await test('allowedProjectRoots：拒绝不存在的目录与非法配置', async () => {
    const { call } = fresh({ config: { allowedProjectRoots: [inside] } })
    await assert.rejects(call('agent_session_list', { project_root: path.join(inside, 'missing') }),
      /不存在/)
    assert.throws(() => fresh({ config: { allowedProjectRoots: ['relative/path'] } }),
      /必须是绝对路径/)
    assert.throws(() => fresh({ config: { allowedProjectRoots: [path.join(inside, 'missing-root')] } }),
      /不存在/)
  })

  await test('allowedProjectRoots：符号链接逃逸被拒绝', async () => {
    const link = path.join(inside, 'link-out')
    try {
      symlinkSync(outside, link, 'junction')
    } catch {
      return                                        // 无权限创建链接时跳过（平台限制）
    }
    const { call } = fresh({ config: { allowedProjectRoots: [inside] } })
    await assert.rejects(call('agent_session_list', { project_root: link }), /不在允许的根目录内/)
  })

  await test('allowedProjectRoots：未配置时保持兼容（任意已存在目录）', async () => {
    const { call } = fresh()
    const text = await call('agent_session_list', { project_root: outside })
    assert.match(text, /会话/)
  })

  await test('start 也受 allowedProjectRoots 限制（不会启动进程）', async () => {
    const { call, jobs } = fresh({ config: { allowedProjectRoots: [inside] } })
    await assert.rejects(
      call('agent_session_start', { provider: 'claude', project_root: outside, prompt: 'PONG' }),
      /不在允许的根目录内/)
    assert.equal(jobs.holder.jobs.specs.length, 0)
  })

  await test('status/result/stop：传入 project_root 同样受白名单约束且必须与作业所属项目一致', async () => {
    process.env.PERSISTENT_AGENTS_TEST_WRAPPER = FAKE
    process.env.FAKE_WRAPPER_SLEEP = '60'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    try {
      const { call, jobs } = fresh({ config: { allowedProjectRoots: [inside, outside] } })
      await call('agent_session_start', { provider: 'claude', project_root: inside, prompt: '慢任务' })
      const record = jobs.records[0]
      const id = record.id
      for (const tool of ['agent_session_status', 'agent_session_result', 'agent_session_stop']) {
        await assert.rejects(call(tool, { project_root: outside, job_id: id }), /不一致/, tool)
        await assert.rejects(call(tool, { project_root: sibling, job_id: id }), /不在允许的根目录内/, tool)
      }
      assert.equal(jobs.kills.length, 0, '错根 stop 不得调用原生 kill')
      for (const tool of ['agent_session_status', 'agent_session_result']) {
        const text = await call(tool, { project_root: inside, job_id: id })
        assert.match(text, /running|状态：/, tool)
      }
      const stopped = await call('agent_session_stop', { project_root: inside, job_id: id })
      assert.match(stopped, /请求停止/)
      await record.donePromise
    } finally {
      delete process.env.PERSISTENT_AGENTS_TEST_WRAPPER
      delete process.env.FAKE_WRAPPER_SLEEP
      delete process.env.FAKE_WRAPPER_BEHAVIOR
    }
  })

  await test('timeout_seconds 的描述说明默认 1800 秒', async () => {
    const { registered } = fresh()
    const start = registered.find((d) => d.name === 'agent_session_start')
    assert.match(start.parameters.properties.timeout_seconds.description, /默认 1800/)
  })

  await test('启动前失败（python 不存在）：不误报“可能仍有后台进程”', async () => {
    const { call, jobs } = fresh({ config: { python: path.join(work, 'no-such-python') } })
    let error = null
    try {
      await call('agent_session_start', { provider: 'claude', project_root: inside, prompt: 'PONG' })
    } catch (caught) {
      error = caught
    }
    assert.ok(error)
    assert.match(String(error.message), /未启动任何后台进程/)
    assert.doesNotMatch(String(error.message), /可能仍有后台进程/)
    assert.equal(jobs.holder.jobs.records.length, 0)
  })

  // 说明：outcomeFrom 只按 Python 真实终态映射（killed 只来自 stopped），且未导出；
  // “取消后 worker 实际 completed”需要底层 stop 失败又让 worker 自己跑完，假封装脚本
  // 会响应 SIGTERM，无法稳定构造。Python 侧 test_engine_hardening 已证明 stop 失败时保持
  // running 不写终态，这里只验证真实停止路径仍然结算 killed。
  await test('done：停止慢作业后结算 killed（stopped 才 killed，不提前）', async () => {
    process.env.PERSISTENT_AGENTS_TEST_WRAPPER = FAKE
    process.env.FAKE_WRAPPER_SLEEP = '60'
    process.env.FAKE_WRAPPER_BEHAVIOR = 'ok'
    try {
      const { call, jobs } = fresh()
      await call('agent_session_start', { provider: 'claude', project_root: inside, prompt: '慢任务' })
      const record = jobs.holder.jobs.records[0]
      record.hooks.cancel('停止')
      const outcome = await record.donePromise
      assert.equal(outcome.status, 'killed', JSON.stringify(outcome))
    } finally {
      delete process.env.PERSISTENT_AGENTS_TEST_WRAPPER
      delete process.env.FAKE_WRAPPER_SLEEP
      delete process.env.FAKE_WRAPPER_BEHAVIOR
    }
  })
} finally {
  await sleep(200)
  try {
    rmSync(work, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 })
  } catch { /* Windows 句柄未释放时忽略 */ }
}

console.log(`\n${passed} 组 0.3.0 插件加固回归通过${process.exitCode ? '，有失败' : ''}`)

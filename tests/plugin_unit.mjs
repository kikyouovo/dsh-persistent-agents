// lib/index.js 的 Node 单元自检：用假的 ctx.tools / ctx.jobs 注册表，不启动任何进程。
// 运行：node tests/plugin_unit.mjs
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const plugin = path.resolve(here, '..', 'lib', 'index.js')
const mod = await import(pathToFileURL(plugin).href)

let passed = 0
async function check(label, fn) {
  try {
    await fn()
    passed += 1
    console.log(`ok   ${label}`)
  } catch (error) {
    console.error(`FAIL ${label}: ${error?.message || error}`)
    process.exitCode = 1
  }
}

// 最小 fake ctx.jobs：捕获 spec，执行 spec.run(handle) 拿 hooks；不改真实状态。
function makeFakeJobs() {
  const specs = []
  const killed = []
  let seq = 0
  return {
    specs,
    killed,
    start(spec) {
      specs.push(spec)
      seq += 1
      const id = `${spec.kind}-fake${String(seq).padStart(4, '0')}`
      const progress = []
      const appended = []
      const handle = {
        id,
        append: (text, options) => appended.push({ text, options }),
        updateProgress: (line) => progress.push(line),
      }
      const hooks = spec.run(handle)
      return id
    },
    kill(id, owner, reason) {
      killed.push({ id, owner, reason })
      return 'requested'
    },
  }
}

function makeCtx() {
  const registered = []
  const jobs = makeFakeJobs()
  const services = {
    tools: { register: (def) => registered.push(def) },
    jobs,
  }
  const ctx = { get: (key) => services[key] }
  return { ctx, registered, jobs }
}

const EXEC = { agent: { id: 'session-unit-1' } }

await check('name 与 inject（tools + jobs，不再 inject sessionController）', () => {
  assert.equal(mod.name, 'dsh-persistent-agents')
  assert.deepEqual(mod.inject, ['tools', 'jobs'])
})

const { ctx, registered } = makeCtx()
mod.apply(ctx, {})

await check('注册恰好六个工具且名字固定', () => {
  assert.equal(registered.length, 6)
  assert.deepEqual(registered.map((d) => d.name), mod.toolNames)
})

await check('每个工具都有描述、JSON Schema、output 与 execute', () => {
  for (const def of registered) {
    assert.ok(def.description && def.description.length > 20, def.name)
    assert.equal(def.parameters.type, 'object')
    assert.equal(def.parameters.additionalProperties, false, def.name)
    assert.ok(def.output?.schema?.properties?.text, def.name)
    assert.equal(typeof def.execute, 'function', def.name)
  }
})

await check('必填字段与规范一致（主要参数未变）', () => {
  const byName = Object.fromEntries(registered.map((d) => [d.name, d.parameters]))
  assert.deepEqual(byName.agent_session_start.required, ['provider', 'project_root', 'prompt'])
  assert.deepEqual(byName.agent_session_resume.required, ['provider', 'project_root', 'session_id', 'prompt'])
  for (const name of ['agent_session_status', 'agent_session_result']) {
    assert.deepEqual(byName[name].required, ['project_root', 'job_id'], name)
  }
  assert.deepEqual(byName.agent_session_stop.required, ['project_root', 'job_id'])
  assert.deepEqual(byName.agent_session_list.required, ['project_root'])
})

await check('provider 枚举与 scope_paths 数组', () => {
  const start = registered.find((d) => d.name === 'agent_session_start').parameters
  assert.deepEqual(start.properties.provider.enum, ['claude', 'codex'])
  assert.equal(start.properties.scope_paths.type, 'array')
  assert.equal(start.properties.scope_paths.items.type, 'string')
})

await check('描述改为原生后台任务通知，不再提自动回执', () => {
  for (const def of registered) {
    assert.doesNotMatch(def.description, /自动回执|steer|queue|pending/, def.name)
  }
  const start = registered.find((d) => d.name === 'agent_session_start')
  assert.match(start.description, /原生后台任务/)
  assert.match(start.description, /job_output/)
  assert.match(start.description, /不是用户消息/)
  assert.match(start.description, /Claude Code CLI/)
  assert.match(start.description, /Codex CLI/)
})

await check('没有 tools 服务时明确报错', () => {
  assert.throws(() => mod.apply({ get: () => undefined }, {}), /tools 服务不可用/)
})

await check('没有 jobs 服务时明确报错', () => {
  const ctxNoJobs = { get: (key) => (key === 'tools' ? { register: () => {} } : undefined) }
  assert.throws(() => mod.apply(ctxNoJobs, {}), /jobs 服务不可用/)
})

await check('无 owner：start 被拒绝且不调用 ctx.jobs.start', async () => {
  const { ctx: c, registered: r, jobs } = makeCtx()
  mod.apply(c, {})
  const start = r.find((d) => d.name === 'agent_session_start')
  const before = jobs.specs.length
  // 参数校验在注册前；owner 拒绝在 exec 解析时同步抛出。
  assert.throws(
    () => start.execute({ provider: 'claude', project_root: here, prompt: 'PONG' }, {}),
    /没有可归属的会话/,
  )
  assert.equal(jobs.specs.length, before, '不得注册原生作业')
})

await check('无 owner：resume 同样被拒绝', async () => {
  const { ctx: c, registered: r, jobs } = makeCtx()
  mod.apply(c, {})
  const resume = r.find((d) => d.name === 'agent_session_resume')
  assert.throws(
    () => resume.execute({ provider: 'claude', project_root: here, session_id: 'fake-resume-0002', prompt: '继续' }, {}),
    /没有可归属的会话/,
  )
  assert.equal(jobs.specs.length, 0)
})

await check('没有 sessionController 也能工作（不再依赖它）', () => {
  const seen = []
  const jobs = makeFakeJobs()
  mod.apply({
    get: (key) => ({ tools: { register: (d) => seen.push(d) }, jobs }[key]),
  }, {})
  assert.equal(seen.length, 6)
})

await check('project_root 必须是已存在目录（execute 参数校验，不启动进程）', async () => {
  const { ctx: c, registered: r, jobs } = makeCtx()
  mod.apply(c, {})
  const start = r.find((d) => d.name === 'agent_session_start')
  assert.throws(
    () => start.execute({ provider: 'claude', project_root: path.join(here, 'definitely-missing-dir'), prompt: 'PONG' }, EXEC),
    /project_root 不存在/,
  )
  assert.equal(jobs.specs.length, 0)
})

await check('未知原生 id 在 status 里给可读错误（不调 Python）', async () => {
  const status = registered.find((d) => d.name === 'agent_session_status')
  await assert.rejects(status.execute({ project_root: here, job_id: '../../evil' }), /找不到原生作业/)
})

await check('空 prompt 被拒绝', async () => {
  const start = registered.find((d) => d.name === 'agent_session_start')
  assert.throws(
    () => start.execute({ provider: 'claude', project_root: here, prompt: '   ' }, EXEC),
    /prompt 不能为空/,
  )
})

await check('config.defaultProjectRoot 让 project_root 变为可选', () => {
  const { ctx: c2, registered: reg2 } = makeCtx()
  mod.apply(c2, { defaultProjectRoot: path.resolve(here, '..', '..', '..') })
  const start = reg2.find((d) => d.name === 'agent_session_start')
  assert.ok(!start.parameters.required.includes('project_root'))
  assert.match(start.parameters.properties.project_root.description, /省略时默认/)
})

await check('插件源码不再含 sessionController.prompt / send_message / 自动回执 / pending / tombstone', async () => {
  const text = readFileSync(path.join(here, '..', 'lib', 'index.js'), 'utf8')
  assert.doesNotMatch(text, /sessionController/)
  assert.doesNotMatch(text, /\.prompt\(/)
  assert.doesNotMatch(text, /send_message/)
  assert.doesNotMatch(text, /自动回执/)
  assert.doesNotMatch(text, /pending-notifications|tombstone/)
})

await check('README 不再把自动回执/pending 当现行机制', () => {
  const text = readFileSync(path.join(here, '..', 'README.md'), 'utf8')
  assert.doesNotMatch(text, /自动回执（完成即唤醒）/)
  assert.doesNotMatch(text, /pending-notifications\.json`，/)
  assert.match(text, /native DSH background jobs|native background job/i)
  assert.match(text, /ctx\.jobs\.start\(\)/)
})

console.log(`\n${passed} 项通过${process.exitCode ? '，有失败' : ''}`)

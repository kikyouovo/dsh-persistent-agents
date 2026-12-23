// Node 测试共用：最小 fake ctx.jobs，模拟 dsh-jobs 的 start / kill / wait 语义。
// 只捕获 spec、执行 spec.run(handle)、保存 done 结果；不连接真实 DSH。
import { mkdtempSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

export function createFakeJobs({ jobs = () => undefined, holder = {} } = {}) {
  const specs = []
  const records = []
  const kills = []
  const removals = []
  let seq = 0
  const api = {
    specs,
    records,
    kills,
    removals,
    // 让测试拿到 apply() 之后被修改过的同一个对象（自引用经 holder）。
    holder,
    start(spec) {
      specs.push(spec)
      seq += 1
      const id = `${spec.kind}-${String(seq).padStart(16, '0')}`
      const progress = []
      const appended = []
      const handle = {
        id,
        append: (text, options) => appended.push({ text, options }),
        updateProgress: (line) => progress.push(line),
      }
      const hooks = spec.run(handle)   // 与真实注册表一致：run 抛错则不登记
      const record = {
        id,
        spec,
        handle,
        hooks,
        progress,
        appended,
        status: 'running',
        outcome: null,
        settled: 0,
        // 模拟注册表：done 结算一次后记住结果（settlement first-wins）。
        donePromise: Promise.resolve(hooks.done).then((outcome) => {
          record.outcome = outcome
          record.status = outcome?.status || 'failed'
          record.settled += 1
          return outcome
        }),
      }
      records.push(record)
      jobs().set(id, record)
      return id
    },
    get(id, caller) {
      const record = records.find((one) => one.id === id && !one.removed)
      if (!record) {
        const error = new Error(`unknown job ${id}`)
        error.code = 'JOB_NOT_FOUND'
        throw error
      }
      return { id, kind: record.spec.kind, status: record.status, owner: caller }
    },
    remove(id, caller) {
      const record = records.find((one) => one.id === id && !one.removed)
      if (!record) {
        const error = new Error(`unknown job ${id}`)
        error.code = 'JOB_NOT_FOUND'
        throw error
      }
      if (record.status === 'running' || record.status === 'stopping') {
        const error = new Error(`job ${id} is still live`)
        error.code = 'JOB_NOT_SETTLED'
        throw error
      }
      record.removed = true
      removals.push({ id, caller })
    },
    kill(id, caller, reason) {
      const record = records.find((one) => one.id === id)
      if (!record) {
        const error = new Error(`unknown job ${id}`)
        error.code = 'JOB_NOT_FOUND'
        throw error
      }
      kills.push({ id, caller, reason })
      if (record.status !== 'running') return 'already-finished'
      record.status = 'stopping'
      record.hooks.cancel(reason)
      return 'requested'
    },
  }
  holder.jobs = api
  return api
}

export function makeCtx({ extra = {} } = {}) {
  const registered = []
  const map = new Map()
  // 通过 holder 自引用拿到 fake，保证 apply() 之后挂上的 read 仍可见。
  const holder = {}
  const jobs = createFakeJobs({ jobs: () => map, holder })
  // 模拟 dsh-jobs 的 model 游标：每次 read 推进，result 只交付一次。
  const cursors = new Map()
  jobs.read = (id) => {
    const record = map.get(id)
    if (!record) return { chunks: [], lossy: false, job: { id, status: 'unknown' } }
    const seen = cursors.get(id) || 0
    const chunks = record.appended.slice(seen).map((one, index) => ({
      at: index, text: one.text, channel: one.options?.channel || 'stdout',
    }))
    // 与 dsh-jobs 一致：结算后的第一次读取才交付 result，且只交付一次。
    const delivered = Boolean(cursors.get(`${id}:result`))
    const result = record.outcome && !delivered ? record.outcome.result : undefined
    if (result !== undefined) cursors.set(`${id}:result`, true)
    cursors.set(id, record.appended.length)
    return { chunks, lossy: false, result, job: { id, status: record.status } }
  }
  const services = {
    tools: { register: (def) => registered.push(def) },
    jobs,
    ...extra,
  }
  const ctx = {
    get: (key) => services[key],
    effect: (fn) => fn(),
  }
  return { ctx, registered, jobs: holder.jobs }
}

export async function loadPlugin(here) {
  const plugin = path.resolve(here, '..', 'lib', 'index.js')
  return import(pathToFileURL(plugin).href)
}

export function tempDir(prefix) {
  return mkdtempSync(path.join(os.tmpdir(), prefix))
}

// 让事件循环把 done 的后续 then 都跑完。
export async function settle() {
  for (let i = 0; i < 5; i += 1) await sleep(10)
}

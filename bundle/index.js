/**
 * gameshell-terminal: mirror every question and approval the agent puts to
 * the user onto a ClockworkPi GameShell, alongside the DSH web UI.
 *
 * The plugin sits at the front of the `user-questions/request` and
 * `approval/request` answerer waterfalls. Each request is queued for the
 * handheld while `next()` forwards it to the web UI; whichever side answers
 * first wins and the other one is dismissed.
 *
 * The handheld is the client: it long-polls `/api/gameshell/poll` and posts
 * its choice to `/api/gameshell/answer`, both behind the normal DSH login, so
 * it works from any network the handheld can reach the DSH site from.
 */
import { randomUUID } from 'node:crypto'

export const inject = ['webServer']

const POLL_PATH = '/api/gameshell/poll'
const ANSWER_PATH = '/api/gameshell/answer'
const POLL_HOLD_MS = 25000         // 长轮询最长挂起时间
const ONLINE_MS = 60000            // 这么久内来过轮询，算掌机在线
const MAX_BODY = 16 * 1024
const MAX_OPTIONS = 6              // 设备端限制：最多 6 个选项、每个 80 字
const MAX_LABEL = 80
const MAX_TEXT = 4000
const WEB_SETTLE_MS = 3000
const TO_WEB = '去网页回答'
const APPROVE = '允许一次'
const REJECT = '拒绝'

/** Prompts waiting for the handheld, plus long-poll bookkeeping. */
const board = {
  prompts: new Map(),     // id -> { id, question, options, voice, settle }
  version: 1,
  waiters: new Set(),
  lastPoll: 0,
}

function bump() {
  board.version += 1
  for (const wake of board.waiters) wake()
  board.waiters.clear()
}

function snapshot() {
  const prompts = [...board.prompts.values()].map(({ id, question, options, voice }) => ({ id, question, options, voice }))
  return { version: board.version, prompts }
}

function handheldOnline() {
  return Date.now() - board.lastPoll < ONLINE_MS
}

/**
 * Queue one question for the handheld until it is answered.
 * @param voice - whether the handheld may answer with free text (spoken on the device).
 * @returns the chosen option label, `{ custom }` for a free-text answer, or null
 *   when the request should stay with the web UI ("go to web" chosen, or the
 *   request was withdrawn).
 */
function askHandheld(question, options, signal, voice = false) {
  if (signal.aborted) return Promise.resolve(null)
  return new Promise(resolve => {
    const id = randomUUID()
    const settle = (choice) => {
      if (!board.prompts.delete(id)) return
      signal.removeEventListener('abort', onAbort)
      bump()
      resolve(choice)
    }
    const onAbort = () => settle(null)
    board.prompts.set(id, { id, question, options, voice, settle })
    signal.addEventListener('abort', onAbort, { once: true })
    bump()
  })
}

function clip(text, limit) {
  return text.length > limit ? text.slice(0, limit - 1) + '…' : text
}

/** Ask each question on the handheld in turn; null hands the whole batch to the web UI. */
async function answerQuestions(request, signal) {
  const answers = []
  for (const item of request.questions) {
    const labels = (item.options ?? []).map(option => String(option.label))
    const text = clip([item.header, item.question, item.detail].filter(Boolean).join('\n'), MAX_TEXT)
    if (item.multiSelect === true) {
      // 多选：掌机只负责提醒，答案去网页填。
      await askHandheld(clip(text + '\n（此题请到网页回答）', MAX_TEXT), [TO_WEB], signal)
      return null
    }
    // 审批类提问只有固定选项；其余都能在掌机上用语音作答（填进「其他」）。
    const voice = item.intent?.kind !== 'approval'
    const fits = labels.length <= MAX_OPTIONS && labels.every(label => label.length > 0 && label.length <= MAX_LABEL)
    // 选项超限：掌机只列不下，只留语音。
    const shown = fits ? labels : []
    if (shown.length === 0 && !voice) {
      await askHandheld(clip(text + '\n（此题请到网页回答）', MAX_TEXT), [TO_WEB], signal)
      return null
    }
    const choice = await askHandheld(text, shown, signal, voice)
    if (choice !== null && typeof choice === 'object') {
      answers.push({ id: item.id, selected: [], custom: choice.custom })
      continue
    }
    if (choice === null || !labels.includes(choice)) return null
    answers.push({ id: item.id, selected: [choice] })
  }
  return { answers }
}

async function answerApproval(request, signal) {
  const reason = request.displayReason?.zh ?? request.displayReason?.en ?? request.reason
  const text = clip(['需要审批：' + request.toolName, reason].filter(Boolean).join('\n'), MAX_TEXT)
  const choice = await askHandheld(text, [APPROVE, REJECT], signal)
  if (choice === APPROVE) return 'allowed-once'
  if (choice === REJECT) return 'rejected'
  return null
}

/**
 * Race the handheld against the rest of the waterfall (the web UI).
 * @param isAbsent - whether a web result means "no web answerer was there".
 */
async function mirror(request, next, onHandheld, isAbsent) {
  const original = request.signal
  if (original?.aborted) return next()
  const handheldStop = new AbortController()
  const webStop = new AbortController()
  const stopAll = () => { handheldStop.abort(); webStop.abort() }
  original?.addEventListener('abort', stopAll, { once: true })
  // 下游（网页）读 request.signal：换成我们能撤的信号，掌机先答时网页卡片才会收起。
  try { request.signal = original ? AbortSignal.any([original, webStop.signal]) : webStop.signal } catch { /* frozen */ }

  const web = Promise.resolve().then(next).then(
    value => ({ ok: true, value }),
    error => ({ ok: false, error }))
  const handheld = onHandheld(request, handheldStop.signal).catch(() => null)
  try {
    const first = await Promise.race([web.then(r => ({ from: 'web', r })), handheld.then(v => ({ from: 'handheld', v }))])
    if (first.from === 'web') {
      const r = first.r
      if (isAbsent(r) && handheldOnline()) {
        const v = await handheld    // 没有网页端在线：只等掌机
        if (v !== null) return v
      } else {
        handheldStop.abort()
      }
      if (r.ok) return r.value
      throw r.error
    }
    if (first.v !== null) {
      webStop.abort()
      // 网页那条以 abort 结算，卡片随之收起；最多等几秒，别让结果卡在这里。
      await Promise.race([web, new Promise(resolve => setTimeout(resolve, WEB_SETTLE_MS))])
      return first.v
    }
    const r = await web             // 掌机放弃：交给网页
    if (r.ok) return r.value
    throw r.error
  } finally {
    original?.removeEventListener('abort', stopAll)
  }
}

function sendJson(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' })
  res.end(JSON.stringify(body))
}

/** GET ?since=<version>: answer at once when the board changed, else hold until it does. */
function handlePoll(req, res) {
  if (req.method !== 'GET') return sendJson(res, 405, { error: 'GET only' })
  board.lastPoll = Date.now()
  const since = Number(new URL(req.url, 'http://x').searchParams.get('since'))
  if (since !== board.version) return sendJson(res, 200, snapshot())
  let done = false
  const finish = () => {
    if (done) return
    done = true
    clearTimeout(timer)
    board.waiters.delete(finish)
    board.lastPoll = Date.now()
    if (!res.writableEnded && !res.destroyed) sendJson(res, 200, snapshot())
  }
  const timer = setTimeout(finish, POLL_HOLD_MS)
  board.waiters.add(finish)
  // 用 res 的 close：GET 的 req 在请求体读完后就会 close，不代表客户端断开。
  res.on('close', finish)
}

/**
 * POST { id, choice } or { id, custom }: choice is one of the prompt's options,
 * or null to leave it to the web UI; custom is free text, only for voice prompts.
 */
function handleAnswer(req, res) {
  if (req.method !== 'POST') return sendJson(res, 405, { error: 'POST only' })
  let size = 0
  const chunks = []
  req.on('data', chunk => {
    size += chunk.length
    if (size > MAX_BODY) req.destroy()
    else chunks.push(chunk)
  })
  req.on('end', () => {
    let body
    try { body = JSON.parse(Buffer.concat(chunks).toString('utf8')) } catch { return sendJson(res, 400, { error: 'bad json' }) }
    const prompt = board.prompts.get(body?.id)
    if (prompt === undefined) return sendJson(res, 404, { error: 'no such prompt' })
    if (body.custom !== undefined) {
      const custom = typeof body.custom === 'string' ? body.custom.trim() : ''
      if (!prompt.voice || custom.length === 0 || custom.length > MAX_TEXT) {
        return sendJson(res, 400, { error: 'bad custom answer' })
      }
      prompt.settle({ custom })
      return sendJson(res, 200, { ok: true })
    }
    const choice = body.choice ?? null
    if (choice !== null && !prompt.options.includes(choice)) return sendJson(res, 400, { error: 'unknown option' })
    prompt.settle(choice)
    sendJson(res, 200, { ok: true })
  })
}

export function apply(ctx) {
  ctx.on('user-questions/request', (request, next) => mirror(request, next, answerQuestions,
    r => !r.ok && r.error?.code === 'NO_PROVIDER'), { prepend: true, global: true })
  ctx.on('approval/request', (request, next) => mirror(request, next, answerApproval,
    r => r.ok && r.value === 'unavailable'), { prepend: true, global: true })
  // auth 不写即 'required'：只有登录过 DSH 的客户端（网页或配对过的掌机）能读能答。
  const offPoll = ctx.webServer.register({ kind: 'exact', path: POLL_PATH, handler: handlePoll })
  const offAnswer = ctx.webServer.register({ kind: 'exact', path: ANSWER_PATH, handler: handleAnswer })
  ctx.effect(() => () => {
    offPoll()
    offAnswer()
    for (const prompt of [...board.prompts.values()]) prompt.settle(null)
  }, 'gameshell-terminal: handheld routes')
}

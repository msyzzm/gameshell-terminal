/**
 * dual-ask: ask the same question on the DSH web UI and on a ClockworkPi
 * GameShell at once. Whichever surface answers first wins, and the other one
 * is dismissed automatically.
 */
export const inject = ['tools', 'userQuestions']

// 掌机 MCP 端点：优先读环境变量，其次用下面这个默认值（改成你自己的设备地址，
// 或调用工具时传 gameshell_url 参数）。
const DEFAULT_URL = process.env.GAMESHELL_MCP_URL || 'http://192.168.1.210:8765/mcp'
const QUESTION_ID = 'q'

async function rpc(url, name, args, timeoutMs, outerSignal) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  const forward = () => controller.abort()
  if (outerSignal) {
    if (outerSignal.aborted) controller.abort()
    else outerSignal.addEventListener('abort', forward, { once: true })
  }
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 1,
        method: 'tools/call',
        params: { name, arguments: args },
      }),
      signal: controller.signal,
    })
    const body = await response.json()
    const result = body && body.result
    if (!result) throw new Error('unexpected MCP response')
    const block = Array.isArray(result.content) ? result.content[0] : undefined
    const text = block && typeof block.text === 'string' ? block.text : ''
    if (result.isError) throw new Error(text || 'GameShell returned an error')
    return text
  } finally {
    clearTimeout(timer)
    if (outerSignal) outerSignal.removeEventListener('abort', forward)
  }
}

function fromWeb(value) {
  if (!value || value.pending) return { answer: null, pending: true, source: 'web' }
  const item = Array.isArray(value.answers) ? value.answers[0] : undefined
  const selected = item && Array.isArray(item.selected) ? item.selected : []
  const custom = item && typeof item.custom === 'string' ? item.custom : null
  return {
    answer: custom || selected[0] || null,
    selected,
    custom,
    source: 'web',
  }
}

export function apply(ctx) {
  const dispose = ctx.tools.register({
    name: 'dual_ask',
    description:
      'Ask the user one question with options on BOTH the DSH web UI and the GameShell handheld screen at the same time. '
      + 'Returns as soon as either surface answers, and automatically dismisses the other one. '
      + 'Use this instead of ask_user_question when the user may be away from the computer. '
      + 'The GameShell side supports up direction keys to move, A or Start to confirm, B to cancel.',
    parameters: {
      type: 'object',
      properties: {
        question: { type: 'string', description: 'The question to show on both surfaces (max 4000 characters).' },
        options: {
          type: 'array',
          items: { type: 'string' },
          description: 'Answer options, at most 6, each at most 80 characters. Leave empty to wait for any key on the handheld.',
        },
        timeout: {
          type: 'integer',
          description: 'Seconds to wait on both surfaces, 5-300. Default 120.',
        },
        gameshell_url: {
          type: 'string',
          description: 'Override the GameShell MCP endpoint. Defaults to ' + DEFAULT_URL,
        },
      },
      required: ['question'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        properties: {
          answer: { oneOf: [{ type: 'string' }, { type: 'null' }] },
          selected: { type: 'array', items: { type: 'string' } },
          custom: { oneOf: [{ type: 'string' }, { type: 'null' }] },
          source: { type: 'string' },
          cancelled: { type: 'boolean' },
          pending: { type: 'boolean' },
          webClosed: { type: 'boolean' },
        },
        required: ['answer', 'source'],
        additionalProperties: false,
      },
      render: (args, value) => [
        { type: 'text', text: JSON.stringify(value) },
      ],
    },
    async execute(args, exec) {
      const question = String(args.question ?? '').slice(0, 4000)
      const options = Array.isArray(args.options)
        ? args.options.slice(0, 6).map(option => String(option).slice(0, 80))
        : []
      const seconds = Math.min(Math.max(Number(args.timeout) || 120, 5), 300)
      const totalMs = seconds * 1000
      const url = String(args.gameshell_url || DEFAULT_URL)
      const agent = exec.agent
      const callId = exec.callId
      const signal = exec.signal

      const handheld = (async () => {
        const started = await rpc(url, 'ask', { question, options, timeout: seconds }, 15000, signal)
        const match = /task_id=(\S+)/.exec(started)
        if (!match) throw new Error('GameShell did not return a task id: ' + started)
        const taskId = match[1]
        const deadline = Date.now() + totalMs + 5000
        while (Date.now() < deadline) {
          const value = await rpc(url, 'answer', { task_id: taskId, wait_seconds: 20 }, 30000, signal)
          if (value !== 'pending') return value
        }
        return 'timeout'
      })()

      // 自己的取消手柄：掌机先答时用它把网页那条等待撤掉，卡片才会消失。
      // 直接传 exec.signal 不行——那只在工具调用被取消时触发，掌机先答时不会。
      const webAbort = new AbortController()
      if (signal) {
        if (signal.aborted) webAbort.abort()
        else signal.addEventListener('abort', () => webAbort.abort(), { once: true })
      }

      const web = ctx.userQuestions.askTimed({
        questions: [{
          id: QUESTION_ID,
          question,
          options: options.map(label => ({ label })),
        }],
        agent,
        signal: webAbort.signal,
      }, callId, totalMs)

      const settled = await Promise.race([
        handheld.then(value => ({ from: 'handheld', value })).catch(error => ({ from: 'handheld-error', error })),
        web.then(value => ({ from: 'web', value })).catch(error => ({ from: 'web-error', error })),
      ])

      if (settled.from === 'web') {
        try { await rpc(url, 'hide', {}, 5000) } catch { /* handheld may be unreachable */ }
        return fromWeb(settled.value)
      }

      if (settled.from === 'web-error') {
        try { await rpc(url, 'hide', {}, 5000) } catch { /* ignore */ }
        throw settled.error
      }

      if (settled.from === 'handheld-error') {
        return fromWeb(await web)
      }

      const value = settled.value
      if (value === 'timeout') {
        return fromWeb(await web)
      }

      const cancelled = value === 'cancel'
      const selected = cancelled || value === 'timeout' ? [] : [value]
      // 掌机先答：撤掉网页那条 timed wait。askTimed 的等待由它自己的 signal 控制，
      // abort 后客户端那条 waterfall 请求以 ASK_ABORTED 结算，卡片随之收起。
      // 旧的 userQuestions.answer 只在调用已进入 continued 时才生效，活动等待期间
      // 必然返回 false，所以它收不掉卡片——这才是一直关不掉的真正原因。
      webAbort.abort()
      // 等这条等待真正结算再返回：被 abort 时以 ASK_ABORTED 拒绝（卡片收起），
      // 若恰好网页也点了，则会正常兑现——那时卡片本来就已自行结束。
      let webClosed = false
      try {
        await web
      } catch { /* ASK_ABORTED：正是预期的收尾 */
        webClosed = true
      }
      try { await rpc(url, 'hide', {}, 5000) } catch { /* ignore */ }

      return {
        answer: cancelled ? null : value,
        selected,
        cancelled,
        source: 'gameshell',
        webClosed,
      }
    },
  })

  ctx.effect(() => dispose)
}

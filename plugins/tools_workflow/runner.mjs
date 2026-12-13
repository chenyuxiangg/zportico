import readline from 'node:readline'

const rl = readline.createInterface({ input: process.stdin })
let nextId = 1
const pending = new Map()
let finished = false

function send(value) {
  process.stdout.write(JSON.stringify(value) + '\n')
}
function agent(prompt) {
  return new Promise((resolve, reject) => {
    const id = nextId++
    pending.set(id, { resolve, reject })
    send({ type: 'agent', id, prompt: String(prompt ?? '') })
  })
}
function log(...args) {
  send({ type: 'log', message: args.map((x) => String(x)).join(' ') })
}
function output(value) {
  if (finished) return
  finished = true
  send({ type: 'done', result: value ?? null })
  setImmediate(() => process.exit(0))
}

async function run(script) {
  try {
    const fn = new Function(
      'agent',
      'parallel',
      'log',
      'output',
      `"use strict"; return (async () => { ${script} })();`,
    )
    const value = await fn(agent, (promises) => Promise.all(promises), log, output)
    if (!finished) output(value)
  } catch (error) {
    send({ type: 'error', message: String(error?.stack || error) })
    setImmediate(() => process.exit(1))
  }
}

rl.on('line', (line) => {
  let message
  try {
    message = JSON.parse(line)
  } catch {
    return
  }
  if (message.type === 'start' && !finished) {
    void run(String(message.script ?? ''))
    return
  }
  const waiter = pending.get(message.id)
  if (!waiter) return
  pending.delete(message.id)
  if (message.error) waiter.reject(new Error(message.error))
  else waiter.resolve(message.output ?? '')
})

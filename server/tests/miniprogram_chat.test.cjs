const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

function loadPage(api) {
  const timers = new Map()
  let timerId = 0
  let page, modal, toast
  const sandbox = {
    require: () => api,
    Page: config => { page = config },
    setTimeout: fn => { timers.set(++timerId, fn); return timerId },
    clearTimeout: id => { timers.delete(id) },
    wx: {
      showModal: options => { modal = options },
      showToast: options => { toast = options }
    }
  }
  const chat = path.join(__dirname, '../../miniprogram/pages/chat/chat.js')
  vm.runInNewContext(fs.readFileSync(chat, 'utf8'), sandbox)
  page.setData = update => Object.assign(page.data, update)
  return { page, timers, confirm: () => modal.success({ confirm: true }), toast: () => toast }
}

test('hiding the chat cancels an in-flight polling generation', async () => {
  let finish
  const pending = new Promise(resolve => { finish = resolve })
  const empty = { messages: [], mode: 'ai' }
  let requests = 0
  const { page, timers } = loadPage({ get: () => ++requests === 2 ? pending : Promise.resolve(empty) })
  page.onShow()
  await Promise.resolve()
  const [id, tick] = timers.entries().next().value
  timers.delete(id)
  const active = tick()
  page.onHide()
  finish({ messages: [{ id: 1 }], mode: 'human' })
  await active
  assert.equal(timers.size, 0)
  assert.equal(page.data.messages.length, 0)
  page.onShow()
  assert.equal(timers.size, 1)
  page.onUnload()
  assert.equal(timers.size, 0)
})

test('failed session creation keeps the current conversation', async () => {
  const { page, confirm, toast } = loadPage({ post: async () => { throw new Error('fixture') } })
  page.lastId = 5
  page.data.messages = [{ id: 5 }]
  page.newSession()
  await confirm()
  assert.equal(toast().title, '新建咨询失败')
  assert.equal(page.lastId, 5)
  assert.equal(page.data.messages.length, 1)
})

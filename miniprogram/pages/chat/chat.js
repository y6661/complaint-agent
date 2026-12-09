const api = require('../../utils/api')

const QUICK = ['账号被封，我要申诉', '我的帖子被删了', '有人骚扰辱骂我', '举报违规内容', '我的隐私被公开了', '积分/勋章没到账', '查询工单进度']

Page({
  data: {
    messages: [], input: '', mode: 'ai', sending: false, quick: QUICK,
    scrollTo: '', error: ''
  },
  lastId: 0,
  timer: null,
  visible: false,
  pollGeneration: 0,

  onShow() { this.visible = true; this.startPoll(); this.refresh(true) },
  onHide() { this.visible = false; this.stopPoll() },
  onUnload() { this.onHide() },

  startPoll() {
    this.stopPoll()
    const generation = this.pollGeneration
    // 人工模式下 3 秒一次拉取客服回复；AI 模式 10 秒一次（接收工单状态通知）
    const tick = () => {
      if (!this.visible || generation !== this.pollGeneration) return
      this.timer = setTimeout(async () => {
        if (!this.visible || generation !== this.pollGeneration) return
        this.timer = null
        await this.refresh()
        tick()
      }, this.data.mode === 'human' ? 3000 : 10000)
    }
    tick()
  },
  stopPoll() {
    this.pollGeneration++
    if (this.timer !== null) clearTimeout(this.timer)
    this.timer = null
  },

  async refresh(full) {
    if (!this.visible || this.data.sending) return
    const generation = this.pollGeneration
    try {
      const d = await api.get('/api/messages', { after: full ? 0 : this.lastId })
      if (!this.visible || generation !== this.pollGeneration) return
      this.apply(d, full)
      this.setData({ error: '' })
    } catch (e) {
      if (this.visible && generation === this.pollGeneration) this.setData({ error: e?.msg || '网络错误' })
    }
  },

  apply(d, replace) {
    const fresh = d.messages.filter(m => m.id > (replace ? 0 : this.lastId))
    const list = replace ? fresh : this.data.messages.concat(fresh)
    if (list.length) this.lastId = list[list.length - 1].id
    this.setData({ messages: list, mode: d.mode })
    if (fresh.length) this.setData({ scrollTo: 'm' + this.lastId })
  },

  onInput(e) { this.setData({ input: e.detail.value }) },
  tapQuick(e) { this.send(e.currentTarget.dataset.text) },
  tapSend() { this.send(this.data.input) },

  async send(text) {
    text = (text || '').trim()
    if (!text || this.data.sending) return
    // 先把自己的话显示出来
    const temp = { id: 'tmp', role: 'user', content: text }
    this.setData({ input: '', sending: true, messages: this.data.messages.concat([temp]), scrollTo: 'bottom' })
    try {
      const d = await api.post('/api/chat', { text, after: this.lastId })
      this.setData({ messages: this.data.messages.filter(m => m.id !== 'tmp') })
      this.apply(d)
      this.startPoll()
    } catch (e) {
      this.setData({ messages: this.data.messages.filter(m => m.id !== 'tmp'), input: text })
      wx.showToast({ title: e.msg || '发送失败', icon: 'none' })
    } finally {
      this.setData({ sending: false })
    }
  },

  async toHuman() {
    if (this.data.mode === 'human' || this.data.sending) return
    this.setData({ sending: true })
    try {
      const d = await api.post('/api/human?after=' + this.lastId)
      this.apply(d)
      this.startPoll()
    } catch (e) {
      wx.showToast({ title: e.msg || '失败', icon: 'none' })
    } finally {
      this.setData({ sending: false })
    }
  },

  newSession() {
    wx.showModal({
      title: '开始新的咨询？', content: '当前对话会结束，已建的工单不受影响。',
      success: async r => {
        if (!r.confirm) return
        try {
          await api.post('/api/session/new')
          this.lastId = 0
          this.setData({ messages: [], mode: 'ai', error: '' })
          this.startPoll()
        } catch (e) {
          wx.showToast({ title: e?.msg || '新建咨询失败', icon: 'none' })
        }
      }
    })
  },

  openTicket(e) {
    wx.navigateTo({ url: '/pages/ticket/ticket?no=' + e.currentTarget.dataset.no })
  }
})

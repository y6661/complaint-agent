const api = require('../../utils/api')

Page({
  data: { t: null, note: '', submitting: false },
  onLoad(q) { this.no = q.no; this.load() },
  async load() {
    try {
      this.setData({ t: await api.get('/api/tickets/' + this.no) })
    } catch (e) {
      wx.showToast({ title: e.msg || '加载失败', icon: 'none' })
    }
  },
  onNote(e) { this.setData({ note: e.detail.value }) },
  async submit() {
    const text = this.data.note.trim()
    if (!text) return
    this.setData({ submitting: true })
    try {
      await api.post('/api/tickets/' + this.no + '/supplement', { text })
      this.setData({ note: '' })
      wx.showToast({ title: '已补充' })
      this.load()
    } catch (e) {
      wx.showToast({ title: e.msg || '提交失败', icon: 'none' })
    } finally {
      this.setData({ submitting: false })
    }
  }
})

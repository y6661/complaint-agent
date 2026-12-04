const api = require('../../utils/api')

Page({
  data: { list: [], loaded: false },
  onShow() { this.load() },
  onPullDownRefresh() { this.load().then(() => wx.stopPullDownRefresh()) },
  async load() {
    try {
      const list = await api.get('/api/tickets')
      this.setData({ list, loaded: true })
    } catch (e) {
      wx.showToast({ title: e.msg || '加载失败', icon: 'none' })
    }
  },
  open(e) { wx.navigateTo({ url: '/pages/ticket/ticket?no=' + e.currentTarget.dataset.no }) }
})

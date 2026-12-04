const config = require('./utils/config')

App({
  globalData: { token: '', community: '' },
  onLaunch() {
    console.log('后端地址：', config.baseUrl)
  }
})

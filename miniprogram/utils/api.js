const config = require('./config')

function deviceId() {
  let id = wx.getStorageSync('device_id')
  if (!id) {
    id = 'd' + Date.now().toString(36) + Math.random().toString(36).slice(2, 10)
    wx.setStorageSync('device_id', id)
  }
  return id
}

function raw(method, path, data, token) {
  return new Promise((resolve, reject) => {
    wx.request({
      url: config.baseUrl + path,
      method,
      data,
      timeout: 90000,
      header: token ? { Authorization: 'Bearer ' + token } : {},
      success: res => {
        if (res.statusCode >= 200 && res.statusCode < 300) resolve(res.data)
        else reject({ status: res.statusCode, msg: (res.data && res.data.detail) || '请求失败' })
      },
      fail: err => reject({ status: 0, msg: '连不上服务器，请确认后端已启动' })
    })
  })
}

let loginPromise = null
function login(force) {
  const app = getApp()
  if (!force && app.globalData.token) return Promise.resolve(app.globalData.token)
  const saved = wx.getStorageSync('token')
  if (!force && saved) { app.globalData.token = saved; return Promise.resolve(saved) }
  if (loginPromise) return loginPromise
  loginPromise = new Promise(resolve => wx.login({ success: r => resolve(r.code), fail: () => resolve('') }))
    .then(code => raw('POST', '/api/login', { code, device_id: deviceId() }))
    .then(d => {
      app.globalData.token = d.token
      app.globalData.community = d.community
      wx.setStorageSync('token', d.token)
      return d.token
    })
    .finally(() => { loginPromise = null })
  return loginPromise
}

async function request(method, path, data) {
  let token = await login()
  try {
    return await raw(method, path, data, token)
  } catch (e) {
    if (e.status === 401) {
      token = await login(true)
      return raw(method, path, data, token)
    }
    throw e
  }
}

module.exports = {
  get: (p, d) => request('GET', p, d),
  post: (p, d) => request('POST', p, d),
  login
}

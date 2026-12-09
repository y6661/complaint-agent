const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const ADMIN_HTML = fs.readFileSync(path.join(__dirname, '../admin/index.html'), 'utf8')
const ADMIN_SCRIPT = ADMIN_HTML.match(/<script>([\s\S]*)<\/script>/)[1]

function loadAdmin({ apiMap = {}, role = 'admin', perms = [], promptSeq = [] } = {}) {
  const alerts = []
  const prompts = []
  const calls = []
  const elements = new Map()
  const navButtons = []
  const tabMatches = [...ADMIN_HTML.matchAll(/<button[^>]+data-tab="([^"]+)"/g)]
  for (const m of tabMatches) {
    navButtons.push({
      dataset: { tab: m[1] },
      hidden: false,
      style: {},
      classList: { toggle() {} },
      onclick: null,
    })
  }
  function makeEl(id) {
    const el = {
      id,
      innerHTML: '',
      textContent: '',
      value: '',
      hidden: false,
      className: '',
      scrollTop: 0,
      scrollHeight: 0,
      replaceChildren() { this.innerHTML = '' },
      classList: { toggle() {} },
    }
    elements.set(id, el)
    return el
  }
  for (const id of ['main', 'detail', 'me', 'login', 'app', 'nHuman', 'nReview', 'rgVer', 'aHist', 'cap-out', 'wfOut', 'wfGraph', 'dfOut']) {
    makeEl(id)
  }
  const el = id => elements.get(id) || makeEl(id)

  const sandbox = {
    console,
    Math,
    Object,
    Array,
    String,
    Number,
    Boolean,
    Set,
    Map,
    JSON,
    URLSearchParams,
    Proxy,
    Promise,
    encodeURIComponent,
    decodeURIComponent,
    setTimeout: () => 0,
    setInterval: () => 0,
    localStorage: { removeItem() {} },
    location: { hash: '' },
    alert: msg => alerts.push(String(msg)),
    confirm: () => true,
    prompt: (msg, def) => {
      prompts.push({ msg, def })
      return promptSeq.length ? promptSeq.shift() : null
    },
    document: {
      querySelector: sel => sel.startsWith('#') ? el(sel.slice(1)) : el(sel),
      querySelectorAll: sel => sel === 'nav button' ? navButtons : [],
    },
    fetch: async (url, opt = {}) => {
      calls.push({ url, method: opt.method || 'GET', body: opt.body })
      const key = `${opt.method || 'GET'} ${url}`
      if (url === '/admin/api/me') {
        return { ok: true, status: 200, json: async () => ({ name: 'u', role, perms, platform_scoped: false, ticket_meta: { categories: {}, status: {} } }) }
      }
      if (url === '/admin/api/dashboard') {
        return {
          ok: true, status: 200,
          json: async () => ({
            funnel: { n: 0, first_route: {}, closure: {}, protected: 0, note: '' },
            queues: {}, routing: { by_row: {} }, models: {}, vectors: [], executions_failed: 0,
          }),
        }
      }
      const data = apiMap[key] ?? apiMap[url] ?? {}
      return { ok: true, status: 200, json: async () => data }
    },
  }
  sandbox.window = sandbox
  vm.runInNewContext(ADMIN_SCRIPT, sandbox)
  sandbox.ME = { name: 'u', role, perms, platform_scoped: false }
  sandbox.META = { categories: {}, status: {} }
  return { ctx: sandbox, elements, el, alerts, prompts, calls }
}

test('statsView aggregates staff:<name> keys for human decisions', async () => {
  const { ctx, elements } = loadAdmin({
    apiMap: {
      '/admin/api/stats': {
        pending_review: 1,
        decided_by: { rules: 2, 'staff:admin1': 3, 'staff:rev1': 2 },
        waiting_human: 0,
        sessions: 5,
        ai_resolve_rate: 0.8,
        tickets: { open: 1 },
        categories: [{ category: '欺诈', n: 1 }],
      },
    },
  })
  await ctx.statsView()
  const html = elements.get('main').innerHTML
  assert.match(html, /举报 人工决定<\/span><b>5<\/b>/)
  assert.match(html, /举报 规则引擎决定<\/span><b>2<\/b>/)
})

test('kbView hides create and save controls for non-admin roles', async () => {
  const { ctx, elements } = loadAdmin({
    role: 'reviewer',
    perms: ['policy.read'],
    apiMap: {
      '/admin/api/knowledge': [{ name: '01.md', size: 10 }],
      '/admin/api/knowledge/01.md': { name: '01.md', content: '# hi' },
    },
  })
  await ctx.kbView()
  assert.ok(!elements.get('main').innerHTML.includes('newKb()'))
  await ctx.openKb('01.md')
  const detail = elements.get('detail').innerHTML
  assert.ok(!detail.includes('saveKb('))
  assert.ok(detail.includes('readonly'))
})

test('assetsView and assetHist hide edit/import/export/verify/enable/rollback without assets.edit', async () => {
  const { ctx, elements } = loadAdmin({
    role: 'reviewer',
    perms: ['assets.read', 'assets.review'],
    apiMap: {
      '/admin/api/assets?': {
        types: ['phrase'],
        lists: ['watch', 'blacklist'],
        assets: [
          { id: 1, type: 'phrase', value: 'bad', variants: [], exclude_context: '', list: 'watch', category: 'spam', confidence: 0.8, source: 'manual', evidence: 'e', stage_cn: '待审', needs_review: false, version: 1, created_by: 'staff:rm', reviewed_by: '', hits: 0, status: 'pending', verify: null, expires_at: '' },
          { id: 2, type: 'phrase', value: 'old', variants: [], exclude_context: '', list: 'watch', category: 'spam', confidence: 0.8, source: 'manual', evidence: 'e', stage_cn: '停用', needs_review: false, version: 1, created_by: 'staff:rm', reviewed_by: 'staff:adm', hits: 0, status: 'disabled', verify: null, expires_at: '' },
        ],
      },
      '/admin/api/assets/1/history': [{ version: 1, actor: 'staff:rm', note: 'init', created_at: '2026-12-09' }],
    },
  })
  await ctx.assetsView()
  const html = elements.get('main').innerHTML
  assert.ok(html.includes('revAsset(1,true)'))
  assert.ok(!html.includes('assets-export'))
  assert.ok(!html.includes('importAssets()'))
  assert.ok(!html.includes('addAsset()'))
  assert.ok(!html.includes("assetAct(1,'verify')"))
  assert.ok(!html.includes("assetAct(2,'enable')"))
  await ctx.assetHist(1)
  assert.ok(!elements.get('aHist').innerHTML.includes('/rollback'))
})

test('auditView only links to cases when case.read is granted, and capsView checks c.perm', async () => {
  const { ctx, elements } = loadAdmin({
    role: 'auditor',
    perms: ['audit.view', 'capability.read'],
    apiMap: {
      '/admin/api/audit': [{ created_at: '2026-12-09', case_id: 9, no: 'AJ0009', actor: 'staff:admin', action: '读取案件', detail: '{}' }],
      '/admin/api/capabilities': {
        capabilities: [
          { name: 'content.get', title: 't', description: 'd', inputs: {}, outputs: {}, perm: 'case.read', side_effect: 'read', timeout_s: 1, version: 'v1' },
          { name: 'public.ok', title: 't2', description: 'd2', inputs: {}, outputs: {}, perm: 'capability.read', side_effect: 'read', timeout_s: 1, version: 'v1' },
        ],
      },
    },
  })
  await ctx.auditView()
  const auditHtml = elements.get('main').innerHTML
  assert.ok(auditHtml.includes('AJ0009'))
  assert.ok(!auditHtml.includes("show('cases')"))

  await ctx.capsView()
  const capsHtml = elements.get('main').innerHTML
  assert.ok(!capsHtml.includes("capTry('content.get')"))
  assert.ok(capsHtml.includes("capTry('public.ok')"))
})

test('registryView allows rule_manager with rules.edit to change mode and rollback', async () => {
  const { ctx, elements } = loadAdmin({
    role: 'rule_manager',
    perms: ['rules.registry', 'rules.edit'],
    apiMap: {
      '/admin/api/registry': {
        rules: [{ rule_id: 'R1', rule_name: 'test', rule_type: 'risk', conditions_text: 'x', exclusions_text: '', action: { type: 'flag' }, execution_mode: 'shadow', enabled: true, rule_version: 2, hits: {} }],
        conflicts: [],
        rules_version: 'v1',
        days: 30,
      },
      '/admin/api/registry/R1/versions': [{ rule_version: 1, created_at: '2026-12-09', actor: 'staff:rm', note: 'init', body: { execution_mode: 'shadow' } }],
    },
  })
  await ctx.registryView()
  assert.ok(!elements.get('main').innerHTML.includes('<select disabled'))
  await ctx.ruleVersions('R1')
  assert.ok(elements.get('rgVer').innerHTML.includes('rollbackRule'))
})

test('invalid JSON inputs alert cleanly instead of throwing, and scEdit includes platforms', async () => {
  const { ctx, el, alerts, prompts, calls } = loadAdmin({
    role: 'admin',
    perms: ['experiment.run', 'workflow.test', 'release.submit', 'capability.read', 'rules.sandbox', 'scope.manage'],
    promptSeq: ['rule', 'k1', '{bad json', '{bad json'],
  })
  el('exName').value = 'exp1'
  el('exBase').value = 'base1'
  el('exPatch').value = '{bad'
  await ctx.expStart()
  assert.equal(alerts.length, 1)

  el('wfSpec').value = '{bad'
  el('wfInput').value = '{}'
  await ctx.wfCheck()
  await ctx.wfRun()
  assert.equal(alerts.length, 3)

  await ctx.gvCreate()
  await ctx.capTry('c1')
  assert.equal(alerts.length, 5)

  el('dfName').value = 'd_x'
  el('dfType').value = 'float'
  el('dfJson').value = '{bad'
  el('dfMiss').value = 'null'
  el('dfOwner').value = 'a'
  el('dfDesc').value = 'd'
  await ctx.dfPreview()
  await ctx.dfSubmit()
  assert.equal(alerts.length, 7)
  assert.equal(calls.filter(c => c.url !== '/admin/api/me' && c.url !== '/admin/api/dashboard').length, 0)

  await ctx.scEdit('rev_scoped')
  assert.match(prompts[prompts.length - 1].def, /"platforms": \[\]/)
})

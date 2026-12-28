import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AgentApiToken } from '../contracts'
import { locale } from '../i18n'
import Settings from '../pages/Settings.vue'

const wrappers: VueWrapper[] = []
const overlay = {
  props: ['modelValue'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}
const globalOpts = () => ({
  plugins: [
    createPinia(),
    ElementPlus,
    createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    }),
  ],
  stubs: { ElDialog: overlay, ElDrawer: overlay },
})

const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

beforeEach(() => {
  locale.value = 'en-US'
})
afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

function mockApi(handle: (path: string, request: RequestInit) => Response) {
  const fetcher = vi.fn(async (url: string, request: RequestInit = {}) =>
    handle(new URL(url, 'http://localhost').pathname, request),
  )
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

describe('v1.7 Agent MCP Server & Tokens Settings Panel', () => {
  it('lists, issues (showing one-time MCP snippets), and revokes scoped Agent API Tokens', async () => {
    const tokens: AgentApiToken[] = [
      {
        id: 'tok-1',
        created_at: '2026-12-25T08:00:00Z',
        workspace_id: 'ws-1',
        created_by_user_id: 'u-1',
        name: 'Existing Viewer',
        role: 'viewer',
        token_prefix: 'aof_tok_exist001',
        expires_at: '2027-03-25T08:00:00Z',
        last_used_at: null,
        revoked_at: null,
      },
    ]
    const issuedSecret = 'aof_tok_liveSecretReveal987654321'
    const fetcher = mockApi((path, request) => {
      if (path.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
      if (path.endsWith('/settings/models')) return Response.json({ default_profile_id: null, profiles: [] })
      if (path.endsWith('/system/dependencies')) return Response.json({ items: [] })
      if (path.endsWith('/agent-tokens') && (!request.method || request.method === 'GET')) {
        return Response.json(tokens)
      }
      if (path.endsWith('/agent-tokens') && request.method === 'POST') {
        const body = JSON.parse(String(request.body))
        const created = {
          id: 'tok-2',
          created_at: '2026-12-25T09:00:00Z',
          workspace_id: 'ws-1',
          created_by_user_id: 'u-1',
          name: body.name,
          role: body.role,
          token_prefix: issuedSecret.slice(0, 16),
          expires_at: '2027-03-25T09:00:00Z',
          last_used_at: null,
          revoked_at: null,
        }
        tokens.unshift(created)
        return Response.json({ ...created, token: issuedSecret }, { status: 201 })
      }
      if (path.endsWith('/agent-tokens/tok-1/revoke') && request.method === 'POST') {
        const target = tokens.find(t => t.id === 'tok-1')!
        target.revoked_at = '2026-12-25T09:05:00Z'
        return Response.json(target)
      }
      return page([])
    })

    const wrapper = mount(Settings, { global: globalOpts() })
    wrappers.push(wrapper)
    await flushPromises()

    const mcpTab = wrapper.findAll('nav.section-nav button').find(b => b.text().includes('Agent MCP'))
    expect(mcpTab).toBeTruthy()
    await mcpTab!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('Existing Viewer')
    expect(wrapper.text()).toContain('aof_tok_exist001...')
    expect(wrapper.text()).toContain('/mcp')
    expect(wrapper.text()).toContain('python -m app.mcp')

    // Open New Agent Token dialog & submit
    const newBtn = wrapper.findAll('button').find(b => b.text().includes('New Agent Token'))
    expect(newBtn).toBeTruthy()
    await newBtn!.trigger('click')
    await flushPromises()

    const nameInput = wrapper.find('input[placeholder="e.g. Claude Code Local"]')
    await nameInput.setValue('Claude Code Dev')
    await wrapper.get('[data-testid="agent-token-form"]').trigger('submit')
    await flushPromises()

    expect(wrapper.get('[data-testid="issued-agent-token"]').text()).toBe(issuedSecret)
    expect(wrapper.text()).toContain('claude mcp add --transport http agentopsflow')
    expect(wrapper.text()).toContain('AOF_MCP_TOKEN')
    expect(fetcher).toHaveBeenCalledWith(
      expect.stringContaining('/agent-tokens'),
      expect.objectContaining({ method: 'POST' }),
    )

    // Revoke existing token
    const revokeBtns = wrapper.findAll('button').filter(b => b.text().includes('Revoke'))
    expect(revokeBtns.length).toBeGreaterThanOrEqual(1)
    await revokeBtns[revokeBtns.length - 1].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('REVOKED')

    // Bilingual Chinese switch
    locale.value = 'zh-CN'
    await flushPromises()
    expect(wrapper.text()).toContain('Agent MCP Server 与接入令牌')
    expect(wrapper.text()).toContain('新建 Agent 令牌')
  })
})

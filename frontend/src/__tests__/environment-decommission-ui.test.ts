import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { locale } from '../i18n'
import Deployments from '../pages/Deployments.vue'

const wrappers: VueWrapper[] = []
const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

function mountDeployments(projectId = 'proj-1') {
  const wrapper = mount(Deployments, {
    props: { initialProject: projectId },
    global: { plugins: [createPinia(), ElementPlus], stubs: { RouterLink: true } },
    attachTo: document.body,
  })
  wrappers.push(wrapper)
  return wrapper
}

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

describe('CD Environment Decommissioning UI', () => {
  it('allows admin to confirm and decommission an active environment, refreshing cleared state', async () => {
    let envState = {
      id: 'env-live',
      name: 'production',
      compose_project_name: 'aof-target-1-prod',
      deploy_mode: 'REPO_COMPOSE',
      target_type: 'LOCAL_COMPOSE',
      require_manual_approval: true,
      locked_by_release_id: null as string | null,
      current_healthy_release_id: 'rel-healthy-123456' as string | null,
      version_no: 4,
    }
    const idleEnv = {
      id: 'env-idle',
      name: 'staging',
      compose_project_name: 'aof-target-1-staging',
      deploy_mode: 'REPO_COMPOSE',
      target_type: 'LOCAL_COMPOSE',
      require_manual_approval: false,
      locked_by_release_id: null,
      current_healthy_release_id: null,
      version_no: 1,
    }
    const decommCalls: { path: string; body: unknown }[] = []

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, options?: RequestInit) => {
        const path = new URL(url, 'http://localhost').pathname
        if (options?.method === 'POST' && path === '/api/v1/environments/env-live/decommission') {
          const body = JSON.parse(String(options.body))
          decommCalls.push({ path, body })
          envState = {
            ...envState,
            current_healthy_release_id: null,
            version_no: envState.version_no + 1,
          }
          return Response.json(envState)
        }
        if (path.endsWith('/auth/me')) return Response.json({ role: 'admin' })
        if (path.endsWith('/projects')) return page([{ id: 'proj-1', name: 'Demo App' }])
        if (path.endsWith('/environments')) return page([envState, idleEnv])
        if (path.endsWith('/releases')) {
          return page([
            {
              id: 'rel-healthy-123456',
              environment_id: 'env-live',
              image_tag: 'repo-compose:abc123',
              status: 'HEALTHY',
              created_at: '2026-12-25T10:00:00Z',
              version_no: 2,
            },
          ])
        }
        if (path.endsWith('/stack-profile')) return Response.json({ effective: {} })
        return page([])
      }),
    )

    const wrapper = mountDeployments()
    await flushPromises()

    // Only the live environment renders the admin Decommission Environment button.
    const buttons = wrapper.findAll('[data-testid="decommission-env-btn"]')
    expect(buttons).toHaveLength(1)
    expect(buttons[0].text()).toBe('Decommission Environment')

    // Verify zh-CN translation works cleanly.
    locale.value = 'zh-CN'
    await nextTick()
    expect(wrapper.get('[data-testid="decommission-env-btn"]').text()).toBe('下线退役环境')
    locale.value = 'en-US'
    await nextTick()

    await wrapper.get('[data-testid="decommission-env-btn"]').trigger('click')
    await flushPromises()

    const confirmBtn = () =>
      document.body.querySelector('[data-testid="confirm-decommission-btn"]') as HTMLButtonElement
    expect(confirmBtn()).toBeTruthy()
    expect(confirmBtn().disabled).toBe(true)

    const textarea = document.body.querySelector(
      'textarea[data-testid="decommission-reason-input"], [data-testid="decommission-reason-input"] textarea',
    ) as HTMLTextAreaElement
    expect(textarea).toBeTruthy()
    textarea.value = 'Containers stopped on prod host'
    textarea.dispatchEvent(new Event('input'))
    await flushPromises()
    // Still disabled until checkbox is confirmed.
    expect(confirmBtn().disabled).toBe(true)

    const checkbox = document.body.querySelector(
      '[data-testid="decommission-confirm-checkbox"] input[type="checkbox"], input[data-testid="decommission-confirm-checkbox"]',
    ) as HTMLInputElement
    expect(checkbox).toBeTruthy()
    checkbox.click()
    await flushPromises()
    expect(confirmBtn().disabled).toBe(false)

    confirmBtn().click()
    await flushPromises()

    expect(decommCalls).toEqual([
      {
        path: '/api/v1/environments/env-live/decommission',
        body: {
          version_no: 4,
          reason: 'Containers stopped on prod host',
          confirm_external_stopped: true,
        },
      },
    ])
    // List refreshed: live pointer cleared, so no Decommission Environment button remains.
    expect(wrapper.findAll('[data-testid="decommission-env-btn"]')).toHaveLength(0)
  })

  it('hides decommission button for non-admins and disables it when locked or active release exists', async () => {
    const setupFetch = (role: string, locked: string | null, releaseStatus: string) =>
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
          const path = new URL(url, 'http://localhost').pathname
          if (path.endsWith('/auth/me')) return Response.json({ role })
          if (path.endsWith('/projects')) return page([{ id: 'proj-1', name: 'Demo App' }])
          if (path.endsWith('/environments')) {
            return page([
              {
                id: 'env-live',
                name: 'production',
                compose_project_name: 'aof-target-1-prod',
                require_manual_approval: true,
                locked_by_release_id: locked,
                current_healthy_release_id: 'rel-1',
                version_no: 2,
              },
            ])
          }
          if (path.endsWith('/releases')) {
            return page([
              {
                id: 'rel-2',
                environment_id: 'env-live',
                image_tag: 'app:v2',
                status: releaseStatus,
                created_at: '2026-12-25T10:00:00Z',
                version_no: 1,
              },
            ])
          }
          if (path.endsWith('/stack-profile')) return Response.json({ effective: {} })
          return page([])
        }),
      )

    // Operator cannot see the decommission button.
    setupFetch('operator', null, 'HEALTHY')
    const opWrapper = mountDeployments()
    await flushPromises()
    expect(opWrapper.findAll('[data-testid="decommission-env-btn"]')).toHaveLength(0)
    opWrapper.unmount()

    // Admin sees it disabled while a PENDING_APPROVAL release exists.
    setupFetch('admin', null, 'PENDING_APPROVAL')
    const pendingWrapper = mountDeployments()
    await flushPromises()
    const pendingBtn = pendingWrapper.get('[data-testid="decommission-env-btn"]')
    expect(pendingBtn.attributes('disabled')).toBeDefined()
    pendingWrapper.unmount()

    // Admin sees it disabled while environment lock is held.
    setupFetch('admin', 'rel-2', 'HEALTHY')
    const lockedWrapper = mountDeployments()
    await flushPromises()
    const lockedBtn = lockedWrapper.get('[data-testid="decommission-env-btn"]')
    expect(lockedBtn.attributes('disabled')).toBeDefined()
  })
})

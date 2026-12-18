import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api/client.js'
import WorkflowsView from './WorkflowsView.vue'

vi.mock('../api/client.js', () => ({ api: vi.fn() }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

const seat = { id: 1, room_id: 1, room_name: '一号自习室', code: 'A01', status: 'reserved' }
let entries

beforeEach(() => {
  entries = []
  api.mockReset()
  api.mockImplementation(async (path, options = {}) => {
    if (path.startsWith('/rooms')) return [{ id: 1, name: '一号自习室', opening_hours: [] }]
    if (path.startsWith('/seats/')) return seat
    if (path.startsWith('/seats?')) return [seat]
    if (path === '/waitlist' && options.method === 'POST') {
      entries = [{ ...options.body, ...seat, id: 7, status: 'waiting', position: 1 }]
      return entries[0]
    }
    if (path === '/waitlist/7/cancel') {
      entries[0].status = 'cancelled'
      return entries[0]
    }
    if (path === '/waitlist') return structuredClone(entries)
    if (path.startsWith('/reservations')) return []
    throw new Error(`未模拟接口：${path}`)
  })
})

async function clickText(wrapper, text) {
  const button = wrapper.findAll('button').find((node) => node.text() === text)
  expect(button, `应存在按钮：${text}`).toBeTruthy()
  await button.trigger('click')
  await flushPromises()
}

describe('候补入口', () => {
  it('从已占用座位详情加入候补，显示位置并允许退出', async () => {
    const wrapper = mount(WorkflowsView)
    await flushPromises()
    await clickText(wrapper, '详情')
    await clickText(wrapper, '加入候补')
    expect(api).toHaveBeenCalledWith('/waitlist', {
      method: 'POST',
      body: {
        seat_id: 1,
        start_time: expect.stringMatching(/\+08:00$/),
        end_time: expect.stringMatching(/\+08:00$/),
      },
    })
    expect(wrapper.get('#sec-waitlist').text()).toContain('当前排第 1 位')
    await clickText(wrapper, '退出候补')
    expect(api).toHaveBeenCalledWith('/waitlist/7/cancel', { method: 'POST' })
    expect(wrapper.get('#sec-waitlist').text()).toContain('已退出')
    expect(wrapper.get('#sec-waitlist').text()).not.toContain('退出候补')
    wrapper.unmount()
  })

  it('显示递补预约和失败原因，已处理记录不再提供退出按钮', async () => {
    entries = [
      { ...seat, id: 7, status: 'promoted', reservation_id: 22, reason: '空位自动递补成功' },
      { ...seat, id: 8, status: 'skipped', reason: '当前处于禁约期' },
    ]
    const wrapper = mount(WorkflowsView)
    await flushPromises()
    const section = wrapper.get('#sec-waitlist')
    expect(section.text()).toContain('已生成预约 #22')
    expect(section.text()).toContain('当前处于禁约期')
    expect(section.text()).not.toContain('退出候补')
    wrapper.unmount()
  })

  it('未选座位时提示操作，服务端拒绝加入时显示原因', async () => {
    const wrapper = mount(WorkflowsView)
    await flushPromises()
    await clickText(wrapper, '加入候补')
    expect(wrapper.text()).toContain('请先点座位详情')
    await clickText(wrapper, '详情')
    api.mockRejectedValueOnce(new Error('该时段有空位，请直接预约'))
    await clickText(wrapper, '加入候补')
    expect(wrapper.text()).toContain('该时段有空位，请直接预约')
    wrapper.unmount()
  })
})

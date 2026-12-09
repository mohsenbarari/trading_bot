import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import CommodityInferenceSelectionModal from './CommodityInferenceSelectionModal.vue'

const candidates = [
  {
    commodity_id: 11,
    commodity_code: 'COIN',
    commodity_name: 'سکه',
    center_project_price: 1000,
    lower_project_price: 950,
    upper_project_price: 1050,
  },
]

async function mountSelector(overrides: Record<string, unknown> = {}) {
  const wrapper = mount(CommodityInferenceSelectionModal, {
    props: {
      candidates,
      editCandidates: candidates,
      ...overrides,
    },
    attachTo: document.body,
  })
  await wrapper.vm.$nextTick()
  return wrapper
}

function pressEscape() {
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
}

describe('CommodityInferenceSelectionModal.vue', () => {
  it('closes on Escape and keeps the dialog a11y contract', async () => {
    const wrapper = await mountSelector()
    const dialog = wrapper.get('[data-test="commodity-inference-selector"]')
    expect(dialog.attributes('role')).toBe('dialog')
    expect(dialog.attributes('aria-modal')).toBe('true')
    expect(dialog.attributes('aria-labelledby')).toBeTruthy()

    pressEscape()
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('cancel')).toHaveLength(1)
    wrapper.unmount()
  })

  it('keeps an explicit cancel control and never emits select on Escape', async () => {
    const wrapper = await mountSelector()
    pressEscape()
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('select')).toBeUndefined()

    await wrapper.get('[data-test="commodity-inference-cancel"]').trigger('click')
    expect(wrapper.emitted('cancel')).toHaveLength(2)
    wrapper.unmount()
  })

  it('confirms a unique suggestion without opening the free-text editor', async () => {
    const wrapper = await mountSelector()
    expect(wrapper.find('[data-test="commodity-inference-suggestion"]').exists()).toBe(true)
    await wrapper.get('[data-test="commodity-inference-confirm"]').trigger('click')
    expect(wrapper.emitted('select')?.[0]?.[0]).toMatchObject({ commodity_id: 11 })
    expect(wrapper.emitted('select')?.[0]?.[1]).toBe(false)
    wrapper.unmount()
  })
})

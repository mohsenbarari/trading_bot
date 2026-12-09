import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@vue-leaflet/vue-leaflet', () => ({
  LMap: {
    name: 'LMap',
    props: ['zoom', 'center', 'useGlobalLeaflet', 'options'],
    template: '<div class="l-map-stub"><slot /></div>',
  },
  LTileLayer: {
    name: 'LTileLayer',
    props: ['url'],
    template: '<div class="l-tile-layer-stub"></div>',
  },
  LMarker: {
    name: 'LMarker',
    props: ['latLng'],
    template: '<div class="l-marker-stub"><slot /></div>',
  },
  LIcon: {
    name: 'LIcon',
    props: ['iconSize', 'iconAnchor', 'className'],
    template: '<div class="l-icon-stub"><slot /></div>',
  },
}))

const mountLocationModal = async (location: { lat?: number, lng?: number, latitude?: number, longitude?: number } | null) => {
  const ChatLocationModal = (await import('./ChatLocationModal.vue')).default
  return mount(ChatLocationModal, {
    props: { location },
    global: {
      stubs: {
        teleport: true,
        transition: false,
      },
    },
  })
}

describe('ChatLocationModal.vue', () => {
  it('renders the pin through LMarker/LIcon so it tracks the map coordinates', async () => {
    const wrapper = await mountLocationModal({ lat: 35.7, lng: 51.4 })

    const marker = wrapper.getComponent({ name: 'LMarker' })
    expect(marker.props('latLng')).toEqual([35.7, 51.4])

    const icon = wrapper.getComponent({ name: 'LIcon' })
    expect(icon.props('iconSize')).toEqual([36, 48])
    expect(icon.props('iconAnchor')).toEqual([18, 48])
    expect(icon.props('className')).toBe('location-map-pin-icon')

    const pin = wrapper.get('.location-map-pin')
    expect(pin.element.tagName.toLowerCase()).toBe('svg')
    expect(pin.attributes('fill')).toBe('var(--md-sys-color-error)')

    await wrapper.setProps({ location: { lat: 36.1, lng: 52.2 } })

    expect(wrapper.getComponent({ name: 'LMarker' }).props('latLng')).toEqual([36.1, 52.2])
    expect(wrapper.getComponent({ name: 'LMap' }).props('center')).toEqual([36.1, 52.2])
  })

  it('accepts latitude/longitude aliases and never renders a fixed .center-pin overlay', async () => {
    const wrapper = await mountLocationModal({ latitude: 34.5, longitude: 50.1 })

    expect(wrapper.getComponent({ name: 'LMarker' }).props('latLng')).toEqual([34.5, 50.1])
    expect(wrapper.find('.center-pin').exists()).toBe(false)
  })

  it('emits close from the header close button and from the Escape key', async () => {
    const wrapper = await mountLocationModal({ lat: 35.7, lng: 51.4 })

    const closeButton = wrapper.get('button[aria-label="بستن نقشه"]')
    await closeButton.trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('close')).toHaveLength(2)
    wrapper.unmount()
  })
})

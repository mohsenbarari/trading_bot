import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import AppSkeleton from './AppSkeleton.vue'

const skeletonSource = readFileSync(
  resolve(process.cwd(), 'src/components/ui/AppSkeleton.vue'),
  'utf8',
)

describe('AppSkeleton.vue', () => {
  it('renders a hidden single-line text placeholder by default', () => {
    const wrapper = mount(AppSkeleton)

    expect(wrapper.get('.ui-skeleton').attributes('aria-hidden')).toBe('true')
    expect(wrapper.get('.ui-skeleton').classes()).toContain('ui-skeleton--text')
    expect(wrapper.findAll('.ui-skeleton__line')).toHaveLength(1)
    wrapper.unmount()
  })

  it('renders the requested number of text lines', () => {
    const wrapper = mount(AppSkeleton, { props: { variant: 'text', lines: 4 } })

    expect(wrapper.findAll('.ui-skeleton__line')).toHaveLength(4)
    expect(wrapper.get('.ui-skeleton').classes()).toContain('ui-skeleton--multiline')
    wrapper.unmount()
  })

  it('renders rect, circle and card variants', () => {
    const rect = mount(AppSkeleton, {
      props: { variant: 'rect', width: '220px', height: '88px' },
    })
    expect(rect.get('.ui-skeleton').classes()).toContain('ui-skeleton--rect')
    expect(rect.get('.ui-skeleton').attributes('style')).toContain('width: 220px')
    expect(rect.get('.ui-skeleton').attributes('style')).toContain('height: 88px')
    expect(rect.find('.ui-skeleton__shape').exists()).toBe(true)
    rect.unmount()

    const circle = mount(AppSkeleton, { props: { variant: 'circle' } })
    expect(circle.get('.ui-skeleton').classes()).toContain('ui-skeleton--circle')
    expect(circle.find('.ui-skeleton__shape').exists()).toBe(true)
    circle.unmount()

    const card = mount(AppSkeleton, { props: { variant: 'card' } })
    expect(card.get('.ui-skeleton').classes()).toContain('ui-skeleton--card')
    expect(card.find('.ui-skeleton__media').exists()).toBe(true)
    expect(card.findAll('.ui-skeleton__line').length).toBeGreaterThan(0)
    card.unmount()
  })

  it('keeps the subtle shimmer but turns static under reduced motion', () => {
    expect(skeletonSource).toContain('var(--md-sys-color-surface-container-highest)')
    expect(skeletonSource).toContain('animation: ui-skeleton-shimmer')
    expect(skeletonSource).toMatch(/@media \(prefers-reduced-motion: reduce\)/)
    expect(skeletonSource).toMatch(/animation:\s*none/)
  })
})

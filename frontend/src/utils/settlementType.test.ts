import { describe, expect, it } from 'vitest'

import { buildOfferDraftText } from './offerDraftText'
import {
  normalizeSettlementType,
  offerDraftPrefix,
  offerSettlementLabel,
  tradeSettlementLabel,
} from './settlementType'

describe('settlement type presentation', () => {
  it('uses explicit offer and trade labels for every settlement mode', () => {
    expect(offerSettlementLabel('cash')).toBe('نقد حاضر ☀️')
    expect(offerSettlementLabel('tomorrow')).toBe('فردا 📆')
    expect(offerSettlementLabel('day_after_tomorrow')).toBe('پس‌فردا ⚠️')
    expect(tradeSettlementLabel('cash')).toBe('نقد حاضر')
    expect(tradeSettlementLabel('tomorrow')).toBe('فردایی')
    expect(tradeSettlementLabel('day_after_tomorrow')).toBe('پس‌فردایی')
  })

  it('normalizes rolling-client settlement values and falls back to cash', () => {
    expect(normalizeSettlementType('cash')).toBe('cash')
    expect(normalizeSettlementType('tomorrow')).toBe('tomorrow')
    expect(normalizeSettlementType('day_after_tomorrow')).toBe('day_after_tomorrow')
    expect(normalizeSettlementType(undefined)).toBe('cash')
    expect(normalizeSettlementType('unknown')).toBe('cash')
  })

  it('builds drafts with grammar accepted by the strict parser', () => {
    expect(offerDraftPrefix('buy', 'cash')).toBe('خ نقد')
    expect(offerDraftPrefix('buy', 'day_after_tomorrow')).toBe('خ پس')
    expect(offerDraftPrefix('sell', 'tomorrow')).toBe('ف ف')
    expect(offerDraftPrefix('sell', 'day_after_tomorrow')).toBe('ف پس')
    expect(buildOfferDraftText({
      trade_type: 'sell',
      settlement_type: 'tomorrow',
      commodity_name: 'ربع بهار',
      quantity: 40,
      price: 178000,
      is_wholesale: false,
      lot_sizes: [10, 30],
      notes: 'تحویل بازار',
    })).toBe('ف ف ربع بهار 40 عدد 178000 10 30: تحویل بازار')
    expect(buildOfferDraftText({
      trade_type: 'buy',
      settlement_type: 'day_after_tomorrow',
      commodity_name: 'ربع بهار',
      quantity: 40,
      price: 178000,
      is_wholesale: true,
      lot_sizes: null,
      notes: null,
    })).toBe('خ پس ربع بهار 40 عدد 178000 یکجا')
  })
})

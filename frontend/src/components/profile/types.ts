import type { Component } from 'vue'
import type { SettlementType } from '../../utils/settlementType'

export type ProfileProjection = 'self' | 'public' | 'admin'

export type ProfileSurfaceStatus = 'loading' | 'error' | 'ready'

export type ProfileStatItem = {
  key: string
  label: string
  value: string
}

export type ProfileActionTone = 'neutral' | 'primary' | 'success' | 'warning' | 'danger' | 'info'

export type ProfileActionItem = {
  key: string
  label: string
  description?: string | null
  disabled?: boolean
  tone?: ProfileActionTone
  className?: string | string[] | Record<string, boolean>
  icon?: Component
}

export type ProfileCustomerContext = {
  managementName: string
  ownerAccountName?: string | null
  customerTier?: string | null
  showTier?: boolean
}

export type ProfileAccountantRelation = {
  accountant_user_id?: number | null
  accountant_account_name?: string | null
  relation_display_name: string
  duty_description?: string | null
}

export type ProfileCustomerRelation = {
  customer_user_id?: number | null
  customer_account_name?: string | null
  management_name: string
  customer_tier: 'tier1' | 'tier2'
}

export type ProfileFilterOption = {
  value: string
  label: string
}

export type ProfilePresetChipOption = {
  key: string
  label: string
}

export type ProfileTradeHistoryItem = {
  id: number
  trade_number: number
  created_at: string
  offer_user_id?: number | null
  offer_user_name?: string | null
  offer_user_profile_user_id?: number | null
  offer_user_profile_account_name?: string | null
  responder_user_id?: number | null
  responder_user_name?: string | null
  responder_user_profile_user_id?: number | null
  responder_user_profile_account_name?: string | null
  counterparty_user_id?: number | null
  counterparty_name?: string | null
  counterparty_profile_user_id?: number | null
  counterparty_profile_account_name?: string | null
  customer_context_visible?: boolean
  customer_context_user_id?: number | null
  customer_context_management_name?: string | null
  customer_context_tier?: 'tier1' | 'tier2' | null
  quantity: number
  commodity_name: string
  price: number
  trade_type?: string
  settlement_type?: SettlementType
  trade_path_kind?: string | null
  trade_path_summary?: string | null
}

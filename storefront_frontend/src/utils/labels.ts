/** Shared Persian labels for storefront order/side/approval vocabulary. */

export type StatusTone = 'warning' | 'success' | 'danger' | 'neutral'

export function orderStatusLabel(status: string | null | undefined): string {
  switch ((status ?? '').toLowerCase()) {
    case 'pending':
      return 'در انتظار تأیید'
    case 'approved':
      return 'تأیید شده'
    case 'rejected':
      return 'رد شده'
    case 'expired':
      return 'منقضی'
    case 'cancelled':
    case 'canceled':
      return 'لغو شده'
    default:
      return status || 'نامشخص'
  }
}

export function orderStatusTone(status: string | null | undefined): StatusTone {
  switch ((status ?? '').toLowerCase()) {
    case 'approved':
      return 'success'
    case 'rejected':
      return 'danger'
    case 'pending':
      return 'warning'
    default:
      return 'neutral'
  }
}

export function sideLabel(side: string | null | undefined): string {
  return side === 'sell' ? 'فروش' : 'خرید'
}

export function approvalModeLabel(mode: string | null | undefined): string {
  if (mode === 'auto_approve') return 'تأیید خودکار سفارش‌ها'
  return 'تأیید دستی توسط مدیر مجموعه'
}

export function approvalModeDescription(mode: string | null | undefined): string {
  if (mode === 'auto_approve') {
    return 'سفارش‌های شما بلافاصله پس از ثبت، تأیید می‌شوند.'
  }
  return 'سفارش شما پس از ثبت، در انتظار بررسی و تأیید مدیر مجموعه قرار می‌گیرد.'
}

export function sideTone(side: string | null | undefined): 'buy' | 'sell' {
  return side === 'sell' ? 'sell' : 'buy'
}

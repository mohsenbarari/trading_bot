export const SUPER_ADMIN_ROLE = 'مدیر ارشد'
export const MIDDLE_MANAGER_ROLE = 'مدیر میانی'

export interface RoleOption {
  value: string
  label: string
}

const FULL_INVITABLE_ROLE_OPTIONS: RoleOption[] = [
  { value: 'تماشا', label: 'تماشا' },
  { value: 'عادی', label: 'عادی' },
  { value: 'پلیس', label: 'پلیس' },
  { value: 'مدیر میانی', label: 'مدیر میانی' },
]

const MIDDLE_MANAGER_INVITABLE_ROLE_OPTIONS: RoleOption[] = [
  { value: 'تماشا', label: 'تماشا' },
  { value: 'عادی', label: 'عادی' },
]

function readCachedCurrentUserSummary(): Record<string, unknown> | null {
  try {
    const raw = localStorage.getItem('current_user_summary')
    if (!raw) return null
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed as Record<string, unknown> : null
  } catch {
    return null
  }
}

export function readCachedCurrentUserRole(): string | null {
  const summary = readCachedCurrentUserSummary()
  return typeof summary?.role === 'string' ? summary.role : null
}

export function isAdminRoleValue(role: string | null | undefined): boolean {
  return role === SUPER_ADMIN_ROLE || role === MIDDLE_MANAGER_ROLE
}

/**
 * Admin hub destinations. The key set is the single vocabulary shared by the
 * router meta, AdminView sub-pages, and the Operations hub M3 list.
 */
export type AdminSectionKey =
  | 'create_invitation'
  | 'create_channel'
  | 'manage_users'
  | 'manage_commodities'
  | 'admin_messages'
  | 'settings'

export function isSuperAdminRole(role: string | null | undefined): boolean {
  return role === SUPER_ADMIN_ROLE
}

export function isMiddleManagerRole(role: string | null | undefined): boolean {
  return role === MIDDLE_MANAGER_ROLE
}

/**
 * Frontend mirror of the backend authorization split:
 * - `verify_admin_or_dev_key` owns invitations + user management.
 * - `verify_super_admin_or_dev_key` owns channels, commodities, admin
 *   messages, and system settings.
 * Unknown sections and non-admin roles are denied (fail closed).
 */
export function canAccessAdminSection(
  role: string | null | undefined,
  section: AdminSectionKey | string,
): boolean {
  switch (section) {
    case 'create_invitation':
    case 'manage_users':
      return isAdminRoleValue(role)
    case 'create_channel':
    case 'manage_commodities':
    case 'admin_messages':
    case 'settings':
      return isSuperAdminRole(role)
    default:
      return false
  }
}

export function isCachedMiddleManager(): boolean {
  return readCachedCurrentUserRole() === MIDDLE_MANAGER_ROLE
}

export function isCachedSuperAdmin(): boolean {
  return readCachedCurrentUserRole() === SUPER_ADMIN_ROLE
}

export function getInvitableRoleOptions(role: string | null | undefined = readCachedCurrentUserRole()): RoleOption[] {
  if (role === MIDDLE_MANAGER_ROLE) {
    return [...MIDDLE_MANAGER_INVITABLE_ROLE_OPTIONS]
  }
  return [...FULL_INVITABLE_ROLE_OPTIONS]
}
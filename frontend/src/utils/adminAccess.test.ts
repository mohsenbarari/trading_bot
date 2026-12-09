import { beforeEach, describe, expect, it } from 'vitest'
import {
  MIDDLE_MANAGER_ROLE,
  SUPER_ADMIN_ROLE,
  canAccessAdminSection,
  getInvitableRoleOptions,
  isAdminRoleValue,
  isCachedMiddleManager,
  isCachedSuperAdmin,
  isMiddleManagerRole,
  isSuperAdminRole,
  readCachedCurrentUserRole,
} from './adminAccess'

const ORDINARY_ROLE = 'عادی'
const ALL_ADMIN_SECTIONS = [
  'create_invitation',
  'create_channel',
  'manage_users',
  'manage_commodities',
  'admin_messages',
  'settings',
] as const
const MIDDLE_MANAGER_SECTIONS = ['create_invitation', 'manage_users']
const SUPER_ADMIN_SECTIONS = ALL_ADMIN_SECTIONS

function allowedSections(role: string | null | undefined) {
  return ALL_ADMIN_SECTIONS.filter((section) => canAccessAdminSection(role, section))
}

describe('adminAccess', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('keeps the shared role vocabulary stable', () => {
    expect(SUPER_ADMIN_ROLE).toBe('مدیر ارشد')
    expect(MIDDLE_MANAGER_ROLE).toBe('مدیر میانی')
  })

  it('classifies only the two admin roles as admin roles', () => {
    expect(isAdminRoleValue(SUPER_ADMIN_ROLE)).toBe(true)
    expect(isAdminRoleValue(MIDDLE_MANAGER_ROLE)).toBe(true)
    for (const role of [ORDINARY_ROLE, 'تماشا', 'پلیس', '', null, undefined, 'admin']) {
      expect(isAdminRoleValue(role)).toBe(false)
    }
  })

  it('separates super admins from middle managers', () => {
    expect(isSuperAdminRole(SUPER_ADMIN_ROLE)).toBe(true)
    expect(isSuperAdminRole(MIDDLE_MANAGER_ROLE)).toBe(false)
    expect(isSuperAdminRole(null)).toBe(false)
    expect(isSuperAdminRole(undefined)).toBe(false)

    expect(isMiddleManagerRole(MIDDLE_MANAGER_ROLE)).toBe(true)
    expect(isMiddleManagerRole(SUPER_ADMIN_ROLE)).toBe(false)
    expect(isMiddleManagerRole('')).toBe(false)
    expect(isMiddleManagerRole(null)).toBe(false)
    expect(isMiddleManagerRole(undefined)).toBe(false)
  })

  it('grants super admins every admin section', () => {
    expect(allowedSections(SUPER_ADMIN_ROLE)).toEqual([...SUPER_ADMIN_SECTIONS])
  })

  it('limits middle managers to invitations and user management', () => {
    expect(allowedSections(MIDDLE_MANAGER_ROLE)).toEqual(MIDDLE_MANAGER_SECTIONS)
  })

  it('denies ordinary, empty, and missing roles for every section', () => {
    for (const role of [ORDINARY_ROLE, 'تماشا', '', null, undefined]) {
      expect(allowedSections(role)).toEqual([])
    }
  })

  it('fails closed for unknown section keys', () => {
    for (const role of [SUPER_ADMIN_ROLE, MIDDLE_MANAGER_ROLE, ORDINARY_ROLE, null]) {
      expect(canAccessAdminSection(role, 'unknown_section')).toBe(false)
      expect(canAccessAdminSection(role, 'user_profile')).toBe(false)
      expect(canAccessAdminSection(role, '')).toBe(false)
    }
  })

  it('reads the cached role for the cached identity helpers', () => {
    expect(readCachedCurrentUserRole()).toBeNull()
    expect(isCachedSuperAdmin()).toBe(false)
    expect(isCachedMiddleManager()).toBe(false)

    localStorage.setItem('current_user_summary', JSON.stringify({ role: SUPER_ADMIN_ROLE }))
    expect(readCachedCurrentUserRole()).toBe(SUPER_ADMIN_ROLE)
    expect(isCachedSuperAdmin()).toBe(true)
    expect(isCachedMiddleManager()).toBe(false)

    localStorage.setItem('current_user_summary', JSON.stringify({ role: MIDDLE_MANAGER_ROLE }))
    expect(isCachedSuperAdmin()).toBe(false)
    expect(isCachedMiddleManager()).toBe(true)

    localStorage.setItem('current_user_summary', 'not-json')
    expect(readCachedCurrentUserRole()).toBeNull()
  })

  it('keeps the invitable role options bounded by the active role', () => {
    expect(getInvitableRoleOptions(SUPER_ADMIN_ROLE).map((option) => option.value)).toEqual([
      'تماشا',
      'عادی',
      'پلیس',
      'مدیر میانی',
    ])
    expect(getInvitableRoleOptions(MIDDLE_MANAGER_ROLE).map((option) => option.value)).toEqual([
      'تماشا',
      'عادی',
    ])
  })
})

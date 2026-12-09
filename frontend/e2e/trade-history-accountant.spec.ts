/// <reference types="node" />

import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test'
import moment from 'moment-jalaali'

import {
  alignE2ETradeNumberSequence,
  getE2EBackendBaseUrl,
  runPythonInApp as runPythonInConfiguredApp,
} from './helpers/mutationRuntime'
import { primeAuthSession } from './helpers/auth'

const BACKEND_BASE_URL = getE2EBackendBaseUrl()
const PERSIAN_DIGITS = ['۰', '۱', '۲', '۳', '۴', '۵', '۶', '۷', '۸', '۹']

interface SessionUser {
  userId: number
  accountName: string
  accessToken: string
  refreshToken: string
}

interface TradeHistoryFixture {
  viewer: SessionUser
  counterpartyOwnerId: number
  counterpartyOwnerAccountName: string
  counterpartyAccountantId: number
  counterpartyAccountantAccountName: string
  relationDisplayName: string
}

interface TradeRealtimeFixture {
  viewer: SessionUser
  counterpartyOwnerId: number
  counterpartyOwnerAccountName: string
  counterpartyAccountantId: number
  counterpartyAccountantAccountName: string
  relationDisplayName: string
  offerId: number
  offerQuantity: number
}

interface PublicProfileHistoryFilterFixture {
  viewer: SessionUser
  targetUserId: number
  targetAccountName: string
  targetMobileNumber: string
  targetAddress: string
  goldCommodityName: string
  silverCommodityName: string
  recentMutualTradeNumber: number
  mediumMutualTradeNumber: number
  oldMutualTradeNumber: number
  otherCounterpartyTradeNumber: number
  narrowFromDate: string
  narrowToDate: string
  wideFromDate: string
  wideToDate: string
}

interface PublicProfilePresenceFixture {
  viewer: SessionUser
  onlineTargetUserId: number
  onlineTargetAccountName: string
  offlineTargetUserId: number
  offlineTargetAccountName: string
}

interface PublicProfileBlockedMarketFixture {
  viewer: SessionUser
  targetUserId: number
  targetAccountName: string
  offerNote: string
  tradeAmount: number
}

function runPythonInApp<T>(script: string): T {
  return runPythonInConfiguredApp<T>(script, 'trade history accountant seed helper')
}

function seedTradeHistoryFixture(label: string): TradeHistoryFixture {
  return runPythonInApp<TradeHistoryFixture>(`
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, func

from core.db import AsyncSessionLocal
from core.enums import UserRole
from core.security import create_access_token, create_refresh_token
from core.services.session_service import hash_token
from models.accountant_relation import AccountantRelation, AccountantRelationStatus
from models.commodity import Commodity
from models.session import Platform, UserSession
from models.trade import Trade, TradeStatus, TradeType
from models.user import User

label = ${JSON.stringify(label)}

def random_mobile():
    mobile_seed = int(uuid.uuid4().hex[:9], 16) % 1000000000
    return f"09{mobile_seed:09d}"

async def main():
    suffix = uuid.uuid4().hex[:10]
    relation_display_name = 'حسابدار فروش'

    async with AsyncSessionLocal() as db:
        viewer = User(
            account_name=f"pw_trade_viewer_{label}_{suffix}",
            mobile_number=random_mobile(),
            full_name='Playwright Trade Viewer',
            address='Playwright Trade History Viewer',
            role=UserRole.STANDARD,
            has_bot_access=True,
            max_sessions=1,
        )
        counterparty_owner = User(
            account_name=f"pw_trade_owner_{label}_{suffix}",
            mobile_number=random_mobile(),
            full_name='Playwright Counterparty Owner',
            address='Playwright Counterparty Owner',
            role=UserRole.STANDARD,
            has_bot_access=True,
            max_sessions=1,
        )
        counterparty_accountant = User(
            account_name=f"pw_trade_acct_{label}_{suffix}",
            mobile_number=random_mobile(),
            full_name=relation_display_name,
            address='Playwright Counterparty Accountant',
            role=UserRole.STANDARD,
            has_bot_access=False,
            max_sessions=1,
        )
        commodity = Commodity(name=f"PW Trade Commodity {suffix}")

        db.add_all([viewer, counterparty_owner, counterparty_accountant, commodity])
        await db.flush()

        relation = AccountantRelation(
            owner_user_id=counterparty_owner.id,
            accountant_user_id=counterparty_accountant.id,
            created_by_user_id=counterparty_owner.id,
            invitation_token=uuid.uuid4().hex,
            global_account_name=counterparty_accountant.account_name,
            relation_display_name=relation_display_name,
            mobile_number=counterparty_accountant.mobile_number,
            status=AccountantRelationStatus.ACTIVE,
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            activated_at=datetime.now(timezone.utc),
        )
        db.add(relation)

        base_trade_number = 1000000 + (int(uuid.uuid4().hex[:7], 16) % 9000000)
        trade = Trade(
          trade_number=base_trade_number,
            offer_id=None,
            offer_user_id=counterparty_accountant.id,
            offer_user_mobile=counterparty_accountant.mobile_number,
            responder_user_id=viewer.id,
            responder_user_mobile=viewer.mobile_number,
            actor_user_id=viewer.id,
            commodity_id=commodity.id,
            trade_type=TradeType.BUY,
            quantity=3,
            price=543210,
            status=TradeStatus.COMPLETED,
        )
        db.add(trade)

        refresh_token = create_refresh_token(subject=viewer.id)
        session = UserSession(
            user_id=viewer.id,
            device_name='Playwright Trade History Device',
            device_ip='127.0.0.1',
            platform=Platform.WEB,
            refresh_token_hash=hash_token(refresh_token),
            is_primary=True,
            is_active=True,
            expires_at=None,
        )
        db.add(session)
        await db.flush()

        access_token = create_access_token(
            subject=viewer.id,
            expires_delta=timedelta(minutes=60),
            session_id=str(session.id),
        )

        await db.commit()

    print(json.dumps({
        'viewer': {
            'userId': viewer.id,
            'accountName': viewer.account_name,
            'accessToken': access_token,
            'refreshToken': refresh_token,
        },
        'counterpartyOwnerId': counterparty_owner.id,
        'counterpartyOwnerAccountName': counterparty_owner.account_name,
        'counterpartyAccountantId': counterparty_accountant.id,
        'counterpartyAccountantAccountName': counterparty_accountant.account_name,
        'relationDisplayName': relation_display_name,
    }))

asyncio.run(main())
`)
}

function seedTradeRealtimeFixture(label: string): TradeRealtimeFixture {
  return runPythonInApp<TradeRealtimeFixture>(`
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

from core.db import AsyncSessionLocal
from core.enums import UserRole
from core.security import create_access_token, create_refresh_token
from core.services.session_service import hash_token
from models.accountant_relation import AccountantRelation, AccountantRelationStatus
from models.commodity import Commodity
from models.offer import Offer, OfferStatus, OfferType
from models.session import Platform, UserSession
from models.user import User

label = ${JSON.stringify(label)}

def random_mobile():
  mobile_seed = int(uuid.uuid4().hex[:9], 16) % 1000000000
  return f"09{mobile_seed:09d}"

async def main():
  suffix = uuid.uuid4().hex[:10]
  relation_display_name = 'حسابدار فروش'

  async with AsyncSessionLocal() as db:
    viewer = User(
      account_name=f"pw_trade_rt_viewer_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Trade Realtime Viewer',
      address='Playwright Trade Realtime Viewer',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    counterparty_owner = User(
      account_name=f"pw_trade_rt_owner_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Trade Realtime Owner',
      address='Playwright Trade Realtime Owner',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    counterparty_accountant = User(
      account_name=f"pw_trade_rt_acct_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name=relation_display_name,
      address='Playwright Trade Realtime Accountant',
      role=UserRole.STANDARD,
      has_bot_access=False,
      max_sessions=1,
    )
    commodity = Commodity(name=f"PW Trade Realtime Commodity {suffix[:6]}")

    db.add_all([viewer, counterparty_owner, counterparty_accountant, commodity])
    await db.flush()

    relation = AccountantRelation(
      owner_user_id=counterparty_owner.id,
      accountant_user_id=counterparty_accountant.id,
      created_by_user_id=counterparty_owner.id,
      invitation_token=uuid.uuid4().hex,
      global_account_name=counterparty_accountant.account_name,
      relation_display_name=relation_display_name,
      mobile_number=counterparty_accountant.mobile_number,
      status=AccountantRelationStatus.ACTIVE,
      expires_at=datetime.now(timezone.utc) + timedelta(days=30),
      activated_at=datetime.now(timezone.utc),
    )
    db.add(relation)

    offer = Offer(
      user_id=counterparty_accountant.id,
      actor_user_id=counterparty_accountant.id,
      home_server='iran',
      offer_type=OfferType.SELL,
      commodity_id=commodity.id,
      quantity=3,
      remaining_quantity=3,
      price=543210,
      is_wholesale=True,
      lot_sizes=None,
      original_lot_sizes=None,
      status=OfferStatus.ACTIVE,
      notes='Playwright trade realtime offer',
    )
    db.add(offer)

    refresh_token = create_refresh_token(subject=viewer.id)
    session = UserSession(
      user_id=viewer.id,
      device_name='Playwright Trade Realtime Device',
      device_ip='127.0.0.1',
      platform=Platform.WEB,
      refresh_token_hash=hash_token(refresh_token),
      is_primary=True,
      is_active=True,
      expires_at=None,
    )
    db.add(session)
    await db.flush()

    access_token = create_access_token(
      subject=viewer.id,
      expires_delta=timedelta(minutes=60),
      session_id=str(session.id),
    )

    await db.commit()

  print(json.dumps({
    'viewer': {
      'userId': viewer.id,
      'accountName': viewer.account_name,
      'accessToken': access_token,
      'refreshToken': refresh_token,
    },
    'counterpartyOwnerId': counterparty_owner.id,
    'counterpartyOwnerAccountName': counterparty_owner.account_name,
    'counterpartyAccountantId': counterparty_accountant.id,
    'counterpartyAccountantAccountName': counterparty_accountant.account_name,
    'relationDisplayName': relation_display_name,
    'offerId': offer.id,
    'offerQuantity': 3,
  }))

asyncio.run(main())
`)
}

function seedPublicProfileHistoryFilterFixture(label: string): PublicProfileHistoryFilterFixture {
  return runPythonInApp<PublicProfileHistoryFilterFixture>(`
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, func

from core.db import AsyncSessionLocal
from core.enums import UserRole
from core.security import create_access_token, create_refresh_token
from core.services.session_service import hash_token
from models.commodity import Commodity
from models.session import Platform, UserSession
from models.trade import Trade, TradeStatus, TradeType
from models.user import User

label = ${JSON.stringify(label)}

def random_mobile():
  mobile_seed = int(uuid.uuid4().hex[:9], 16) % 1000000000
  return f"09{mobile_seed:09d}"

async def main():
  suffix = uuid.uuid4().hex[:10]
  now = datetime.utcnow()
  narrow_from = (now - timedelta(days=45)).date().isoformat()
  narrow_to = now.date().isoformat()
  wide_from = (now - timedelta(days=365)).date().isoformat()
  wide_to = now.date().isoformat()

  async with AsyncSessionLocal() as db:
    viewer = User(
      account_name=f"pw_pp_hist_viewer_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile History Viewer',
      address='Playwright Public Profile History Viewer',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    target = User(
      account_name=f"pw_pp_hist_target_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile History Target',
      address='Playwright Public Profile History Target',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    other = User(
      account_name=f"pw_pp_hist_other_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile History Other',
      address='Playwright Public Profile History Other',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    gold = Commodity(name=f"PW History Gold {suffix[:5]}")
    silver = Commodity(name=f"PW History Silver {suffix[:5]}")

    db.add_all([viewer, target, other, gold, silver])
    await db.flush()

    base_trade_number = 1000000 + (int(uuid.uuid4().hex[:7], 16) % 9000000)

    recent_mutual = Trade(
      trade_number=base_trade_number,
      offer_id=None,
      offer_user_id=target.id,
      offer_user_mobile=target.mobile_number,
      responder_user_id=viewer.id,
      responder_user_mobile=viewer.mobile_number,
      actor_user_id=viewer.id,
      commodity_id=gold.id,
      trade_type=TradeType.BUY,
      quantity=1,
      price=111000,
      status=TradeStatus.COMPLETED,
      created_at=now - timedelta(days=10),
    )
    medium_mutual = Trade(
      trade_number=base_trade_number + 1,
      offer_id=None,
      offer_user_id=viewer.id,
      offer_user_mobile=viewer.mobile_number,
      responder_user_id=target.id,
      responder_user_mobile=target.mobile_number,
      actor_user_id=viewer.id,
      commodity_id=silver.id,
      trade_type=TradeType.SELL,
      quantity=2,
      price=222000,
      status=TradeStatus.COMPLETED,
      created_at=now - timedelta(days=70),
    )
    old_mutual = Trade(
      trade_number=base_trade_number + 2,
      offer_id=None,
      offer_user_id=target.id,
      offer_user_mobile=target.mobile_number,
      responder_user_id=viewer.id,
      responder_user_mobile=viewer.mobile_number,
      actor_user_id=viewer.id,
      commodity_id=gold.id,
      trade_type=TradeType.BUY,
      quantity=3,
      price=333000,
      status=TradeStatus.COMPLETED,
      created_at=now - timedelta(days=200),
    )
    self_other = Trade(
      trade_number=base_trade_number + 3,
      offer_id=None,
      offer_user_id=other.id,
      offer_user_mobile=other.mobile_number,
      responder_user_id=viewer.id,
      responder_user_mobile=viewer.mobile_number,
      actor_user_id=viewer.id,
      commodity_id=gold.id,
      trade_type=TradeType.BUY,
      quantity=4,
      price=444000,
      status=TradeStatus.COMPLETED,
      created_at=now - timedelta(days=15),
    )
    db.add_all([recent_mutual, medium_mutual, old_mutual, self_other])

    refresh_token = create_refresh_token(subject=viewer.id)
    session = UserSession(
      user_id=viewer.id,
      device_name='Playwright Public Profile History Device',
      device_ip='127.0.0.1',
      platform=Platform.WEB,
      refresh_token_hash=hash_token(refresh_token),
      is_primary=True,
      is_active=True,
      expires_at=None,
    )
    db.add(session)
    await db.flush()

    access_token = create_access_token(
      subject=viewer.id,
      expires_delta=timedelta(minutes=60),
      session_id=str(session.id),
    )

    await db.commit()

  print(json.dumps({
    'viewer': {
      'userId': viewer.id,
      'accountName': viewer.account_name,
      'accessToken': access_token,
      'refreshToken': refresh_token,
    },
    'targetUserId': target.id,
    'targetAccountName': target.account_name,
    'targetMobileNumber': target.mobile_number,
    'targetAddress': target.address,
    'goldCommodityName': gold.name,
    'silverCommodityName': silver.name,
    'recentMutualTradeNumber': recent_mutual.trade_number,
    'mediumMutualTradeNumber': medium_mutual.trade_number,
    'oldMutualTradeNumber': old_mutual.trade_number,
    'otherCounterpartyTradeNumber': self_other.trade_number,
    'narrowFromDate': narrow_from,
    'narrowToDate': narrow_to,
    'wideFromDate': wide_from,
    'wideToDate': wide_to,
  }))

asyncio.run(main())
`)
}

function seedPublicProfilePresenceFixture(label: string): PublicProfilePresenceFixture {
  return runPythonInApp<PublicProfilePresenceFixture>(`
import asyncio
import json
import uuid
from datetime import datetime, timedelta

from core.db import AsyncSessionLocal
from core.enums import UserRole
from core.security import create_access_token, create_refresh_token
from core.services.session_service import hash_token
from models.session import Platform, UserSession
from models.user import User

label = ${JSON.stringify(label)}

def random_mobile():
  mobile_seed = int(uuid.uuid4().hex[:9], 16) % 1000000000
  return f"09{mobile_seed:09d}"

async def main():
  suffix = uuid.uuid4().hex[:10]
  now = datetime.utcnow()

  async with AsyncSessionLocal() as db:
    viewer = User(
      account_name=f"pw_pp_presence_viewer_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile Presence Viewer',
      address='Playwright Public Profile Presence Viewer',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    online_target = User(
      account_name=f"pw_pp_presence_online_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile Online Target',
      address='Playwright Public Profile Online Target',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
      last_seen_at=now,
    )
    offline_target = User(
      account_name=f"pw_pp_presence_offline_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile Offline Target',
      address='Playwright Public Profile Offline Target',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
      last_seen_at=now - timedelta(minutes=10),
    )

    db.add_all([viewer, online_target, offline_target])
    await db.flush()

    refresh_token = create_refresh_token(subject=viewer.id)
    session = UserSession(
      user_id=viewer.id,
      device_name='Playwright Public Profile Presence Device',
      device_ip='127.0.0.1',
      platform=Platform.WEB,
      refresh_token_hash=hash_token(refresh_token),
      is_primary=True,
      is_active=True,
      expires_at=None,
    )
    db.add(session)
    await db.flush()

    access_token = create_access_token(
      subject=viewer.id,
      expires_delta=timedelta(minutes=60),
      session_id=str(session.id),
    )

    await db.commit()

  print(json.dumps({
    'viewer': {
      'userId': viewer.id,
      'accountName': viewer.account_name,
      'accessToken': access_token,
      'refreshToken': refresh_token,
    },
    'onlineTargetUserId': online_target.id,
    'onlineTargetAccountName': online_target.account_name,
    'offlineTargetUserId': offline_target.id,
    'offlineTargetAccountName': offline_target.account_name,
  }))

asyncio.run(main())
`)
}

function seedPublicProfileBlockedMarketFixture(label: string): PublicProfileBlockedMarketFixture {
  return runPythonInApp<PublicProfileBlockedMarketFixture>(`
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

from core.db import AsyncSessionLocal
from core.enums import UserRole
from core.security import create_access_token, create_refresh_token
from core.services.session_service import hash_token
from models.commodity import Commodity
from models.offer import Offer, OfferStatus, OfferType
from models.session import Platform, UserSession
from models.user import User

label = ${JSON.stringify(label)}

def random_mobile():
  mobile_seed = int(uuid.uuid4().hex[:9], 16) % 1000000000
  return f"09{mobile_seed:09d}"

async def main():
  suffix = uuid.uuid4().hex[:10]
  offer_note = f"pw_block_market_{label}_{suffix}"

  async with AsyncSessionLocal() as db:
    viewer = User(
      account_name=f"pw_pp_block_viewer_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile Block Viewer',
      address='Playwright Public Profile Block Viewer',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
      can_block_users=True,
      max_blocked_users=5,
    )
    target = User(
      account_name=f"pw_pp_block_target_{label}_{suffix}",
      mobile_number=random_mobile(),
      full_name='Playwright Public Profile Block Target',
      address='Playwright Public Profile Block Target',
      role=UserRole.STANDARD,
      has_bot_access=True,
      max_sessions=1,
    )
    commodity = Commodity(name=f"PW Block Commodity {suffix[:5]}")

    db.add_all([viewer, target, commodity])
    await db.flush()

    offer = Offer(
      user_id=target.id,
      actor_user_id=target.id,
      home_server='iran',
      offer_type=OfferType.SELL,
      commodity_id=commodity.id,
      quantity=2,
      remaining_quantity=2,
      price=321000,
      is_wholesale=True,
      lot_sizes=None,
      original_lot_sizes=None,
      status=OfferStatus.ACTIVE,
      notes=offer_note,
      created_at=datetime.now(timezone.utc),
    )
    db.add(offer)

    refresh_token = create_refresh_token(subject=viewer.id)
    session = UserSession(
      user_id=viewer.id,
      device_name='Playwright Public Profile Block Device',
      device_ip='127.0.0.1',
      platform=Platform.WEB,
      refresh_token_hash=hash_token(refresh_token),
      is_primary=True,
      is_active=True,
      expires_at=None,
    )
    db.add(session)
    await db.flush()

    access_token = create_access_token(
      subject=viewer.id,
      expires_delta=timedelta(minutes=60),
      session_id=str(session.id),
    )

    await db.commit()

  print(json.dumps({
    'viewer': {
      'userId': viewer.id,
      'accountName': viewer.account_name,
      'accessToken': access_token,
      'refreshToken': refresh_token,
    },
    'targetUserId': target.id,
    'targetAccountName': target.account_name,
    'offerNote': offer_note,
    'tradeAmount': 2,
  }))

asyncio.run(main())
`)
}

async function waitForBackendReady(request: APIRequestContext) {
  await expect
    .poll(async () => {
      try {
        const response = await request.get(`${BACKEND_BASE_URL}/api/config`)
        return response.ok()
      } catch {
        return false
      }
    }, { timeout: 60000 })
    .toBe(true)
}

async function loginWithSeededSession(page: Page, session: SessionUser) {
  await primeAuthSession(page, session.accessToken, session.refreshToken)
}

async function expectIdOnlyPublicProfileUrl(page: Page, userId: number) {
  await expect
    .poll(() => {
      const url = new URL(page.url())
      return {
        pathname: url.pathname,
        search: url.search,
        hash: url.hash,
      }
    }, { timeout: 30000 })
    .toEqual({
      pathname: `/users/${userId}`,
      search: '',
      hash: '',
    })
}

async function waitForRealtimeConnection(page: Page, navigate: () => Promise<unknown>) {
  const realtimeConnected = page.waitForEvent('console', (message) => (
    message.type() === 'log' && message.text().includes('✅ WebSocket Connected')
  ), { timeout: 30000 })

  await navigate()
  await realtimeConnected
}

function toPersianDigits(value: string | number) {
  return String(value).replace(/\d/g, (digit) => PERSIAN_DIGITS[Number(digit)] ?? digit)
}

async function setHistoryDatePicker(page: Page, triggerTestId: string, gregorianDate: string) {
  const parsed = moment(gregorianDate, 'YYYY-MM-DD', true)
  expect(parsed.isValid()).toBeTruthy()

  await page.getByTestId(triggerTestId).click()
  const picker = page.locator('.jalali-date-picker').filter({ has: page.getByTestId(triggerTestId) }).first()
  await expect(picker.locator('.jalali-calendar-panel')).toBeVisible({ timeout: 30000 })
  await picker.locator('.jalali-calendar-select').first().selectOption(String(parsed.jMonth()))
  await picker.locator('.jalali-calendar-select.year-select').selectOption(String(parsed.jYear()))
  const geometry = await picker.locator('.jalali-calendar-panel').evaluate((panel) => {
    const bounds = panel.getBoundingClientRect()
    const days = [...panel.querySelectorAll<HTMLElement>('.jalali-calendar-day:not(.is-empty)')]
      .map((day) => ({ key: day.dataset.dayKey, bounds: day.getBoundingClientRect() }))
    const insetBody = panel.closest('.ui-inset-group__body')
    const insetBounds = insetBody?.getBoundingClientRect()
    const insetStyle = insetBody ? getComputedStyle(insetBody) : null
    const clippedByHistoryCard = insetBounds && insetStyle
      ? days.filter(({ bounds }) => (
        (['hidden', 'clip'].includes(insetStyle.overflowX)
          && (bounds.left < insetBounds.left || bounds.right > insetBounds.right))
        || (['hidden', 'clip'].includes(insetStyle.overflowY)
          && (bounds.top < insetBounds.top || bounds.bottom > insetBounds.bottom))
      )).map(({ key }) => key)
      : []
    const overlaps: string[] = []
    for (let i = 0; i < days.length; i += 1) {
      for (let j = i + 1; j < days.length; j += 1) {
        const a = days[i]!
        const b = days[j]!
        if (Math.min(a.bounds.right, b.bounds.right) > Math.max(a.bounds.left, b.bounds.left)
          && Math.min(a.bounds.bottom, b.bounds.bottom) > Math.max(a.bounds.top, b.bounds.top)) {
          overlaps.push(`${a.key}/${b.key}`)
        }
      }
    }
    return {
      minimumWidth: Math.min(...days.map((day) => day.bounds.width)),
      minimumHeight: Math.min(...days.map((day) => day.bounds.height)),
      insideViewport: bounds.left >= 0 && bounds.right <= window.innerWidth,
      clippedByHistoryCard,
      overlaps,
    }
  })
  expect(geometry.minimumWidth).toBeGreaterThanOrEqual(40)
  expect(geometry.minimumHeight).toBeGreaterThanOrEqual(40)
  expect(geometry.insideViewport).toBe(true)
  expect(geometry.clippedByHistoryCard).toEqual([])
  expect(geometry.overlaps).toEqual([])
  await picker
    .locator('.jalali-calendar-day:not(.is-empty)')
    .filter({ hasText: toPersianDigits(parsed.jDate()) })
    .first()
    .click()
  await expect(page.getByTestId(triggerTestId)).toHaveClass(/has-value/)
}

async function loadPublicProfileTradeHistory(root: Locator, title: string) {
  const legacyHeader = root.locator('.ds-accordion-header').filter({ hasText: title }).first()
  if (await legacyHeader.count()) {
    await legacyHeader.click()
    return
  }

  const historySection = root.locator('.history-section-card').filter({ hasText: title }).first()
  await expect(historySection).toBeVisible({ timeout: 30000 })
  await historySection.getByRole('button', { name: 'اعمال فیلتر' }).click()
}

async function executeTrade(request: APIRequestContext, accessToken: string, offerId: number, quantity: number) {
  alignE2ETradeNumberSequence()
  const response = await request.post(`${BACKEND_BASE_URL}/api/trades/`, {
    headers: {
      Authorization: `Bearer ${accessToken}`,
      'Content-Type': 'application/json',
    },
    data: {
      offer_id: offerId,
      quantity,
    },
  })

  expect(response.status()).toBe(201)
  return response.json()
}

test.describe('Trade history accountant context', () => {
  test('own public profile history resolves accountant counterpart rows to an ID-only peer profile', async ({ page, request }) => {
    await waitForBackendReady(request)
    const fixture = seedTradeHistoryFixture('public_profile_history')

    await loginWithSeededSession(page, fixture.viewer)
    await page.goto(`/users/${fixture.viewer.userId}`)
    await expectIdOnlyPublicProfileUrl(page, fixture.viewer.userId)

    const profileView = page.locator('.public-profile-view:visible').last()
    await expect(profileView).toContainText(fixture.viewer.accountName)

    await loadPublicProfileTradeHistory(profileView, 'تاریخچه معاملات من')

    const counterpartyLink = page.locator('.profile-link-btn').filter({ hasText: fixture.relationDisplayName }).first()
    await expect(counterpartyLink).toBeVisible()
    await expect(profileView).not.toContainText(fixture.counterpartyAccountantAccountName)

    await counterpartyLink.click()

    await expectIdOnlyPublicProfileUrl(page, fixture.counterpartyOwnerId)
    await expect(profileView.locator('.accountant-resolution-banner')).toHaveCount(0)
    await expect(profileView).not.toContainText('نمایش پروفایل مالک اصلی')
    await expect(profileView).not.toContainText(fixture.relationDisplayName)
    await expect(profileView.locator('.history-section-card')).toHaveCount(0)
    await expect(profileView).toContainText(fixture.counterpartyOwnerAccountName)
  })

  test('trade-created realtime keeps canonical toast, relation-aware history rows, and owner profile targets stable', async ({ page, request }) => {
    await waitForBackendReady(request)
    const fixture = seedTradeRealtimeFixture('trade_created_realtime')

    await loginWithSeededSession(page, fixture.viewer)
    await waitForRealtimeConnection(page, () => (
      page.goto(`/users/${fixture.viewer.userId}`)
    ))
    await expectIdOnlyPublicProfileUrl(page, fixture.viewer.userId)

    const trade = await executeTrade(request, fixture.viewer.accessToken, fixture.offerId, fixture.offerQuantity)
    const tradeNumber = Number(trade.trade_number)
    expect(Number.isSafeInteger(tradeNumber) && tradeNumber > 0).toBe(true)
    const toast = page.locator('.toast-card-floating')
      .filter({ hasText: 'معامله انجام شد' })
      .filter({ hasText: `معامله شماره ${tradeNumber.toLocaleString('fa-IR', { useGrouping: false })} با موفقیت ثبت شد.` })
    await expect(toast).toBeVisible({ timeout: 30000 })
    await expect(toast).not.toContainText(fixture.counterpartyAccountantAccountName)
    await expect(toast).not.toContainText(fixture.relationDisplayName)

    await expect
      .poll(async () => {
        const response = await request.get(`${BACKEND_BASE_URL}/api/trades/my`, {
          headers: {
            Authorization: `Bearer ${fixture.viewer.accessToken}`,
          },
        })
        expect(response.ok()).toBeTruthy()
        const body = await response.json()
        const trade = Array.isArray(body)
          ? body.find((item: any) => Number(item?.offer_id) === fixture.offerId)
          : null
        if (!trade) {
          return null
        }
        return {
          offer_user_name: trade.offer_user_name,
          offer_user_profile_user_id: Number(trade.offer_user_profile_user_id),
          offer_user_highlight_accountant_user_id: Number(trade.offer_user_highlight_accountant_user_id),
          offer_user_highlight_accountant_relation_display_name: trade.offer_user_highlight_accountant_relation_display_name,
        }
      }, { timeout: 30000 })
      .toEqual({
        offer_user_name: fixture.relationDisplayName,
        offer_user_profile_user_id: fixture.counterpartyOwnerId,
        offer_user_highlight_accountant_user_id: fixture.counterpartyAccountantId,
        offer_user_highlight_accountant_relation_display_name: fixture.relationDisplayName,
      })

    const profileView = page.locator('.public-profile-view:visible').last()
    await loadPublicProfileTradeHistory(profileView, 'تاریخچه معاملات من')

    const counterpartyLink = page.locator('.profile-link-btn').filter({ hasText: fixture.relationDisplayName }).first()
    await expect(counterpartyLink).toBeVisible({ timeout: 30000 })
    await expect(profileView).not.toContainText(fixture.counterpartyAccountantAccountName)

    await counterpartyLink.click()

    await expectIdOnlyPublicProfileUrl(page, fixture.counterpartyOwnerId)
    await expect(profileView.locator('.accountant-resolution-banner')).toHaveCount(0)
    await expect(profileView).not.toContainText('نمایش پروفایل مالک اصلی')
    await expect(profileView).not.toContainText(fixture.relationDisplayName)
    await expect(profileView.locator('.history-section-card')).toHaveCount(0)
    await expect(profileView).toContainText(fixture.counterpartyOwnerAccountName)
  })

  test('ordinary peer profiles canonicalize legacy URLs and omit mutual history', async ({ page, request }) => {
    await waitForBackendReady(request)
    const fixture = seedPublicProfileHistoryFilterFixture('mutual_filter_export')
    const peerHistoryRequests: string[] = []

    page.on('request', (request) => {
      const url = new URL(request.url())
      if (url.pathname.startsWith(`/api/trades/with/${fixture.targetUserId}`)) {
        peerHistoryRequests.push(url.pathname)
      }
    })

    await loginWithSeededSession(page, fixture.viewer)
    await page.goto(`/users/${fixture.targetUserId}?account_name=${encodeURIComponent(fixture.targetAccountName)}`)
    await expectIdOnlyPublicProfileUrl(page, fixture.targetUserId)

    const profileView = page.locator('.public-profile-view:visible').last()
    await expect(profileView).toContainText(fixture.targetAccountName)
    await expect(profileView.locator('.info-row').filter({ hasText: 'شماره تماس' })).toContainText(fixture.targetMobileNumber)
    await expect(profileView.locator('.address-row')).toContainText(fixture.targetAddress)
    await expect(profileView.locator('.profile-presence-status')).toHaveCount(0)
    await expect(profileView.locator('.history-section-card')).toHaveCount(0)
    await expect(profileView.locator('.mini-trade-card')).toHaveCount(0)
    expect(peerHistoryRequests).toEqual([])
  })

  test('self public-profile history preset and custom date ranges drive the same export query state', async ({ page, request }) => {
    await waitForBackendReady(request)
    const fixture = seedPublicProfileHistoryFilterFixture('self_preset_export')

    await loginWithSeededSession(page, fixture.viewer)
    await page.goto(`/users/${fixture.viewer.userId}`)
    await expectIdOnlyPublicProfileUrl(page, fixture.viewer.userId)

    const profileView = page.locator('.public-profile-view:visible').last()
    await expect(profileView).toContainText(fixture.viewer.accountName)

    await loadPublicProfileTradeHistory(profileView, 'تاریخچه معاملات من')

    await expect.poll(async () => page.locator('.mini-trade-card').count(), { timeout: 30000 }).toBe(4)
    await expect(profileView).toContainText(`#${fixture.otherCounterpartyTradeNumber}`)

    const presetResponsePromise = page.waitForResponse((response) => {
      if (!response.ok()) return false
      const url = new URL(response.url())
      return url.pathname === '/api/trades/my/page' && Boolean(url.searchParams.get('from_date')) && Boolean(url.searchParams.get('to_date'))
    })
    await page.getByRole('tab', { name: '۳ ماه' }).click()
    const presetResponse = await presetResponsePromise
    const presetUrl = new URL(presetResponse.url())

    await expect.poll(async () => page.locator('.mini-trade-card').count(), { timeout: 30000 }).toBe(3)
    await expect(profileView).not.toContainText(`#${fixture.oldMutualTradeNumber}`)

    const presetExportPromise = page.waitForResponse((response) => {
      if (!response.ok()) return false
      const url = new URL(response.url())
      return url.pathname === '/api/trades/my/export' && url.searchParams.get('format') === 'excel'
    })
    await profileView.getByRole('button', { name: 'اقدام‌های دیگر تاریخچه', exact: true }).click()
    await profileView.getByRole('menuitem', { name: 'خروجی Excel', exact: true }).click()
    const presetExportResponse = await presetExportPromise
    const presetExportUrl = new URL(presetExportResponse.url())
    expect(presetExportUrl.searchParams.get('from_date')).toBe(presetUrl.searchParams.get('from_date'))
    expect(presetExportUrl.searchParams.get('to_date')).toBe(presetUrl.searchParams.get('to_date'))

    await profileView.getByRole('button', { name: 'فیلترهای پیشرفته' }).click()
    const filterSheet = page.getByRole('dialog', { name: 'فیلتر تاریخچه معاملات' })
    await expect(filterSheet).toBeVisible({ timeout: 30000 })
    await setHistoryDatePicker(page, 'history-from-date', fixture.wideFromDate)
    await setHistoryDatePicker(page, 'history-to-date', fixture.wideToDate)
    const customResponsePromise = page.waitForResponse((response) => {
      if (!response.ok()) return false
      const url = new URL(response.url())
      return url.pathname === '/api/trades/my/page' && url.searchParams.get('from_date') === fixture.wideFromDate && url.searchParams.get('to_date') === fixture.wideToDate
    })
    await filterSheet.getByRole('button', { name: 'اعمال فیلتر' }).click()
    await customResponsePromise

    await expect.poll(async () => page.locator('.mini-trade-card').count(), { timeout: 30000 }).toBe(4)
    await expect(profileView).toContainText(`#${fixture.oldMutualTradeNumber}`)

    const customExportPromise = page.waitForResponse((response) => {
      if (!response.ok()) return false
      const url = new URL(response.url())
      return url.pathname === '/api/trades/my/export' && url.searchParams.get('format') === 'pdf'
    })
    await profileView.getByRole('button', { name: 'اقدام‌های دیگر تاریخچه', exact: true }).click()
    await profileView.getByRole('menuitem', { name: 'خروجی PDF', exact: true }).click()
    const customExportResponse = await customExportPromise
    const customExportUrl = new URL(customExportResponse.url())
    expect(customExportUrl.searchParams.get('from_date')).toBe(fixture.wideFromDate)
    expect(customExportUrl.searchParams.get('to_date')).toBe(fixture.wideToDate)
  })

  test('ordinary peer profiles omit online and last-seen presence', async ({ page, request }) => {
    test.setTimeout(90000)
    await waitForBackendReady(request)
    const fixture = seedPublicProfilePresenceFixture('presence_rendering')

    await loginWithSeededSession(page, fixture.viewer)

    await page.goto(`/users/${fixture.onlineTargetUserId}`, {
      waitUntil: 'domcontentloaded',
    })
    await expectIdOnlyPublicProfileUrl(page, fixture.onlineTargetUserId)
    const onlineProfileView = page.locator('.public-profile-view:visible').last()
    await expect(onlineProfileView).toContainText(fixture.onlineTargetAccountName, { timeout: 30000 })

    await expect(onlineProfileView.locator('.profile-presence-status')).toHaveCount(0)

    await page.goto(`/users/${fixture.offlineTargetUserId}`, {
      waitUntil: 'domcontentloaded',
    })
    await expectIdOnlyPublicProfileUrl(page, fixture.offlineTargetUserId)
    const offlineProfileView = page.locator('.public-profile-view:visible').last()
    await expect(offlineProfileView).toContainText(fixture.offlineTargetAccountName, { timeout: 30000 })

    await expect(offlineProfileView.locator('.profile-presence-status')).toHaveCount(0)
  })

  test('blocking a user from public profile keeps market trade execution errors generic', async ({ page, request }) => {
    await waitForBackendReady(request)
    const fixture = seedPublicProfileBlockedMarketFixture('blocked_market_generic')

    await loginWithSeededSession(page, fixture.viewer)
    await page.goto(`/users/${fixture.targetUserId}`)
    await expectIdOnlyPublicProfileUrl(page, fixture.targetUserId)
    await expect(page.locator('.public-profile-view')).toContainText(fixture.targetAccountName)

    const blockButton = page.getByRole('button', { name: /بلاک کاربر/ }).first()
    await expect(blockButton).toBeVisible()

    await blockButton.click()
    const confirmation = page.getByRole('dialog', { name: 'بلاک کاربر؟', exact: true })
    await expect(confirmation).toBeVisible()
    await expect(confirmation).toContainText('وضعیت فقط با پاسخ معتبر سرور به‌روزرسانی می‌شود.')
    const [blockResponse] = await Promise.all([
      page.waitForResponse((response) => (
        response.request().method() === 'POST'
        && new URL(response.url()).pathname === `/api/blocks/${fixture.targetUserId}`
      )),
      confirmation.getByRole('button', { name: 'تأیید بلاک', exact: true }).click(),
    ])
    expect(blockResponse.ok()).toBeTruthy()
    await expect(confirmation).not.toBeVisible()
    await expect(page.locator('[data-test="public-block-feedback"]')).toHaveText('کاربر با موفقیت بلاک شد.')

    await expect(page.getByRole('button', { name: /رفع بلاک/ }).first()).toBeVisible()

    await page.goto('/market')
    const offerCard = page.locator('[data-test="offer-card"]', { hasText: fixture.offerNote }).first()
    await expect(offerCard).toBeVisible()

    const executeButton = offerCard.locator('[data-test="trade-action-button"]').filter({ hasText: `${fixture.tradeAmount} عدد` }).first()
    await executeButton.click()
    const pendingButton = offerCard.locator('[data-test="trade-action-button"][data-state="pending"]').first()
    await expect(pendingButton).toBeVisible({ timeout: 10000 })
    const [tradeResponse] = await Promise.all([
      page.waitForResponse((response) => {
        if (response.request().method() !== 'POST') return false
        const url = new URL(response.url())
        return url.pathname === '/api/trades/'
      }),
      pendingButton.click({ force: true }),
    ])
    expect(tradeResponse.status()).toBe(400)
    await expect(offerCard.locator('[data-test="trade-action-button"]').filter({ hasText: `${fixture.tradeAmount} عدد` }).first()).toBeVisible()

    const payload = await tradeResponse.json()
    expect(payload?.detail).toBe('امکان انجام این معامله وجود ندارد.')

    const tradeErrorToast = page.locator('div').filter({ hasText: 'امکان انجام این معامله وجود ندارد.' }).last()
    await expect(tradeErrorToast).toBeVisible()
    await expect(tradeErrorToast).not.toContainText('بلاک')
    await expect(tradeErrorToast).not.toContainText(fixture.targetAccountName)
  })
})

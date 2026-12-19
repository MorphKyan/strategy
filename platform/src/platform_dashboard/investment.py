"""独立的个人场外台账。此模块不访问策略、行情或回测文件。"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(prefix='/api/investment')
APP_ID = 0x494E5631
# Server-only key: the browser's bearer credential must not authorize ticket creation.
# Single-worker deployment; restarting the process invalidates outstanding previews.
TICKET_KEY = secrets.token_bytes(32)
CENT = Decimal('.01')


class Draft(BaseModel):
    model_config = ConfigDict(extra='forbid')
    edit_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    kind: str = Field(max_length=20)
    day: str = Field(max_length=10)
    symbol: str = Field(default='', max_length=16)
    qty: str = Field(default='', max_length=24)
    price: str = Field(default='', max_length=24)
    fee: str = Field(default='', max_length=20)
    amount: str = Field(default='', max_length=20)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ticket: str = Field(max_length=4096)


def settings():
    path = Path(os.getenv('TM_INVESTMENT_DB', ''))
    token = os.getenv('TM_INVESTMENT_TOKEN', '')
    origin = os.getenv('TM_INVESTMENT_ORIGIN', '')
    configured = path.is_absolute() and len(token) >= 32 and token.isascii()
    writable = configured and bool(origin) and os.getenv('TM_INVESTMENT_WRITE') == '1'
    return path, token, origin, configured, writable


@router.get('/status')
def status():
    *_, configured, writable = settings()
    return {'configured': configured, 'writable': writable}


def access(request, write=False):
    path, token, origin, configured, writable = settings()
    if not configured or (write and not writable):
        raise HTTPException(403, '个人台账未配置或写入已关闭')
    if not hmac.compare_digest(request.headers.get('authorization', '').encode(), ('Bearer '+token).encode()):
        raise HTTPException(401, '请输入有效的台账访问凭据')
    if write and (request.headers.get('origin') != origin or request.headers.get('content-type', '').split(';')[0].strip() != 'application/json'):
        raise HTTPException(403, '必须由已配置的同源页面以 JSON 提交')
    return path, token


def decimal_field(value, places, zero=False):
    if not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,' + str(places) + r'})?', value):
        raise HTTPException(422, '金额、价格或数量格式无效，或超出支持的精度')
    number = Decimal(value)
    if not zero and number == 0:
        raise HTTPException(422, '数量、金额和价格必须大于零')
    return number


def entry_for(draft):
    try:
        d = date.fromisoformat(draft.day)
        if d.isoformat() != draft.day or d > datetime.now(ZoneInfo('Asia/Shanghai')).date():
            raise ValueError
    except ValueError:
        raise HTTPException(422, '记账日须为有效的非未来日期') from None
    groups = {'buy': {'symbol','qty','price','fee'}, 'sell': {'symbol','qty','price','fee'},
              'opening_position': {'symbol','qty'}, 'deposit': {'amount'}, 'withdraw': {'amount'}}
    fields = draft.model_dump(exclude={'kind','day','edit_id'})
    if draft.kind not in groups or any(v for k,v in fields.items() if k not in groups[draft.kind]):
        raise HTTPException(422, '不支持此操作或存在不适用字段')
    qty = cash = Decimal(0)
    if draft.kind in ('deposit','withdraw'):
        cash = decimal_field(draft.amount, 2) * (1 if draft.kind == 'deposit' else -1)
    else:
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,15}', draft.symbol):
            raise HTTPException(422, '代码须为大写字母、数字、点或短横线')
        qty = decimal_field(draft.qty, 6)
        if draft.kind != 'opening_position':
            gross = (qty * decimal_field(draft.price, 6)).quantize(CENT, rounding=ROUND_HALF_UP)
            if gross <= 0 or gross >= 10**12:
                raise HTTPException(422, '成交金额超出范围')
            fee = decimal_field(draft.fee or '0', 2, zero=True)
            if draft.kind == 'buy':
                cash = -gross-fee
            else:
                cash, qty = gross-fee, -qty
    return {**draft.model_dump(exclude_none=True), 'cash_delta': format(cash,'.2f'), 'qty_delta': format(qty,'f')}


def read_rows(db):
    app_id = db.execute('PRAGMA application_id').fetchone()[0]
    # An interrupted very first transaction may leave an empty SQLite file.
    if app_id == 0 and not db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
        return []
    if app_id != APP_ID:
        raise HTTPException(409, '不是此应用的台账文件')
    return [dict(id=i, created=c, **json.loads(e)) for i,c,e in db.execute('SELECT id,created,entry FROM journal ORDER BY seq')]


def current(path):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        return read_rows(db)


def balances(rows):
    cash, positions = Decimal(0), {}
    for row in rows:
        cash += Decimal(row['cash_delta'])
        if row['symbol']:
            s = row['symbol']
            positions[s] = positions.get(s, Decimal(0)) + Decimal(row['qty_delta'])
    return cash, positions


def validate(entry, rows):
    cash, positions = balances(rows)
    symbol = entry['symbol']
    if rows and rows[-1]['day'] > entry['day']:
        raise HTTPException(409, '不能倒序补录；请按日期先后记账')
    if entry['kind'] == 'opening_position' and symbol in positions:
        raise HTTPException(409, '此代码已存在流水，不能再次登记期初持仓')
    if cash + Decimal(entry['cash_delta']) < 0 or positions.get(symbol, 0) + Decimal(entry['qty_delta']) < 0:
        raise HTTPException(409, '现金或持仓不足')


def effective(journal):
    # Revisions replace their original slot, including the same-day tie breaker.
    slots = {}
    for row in journal:
        original = row.get('edit_id') or row['id']
        if row.get('edit_id') and original not in slots:
            raise HTTPException(409, '原流水不存在，请刷新账本')
        slots[original] = {**row, 'id': original}
    return sorted(slots.values(), key=lambda row: row['day'])


def check_entry(entry, journal):
    if not entry.get('edit_id'):
        validate(entry, effective(journal))
        return
    cash = Decimal(0)
    positions = {}
    for row in effective([*journal, {**entry, 'id': ''}]):
        symbol = row['symbol']
        if row['kind'] == 'opening_position' and symbol in positions:
            raise HTTPException(409, f"{row['day']}：{symbol} 已有流水，不能重复登记期初持仓")
        cash += Decimal(row['cash_delta'])
        if symbol:
            positions[symbol] = positions.get(symbol, Decimal(0)) + Decimal(row['qty_delta'])
        if cash < 0 or positions.get(symbol, 0) < 0:
            reason = '现金不足' if cash < 0 else f'{symbol} 持仓不足'
            raise HTTPException(409, f"{row['day']}：{reason}，未修改账本")
    return format(cash, '.2f')


@router.get('/account')
def account(request: Request, response: Response):
    path, _ = access(request)
    rows = effective(current(path))
    cash, positions = balances(rows)
    response.headers['Cache-Control'] = 'no-store'
    return {'cash': format(cash,'.2f'), 'positions': {k:format(v,'f') for k,v in positions.items() if v}, 'history': rows[::-1]}


def signature(token, path, raw):
    return hmac.new(TICKET_KEY, b'investment-v1\0'+token.encode()+b'\0'+str(path).encode()+b'\0'+raw, hashlib.sha256).hexdigest()


@router.post('/preview')
def preview(draft: Draft, request: Request, response: Response):
    path, token = access(request, True)
    rows, entry = current(path), entry_for(draft)
    replay_cash = check_entry(entry, rows)
    raw = json.dumps([secrets.token_hex(16), int(time.time())+600, rows[-1]['id'] if rows else '', entry], separators=(',', ':')).encode()
    response.headers['Cache-Control'] = 'no-store'
    before = next((r for r in effective(rows) if r['id']==entry.get('edit_id')),None)
    return {'entry':entry, 'before':before, 'replay_cash':replay_cash, 'ticket':base64.urlsafe_b64encode(raw).decode()+'.'+signature(token,path,raw)}


@router.post('/confirm')
def confirm(body: Confirmation, request: Request, response: Response):
    path, token = access(request, True)
    try:
        packed, sig = body.ticket.split('.')
        raw = base64.b64decode(packed, altchars=b'-_', validate=True)
        if not hmac.compare_digest(signature(token,path,raw),sig):
            raise ValueError
        uid, expires, revision, entry = json.loads(raw)
    except (ValueError, TypeError, UnicodeError):
        raise HTTPException(422, '预览凭据无效') from None
    response.headers['Cache-Control'] = 'no-store'
    if expires < time.time():
        if any(r['id'] == uid for r in current(path)):
            return {'id': uid}
        raise HTTPException(409, '预览已过期，请重新预览')
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('PRAGMA application_id').fetchone()[0] == 0 and not db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
            db.execute(f'PRAGMA application_id={APP_ID}')
            db.execute('CREATE TABLE journal(seq INTEGER PRIMARY KEY,id TEXT NOT NULL UNIQUE,created TEXT NOT NULL,entry TEXT NOT NULL)')
        rows = read_rows(db)
        if any(r['id'] == uid for r in rows):
            return {'id': uid}
        if expires < time.time() or revision != (rows[-1]['id'] if rows else ''):
            raise HTTPException(409, '预览已过期或账本已变更，请重新预览')
        check_entry(entry,rows)
        db.execute('INSERT INTO journal(id,created,entry) VALUES(?,?,?)',(uid,datetime.now(timezone.utc).isoformat(),json.dumps(entry)))
    return {'id':uid}

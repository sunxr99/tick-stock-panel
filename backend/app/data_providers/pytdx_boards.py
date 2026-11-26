"""Experimental TDX board observations, isolated from dated historical snapshots.

Block files contain names/members but no index codes or effective date. Never
join them to a historical directory by name or label them as today's membership.
The optional pytdx dependency is imported only when connecting.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import re
import struct
from datetime import date
from typing import Any

from app.data_providers.base import ProviderCapabilities

BLOCK_FILES = ('block.dat', 'block_gn.dat', 'block_fg.dat', 'block_zs.dat')
# Validate daily bars as well as connectivity: some reachable legacy hosts return
# only a two-byte body for get_index_bars. This host served both on 2026-11-24.
DEFAULT_HOSTS = (('103.251.85.94', 7709), ('180.153.18.170', 7709),
                 ('180.153.18.172', 80), ('119.29.19.242', 7709))


def parse_block_file(content: bytes, filename: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse the fixed 400-slot binary format; reject truncated/corrupt data."""
    if len(content) < 386:
        raise ValueError(f'{filename}: truncated header')
    count = struct.unpack_from('<H', content, 384)[0]
    if not count or len(content) != 386 + count * 2813:
        raise ValueError(f'{filename}: invalid block count/length')
    rows, boards = [], []
    for number in range(count):
        start = 386 + number * 2813
        name = content[start:start + 9].split(b'\0', 1)[0].decode('gbk')
        member_count, block_type = struct.unpack_from('<HH', content, start + 9)
        if not name or member_count > 400:
            raise ValueError(f'{filename}: invalid block {number}')
        boards.append({'block_file': filename, 'block_name': name, 'block_type': block_type,
                       'member_count': member_count, 'member_limit_hit': member_count == 400})
        codes = set()
        for member in range(member_count):
            offset = start + 13 + member * 7
            code = content[offset:offset + 7].split(b'\0', 1)[0].decode('ascii')
            if not re.fullmatch(r'[0-9]{6}', code) or code in codes:
                raise ValueError(f'{filename}: invalid/duplicate member in {name}')
            codes.add(code)
            rows.append({'block_file': filename, 'block_name': name, 'block_type': block_type, 'code': code})
    return boards, rows


def parse_blocks(content: bytes, filename: str) -> list[dict[str, Any]]:
    """Return constituent rows; empty boards remain in parse_block_file's directory."""
    return parse_block_file(content, filename)[1]


def parse_industries(content: bytes) -> list[dict[str, Any]]:
    """Keep TDX's two classification codes; neither is an 88-board index ID."""
    rows = []
    keys = set()
    for line in content.decode('gbk').splitlines():
        if not line.strip():
            continue
        fields = line.split('|')
        if len(fields) < 6 or not fields[0].isdigit() or not re.fullmatch(r'[0-9]{6}', fields[1]):
            raise ValueError('tdxhy.cfg: invalid industry assignment')
        key = (int(fields[0]), fields[1])
        if key in keys:
            raise ValueError('tdxhy.cfg: duplicate security')
        keys.add(key)
        rows.append({'market': key[0], 'code': key[1], 'tdx_industry_code': fields[2],
                     'research_industry_code': fields[5]})
    if not rows:
        raise ValueError('tdxhy.cfg: empty assignments')
    return rows


def parse_security_list_page(content: bytes) -> list[dict[str, str]]:
    """Decode the stable code slots even if an eight-byte GBK name ends mid-character."""
    if len(content) < 2:
        raise ValueError('security list: truncated header')
    count = struct.unpack_from('<H', content)[0]
    if count > 1000 or len(content) != 2 + 29 * count:
        raise ValueError('security list: invalid page length')
    rows = []
    for offset in range(2, len(content), 29):
        code = content[offset:offset + 6].decode('ascii')
        name = content[offset + 8:offset + 16].decode('gbk', errors='replace').rstrip('\0')
        rows.append({'code': code, 'name': name})
    return rows


class PytdxBoardProvider:
    name = 'pytdx'
    # This diagnostic provider does not advertise generic daily/realtime support.
    capabilities = ProviderCapabilities()
    observation_datasets = ('board_membership_observation', 'industry_assignment_observation')

    def __init__(self, hosts=DEFAULT_HOSTS, timeout: float = 5.0):
        self.hosts = hosts
        self.timeout = timeout

    def download_file(self, api, filename: str) -> tuple[bytes, dict[str, Any]]:
        meta = api.get_block_info_meta(filename)
        size = int((meta or {}).get('size') or 0)
        if not 0 < size <= 20_000_000:
            raise RuntimeError(f'{filename}: missing/invalid file size')
        raw_hash = meta.get('hash_value', b'')
        expected_hash = raw_hash.decode('ascii') if isinstance(raw_hash, bytes) else str(raw_hash)
        if not re.fullmatch(r'[a-fA-F0-9]{32}', expected_hash):
            raise RuntimeError(f'{filename}: invalid MD5 metadata')
        chunks = []
        for offset in range(0, size, 30_000):
            length = min(30_000, size - offset)
            # pytdx 1.72's convenience helper passes the WHOLE file size here.
            chunk = api.get_block_info(filename, offset, length)
            if chunk is None or len(chunk) != length:
                raise RuntimeError(f'{filename}: incomplete chunk at {offset}')
            chunks.append(bytes(chunk))
        content = b''.join(chunks)
        digest = hashlib.md5(content).hexdigest()
        if digest != expected_hash.lower():
            raise RuntimeError(f'{filename}: MD5 mismatch')
        return content, {'size': size, 'md5': digest}

    def board_daily(self, api, code: str, trade_date: date, *, count: int = 800) -> dict[str, Any]:
        bars = api.get_index_bars(9, 1, code, 0, count) or []
        rows = sorted(bars, key=lambda row: (row['year'], row['month'], row['day']))
        dated_rows = [(date(row['year'], row['month'], row['day']), row) for row in rows]
        target_rows = [row for bar_date, row in dated_rows if bar_date == trade_date]
        previous_rows = [row for bar_date, row in dated_rows if bar_date < trade_date]
        if len(target_rows) != 1 or not previous_rows:
            raise RuntimeError(f'{code}: no exact-date daily bar for {trade_date}')
        previous, current = previous_rows[-1], target_rows[0]
        prices = [float(previous['close'])] + [float(current[key]) for key in ('open', 'high', 'low', 'close')]
        if any(not math.isfinite(value) or value <= 0 for value in prices):
            raise RuntimeError(f'{code}: invalid daily price')
        pre_close, open_, high, low, close = prices
        if not low <= min(open_, close) <= max(open_, close) <= high:
            raise RuntimeError(f'{code}: inconsistent OHLC')
        symbol = f'{code}.TDX' if code.startswith('88') else f'{code}.SH'
        return {'ts_code': symbol, 'trade_date': trade_date.strftime('%Y%m%d'),
                'open': open_, 'high': high, 'low': low, 'close': close, 'pre_close': pre_close,
                'pct_change': (close / pre_close - 1) * 100, 'vol': current['vol'],
                'amount': current['amount'], 'up_num': current['up_count'], 'down_num': current['down_count']}

    def list_88_indexes(self, api) -> list[dict[str, str]]:
        """Enumerate the live TDX 88 index directory without guessing codes from block names."""
        from pytdx.parser.get_security_list import GetSecurityList

        class SafeSecurityList(GetSecurityList):
            def parseResponse(self, body_buf):  # noqa: N802 - pytdx parser contract
                return parse_security_list_page(body_buf)

        count = api.get_security_count(1)
        if not 0 < count <= 100_000:
            raise RuntimeError('invalid Shanghai security count')
        rows = []
        for start in range(0, count, 1000):
            command = SafeSecurityList(api.client, lock=api.lock)
            command.setParams(1, start)
            page = command.call_api()
            if len(page) != min(1000, count - start):
                raise RuntimeError(f'incomplete security list page at {start}')
            rows.extend(page)
        indexes = [
            {'ts_code': f"{row['code']}.TDX", 'name': row['name']}
            for row in rows if re.fullmatch(r'88[0-9]{4}', row['code']) and row['code'] != '888880'
        ]
        if not indexes or len({row['ts_code'] for row in indexes}) != len(indexes):
            raise RuntimeError('empty/duplicate TDX 88 index directory')
        return indexes

    def capture_881_members(self, directory: list[dict[str, str]], *, host: str | None = None
                            ) -> tuple[list[dict[str, str]], dict[str, str]]:
        """Read current 881 constituents by index code over TDX's MAC protocol."""
        try:
            from pytdxdata import TdxData
        except ImportError as exc:
            raise RuntimeError('拉取 881 成分需要可选依赖 pytdxdata==0.7.4') from exc

        codes = [row['ts_code'][:6] for row in directory if re.fullmatch(r'881[0-9]{3}\.TDX', row['ts_code'])]
        if not codes or len(codes) != len(set(codes)):
            raise RuntimeError('881 index directory is empty or contains duplicates')

        async def fetch() -> tuple[list[dict[str, str]], dict[str, str]]:
            members: list[dict[str, str]] = []
            errors: dict[str, str] = {}
            semaphore = asyncio.Semaphore(8)
            mac_hosts = [host] if host else [name for name, port in self.hosts if port == 7709]
            async with TdxData(mac_servers=mac_hosts or None, timeout=self.timeout) as client:
                async def one(code: str) -> None:
                    async with semaphore:
                        try:
                            records = await client.get_index_members(f'sh{code}')
                            if not records:
                                raise RuntimeError('empty current constituent response')
                            seen = set()
                            rows = []
                            for record in records:
                                match = re.fullmatch(r'(sh|sz|bj)([0-9]{6})', record.symbol)
                                if match is None:
                                    raise RuntimeError(f'invalid member symbol {record.symbol!r}')
                                market, number = match.groups()
                                con_code = f'{number}.{market.upper()}'
                                if con_code in seen:
                                    raise RuntimeError(f'duplicate member {con_code}')
                                seen.add(con_code)
                                rows.append({'ts_code': f'{code}.TDX', 'con_code': con_code,
                                             'con_name': record.name or ''})
                            members.extend(rows)
                        except Exception as exc:
                            errors[code] = f'{type(exc).__name__}: {exc}'

                await asyncio.gather(*(one(code) for code in codes))
            return members, errors

        return asyncio.run(fetch())

    def capture(self, trade_date: date, *, full_daily: bool = False) -> dict[str, Any]:
        try:
            from pytdx.hq import TdxHq_API
        except ImportError as exc:
            raise RuntimeError('需要安装可选依赖 pytdx==1.72') from exc
        failures = []
        observation_without_bars = None
        for host, port in self.hosts:
            api = TdxHq_API(raise_exception=True, auto_retry=False)
            try:
                if not api.connect(host, port, time_out=self.timeout):
                    raise RuntimeError('connection failed')
                files, metadata, members, boards = {}, {}, [], []
                for filename in (*BLOCK_FILES, 'tdxhy.cfg'):
                    content, meta = self.download_file(api, filename)
                    files[filename], metadata[filename] = content, meta
                    if filename in BLOCK_FILES:
                        directory, constituents = parse_block_file(content, filename)
                        boards.extend(directory)
                        members.extend(constituents)
                industries = parse_industries(files['tdxhy.cfg'])
                daily, errors = [], {}
                # Representative probes only: block files do not contain index IDs.
                for code in ('880301', '881101', '000001'):
                    try:
                        daily.append(self.board_daily(api, code, trade_date))
                    except Exception as exc:
                        original = getattr(exc, 'original_exception', None) or exc
                        errors[code] = f'{type(original).__name__}: {original}'
                observation = {'files': files, 'file_metadata': metadata, 'members': members, 'boards': boards,
                               'industry_assignments': industries, 'daily': daily, 'daily_errors': errors,
                               'host': [host, port]}
                if daily:
                    if full_daily:
                        directory = self.list_88_indexes(api)
                        all_daily, all_errors = [], {}
                        for item in directory:
                            code = item['ts_code'][:6]
                            try:
                                all_daily.append(self.board_daily(api, code, trade_date, count=20))
                            except Exception as exc:
                                original = getattr(exc, 'original_exception', None) or exc
                                all_errors[code] = f'{type(original).__name__}: {original}'
                        observation.update(index_directory=directory, index_daily=all_daily,
                                           index_daily_errors=all_errors)
                    return observation
                if observation_without_bars is None:
                    observation_without_bars = observation
            except Exception as exc:
                failures.append(f'{host}:{port}: {type(exc).__name__}: {exc}')
            finally:
                api.disconnect()
        if observation_without_bars is not None:
            return observation_without_bars
        raise RuntimeError('TDX capture failed: ' + '; '.join(failures))

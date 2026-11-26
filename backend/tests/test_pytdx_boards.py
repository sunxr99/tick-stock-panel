from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.data_providers.pytdx_boards import (
    PytdxBoardProvider,
    parse_block_file,
    parse_blocks,
    parse_industries,
    parse_security_list_page,
)
from app.services.pytdx_board_capture import (
    capture_today_boards,
    compare_881_members_with_previous_tushare,
    load_881_current_membership,
)


def block_file() -> bytes:
    import struct

    data = bytearray(386 + 2813)
    struct.pack_into('<H', data, 384, 1)
    data[386:390] = '银行'.encode('gbk')
    struct.pack_into('<HH', data, 395, 2, 2)
    data[399:413] = b'000001\x00600000\x00'
    return bytes(data)


class FakeApi:
    def __init__(self, content: bytes):
        self.content = content
        self.requests = []

    def get_block_info_meta(self, name):
        import hashlib

        return {'size': len(self.content), 'hash_value': hashlib.md5(self.content).hexdigest().encode()}

    def get_block_info(self, name, start, size):
        self.requests.append((start, size))
        return self.content[start:start + size]


def test_download_uses_chunk_length_and_verifies_hash():
    api = FakeApi(b'x' * 60_017)
    provider = PytdxBoardProvider()
    data, _ = provider.download_file(api, 'block_gn.dat')
    assert data == api.content
    assert api.requests == [(0, 30_000), (30_000, 30_000), (60_000, 17)]


@pytest.mark.parametrize('failure', ['short', 'hash', 'empty'])
def test_download_rejects_corruption(failure):
    api = FakeApi(b'abc')
    if failure == 'short':
        api.get_block_info = lambda *args: b'ab'
    elif failure == 'hash':
        api.get_block_info = lambda *args: b'xyz'
    else:
        api.content = b''
    with pytest.raises(RuntimeError):
        PytdxBoardProvider().download_file(api, 'block_gn.dat')


def test_parse_members_keeps_file_identity_and_no_trade_date():
    rows = parse_blocks(block_file(), 'block_gn.dat')
    assert rows == [
        {'block_file': 'block_gn.dat', 'block_name': '银行', 'block_type': 2, 'code': '000001'},
        {'block_file': 'block_gn.dat', 'block_name': '银行', 'block_type': 2, 'code': '600000'},
    ]


def test_directory_keeps_empty_boards():
    import struct

    content = bytearray(block_file())
    struct.pack_into('<H', content, 395, 0)
    boards, members = parse_block_file(bytes(content), 'block_gn.dat')
    assert boards[0]['member_count'] == 0
    assert boards[0]['block_name'] == '银行'
    assert members == []


def test_industry_assignments_keep_classification_codes():
    assert parse_industries(b'0|000001|T1001|||X500102\r\n') == [
        {'market': 0, 'code': '000001', 'tdx_industry_code': 'T1001', 'research_industry_code': 'X500102'},
    ]
    with pytest.raises(ValueError):
        parse_industries(b'bad record')


def test_security_list_page_tolerates_truncated_gbk_name_but_checks_length():
    import struct

    content = bytearray(31)
    struct.pack_into('<H', content, 0, 1)
    content[2:8] = b'881101'
    content[10:18] = b'abc\xb8\0\0\0\0'
    assert parse_security_list_page(bytes(content)) == [{'code': '881101', 'name': 'abc�'}]
    with pytest.raises(ValueError, match='page length'):
        parse_security_list_page(bytes(content[:-1]))


def test_capture_fails_over_and_disconnects(monkeypatch):
    import sys
    from types import SimpleNamespace

    clients = []

    class Api(FakeApi):
        def __init__(self, **kwargs):
            super().__init__(b'')
            self.closed = False
            clients.append(self)

        def connect(self, host, port, **kwargs):
            if host == 'bad':
                raise OSError('offline')
            return True

        def disconnect(self):
            self.closed = True

        def get_block_info_meta(self, name):
            self.content = b'0|000001|T1001|||X500102\r\n' if name == 'tdxhy.cfg' else block_file()
            return super().get_block_info_meta(name)

        def get_index_bars(self, *args):
            return []

    monkeypatch.setitem(sys.modules, 'pytdx.hq', SimpleNamespace(TdxHq_API=Api))
    result = PytdxBoardProvider(hosts=(('bad', 7709), ('good', 7709))).capture(date(2026, 11, 24))
    assert result['host'] == ['good', 7709]
    assert len(result['members']) == 8
    assert len(result['daily_errors']) == 3
    assert all(client.closed for client in clients)


def test_capture_skips_reachable_host_without_daily_bars(monkeypatch):
    import sys
    from types import SimpleNamespace

    class Api(FakeApi):
        def __init__(self, **kwargs):
            super().__init__(b'')

        def connect(self, host, port, **kwargs):
            self.host = host
            return True

        def disconnect(self):
            pass

        def get_block_info_meta(self, name):
            self.content = b'0|000001|T1001|||X500102\r\n' if name == 'tdxhy.cfg' else block_file()
            return super().get_block_info_meta(name)

        def get_index_bars(self, *args):
            if self.host == 'bars-broken':
                raise RuntimeError('two-byte response')
            return [
                {'year': 2026, 'month': 11, 'day': 20, 'close': 100},
                {'year': 2026, 'month': 11, 'day': 23, 'open': 101, 'high': 102,
                 'low': 100, 'close': 101, 'vol': 5, 'amount': 600,
                 'up_count': 1, 'down_count': 2},
            ]

    monkeypatch.setitem(sys.modules, 'pytdx.hq', SimpleNamespace(TdxHq_API=Api))
    result = PytdxBoardProvider(hosts=(('bars-broken', 7709), ('bars-good', 7709))).capture(
        date(2026, 11, 23),
    )
    assert result['host'] == ['bars-good', 7709]
    assert len(result['daily']) == 3
    assert result['daily_errors'] == {}


@pytest.mark.parametrize('failure', ['truncated', 'count', 'code'])
def test_parse_rejects_invalid_records(failure):
    import struct

    content = bytearray(block_file())
    if failure == 'truncated':
        content = content[:-1]
    elif failure == 'count':
        struct.pack_into('<H', content, 395, 401)
    else:
        content[399:405] = b'bad!!!'
    with pytest.raises(ValueError):
        parse_blocks(bytes(content), 'block_gn.dat')


def test_daily_requires_exact_date_and_percentage_units():
    api = FakeApi(b'')
    api.get_index_bars = lambda *args: [
        {'year': 2026, 'month': 11, 'day': 20, 'close': 99},
        {'year': 2026, 'month': 11, 'day': 23, 'close': 100, 'open': 99,
         'high': 101, 'low': 98, 'vol': 10, 'amount': 200, 'up_count': 2, 'down_count': 3},
        {'year': 2026, 'month': 11, 'day': 24, 'close': 103, 'open': 101,
         'high': 104, 'low': 100, 'vol': 20, 'amount': 500, 'up_count': 3, 'down_count': 2},
        {'year': 2026, 'month': 11, 'day': 25, 'close': 105, 'open': 104,
         'high': 106, 'low': 103, 'vol': 25, 'amount': 600, 'up_count': 4, 'down_count': 1},
    ]
    provider = PytdxBoardProvider()
    row = provider.board_daily(api, '880301', date(2026, 11, 24))
    assert row['pct_change'] == pytest.approx(3)
    assert row['amount'] == 500  # yuan; never silently use Tushare's unit
    assert row['trade_date'] == '20261124'
    assert row['close'] == 103
    yesterday = provider.board_daily(api, '880301', date(2026, 11, 23))
    assert yesterday['trade_date'] == '20261123'
    assert yesterday['pre_close'] == 99
    assert yesterday['close'] == 100
    with pytest.raises(RuntimeError, match='exact-date'):
        provider.board_daily(api, '880301', date(2026, 11, 26))


def test_capture_preserves_observation_even_when_daily_unavailable(tmp_path: Path):
    class Provider:
        def capture(self, trade_date):
            return {
                'files': {'block_gn.dat': block_file()},
                'file_metadata': {}, 'members': parse_blocks(block_file(), 'block_gn.dat'),
                'boards': parse_block_file(block_file(), 'block_gn.dat')[0],
                'industry_assignments': [], 'daily': [],
                'daily_errors': {'880301': 'invalid response'}, 'host': ['example', 7709],
            }

    result = capture_today_boards(
        tmp_path, provider=Provider(),
        now=datetime(2026, 11, 24, 20, tzinfo=ZoneInfo('Asia/Shanghai')),
    )
    assert result['membership_date_verified'] is False
    assert result['daily_status'] == 'unavailable'
    assert result['member_rows'] == 2
    assert not (tmp_path / 'tdx_board_history_recent').exists()
    assert (Path(result['output_dir']) / 'metadata.json').exists()


def test_capture_yesterday_keeps_actual_observation_time(tmp_path: Path):
    requested = []

    class Provider:
        def capture(self, trade_date):
            requested.append(trade_date)
            return {
                'files': {'block_gn.dat': block_file()}, 'file_metadata': {},
                'members': parse_blocks(block_file(), 'block_gn.dat'),
                'boards': parse_block_file(block_file(), 'block_gn.dat')[0],
                'industry_assignments': [], 'daily': [], 'daily_errors': {},
                'host': ['example', 7709],
            }

    result = capture_today_boards(
        tmp_path, provider=Provider(), trade_date=date(2026, 11, 23),
        now=datetime(2026, 11, 24, 20, tzinfo=ZoneInfo('Asia/Shanghai')),
    )
    assert requested == [date(2026, 11, 23)]
    assert result['requested_trade_date'] == '2026-11-23'
    assert result['observed_at'].startswith('2026-11-24T20:00:00')


def test_full_daily_capture_writes_complete_exact_date_observation(tmp_path: Path):
    class Provider:
        def capture(self, trade_date, *, full_daily=False):
            assert full_daily is True
            assert trade_date == date(2026, 11, 24)
            return {
                'files': {'block_gn.dat': block_file()}, 'file_metadata': {},
                'members': parse_blocks(block_file(), 'block_gn.dat'),
                'boards': parse_block_file(block_file(), 'block_gn.dat')[0],
                'industry_assignments': [], 'daily': [], 'daily_errors': {},
                'host': ['example', 7709],
                'index_directory': [{'ts_code': '881101.TDX', 'name': '示例'}],
                'index_daily': [{'ts_code': '881101.TDX', 'trade_date': '20261124', 'close': 100.0}],
                'index_daily_errors': {},
            }

    result = capture_today_boards(
        tmp_path, provider=Provider(), full_daily=True,
        now=datetime(2026, 11, 24, 20, tzinfo=ZoneInfo('Asia/Shanghai')),
    )
    assert result['index_daily_status'] == 'complete'
    assert result['index_daily_rows'] == 1
    assert result['published_to_history'] is False
    assert (Path(result['output_dir']) / 'index_daily.parquet').exists()


def test_full_daily_capture_rejects_wrong_date_as_complete(tmp_path: Path):
    class Provider:
        def capture(self, trade_date, *, full_daily=False):
            return {
                'files': {'block_gn.dat': block_file()}, 'file_metadata': {},
                'members': parse_blocks(block_file(), 'block_gn.dat'),
                'boards': parse_block_file(block_file(), 'block_gn.dat')[0],
                'industry_assignments': [], 'daily': [], 'daily_errors': {},
                'host': ['example', 7709],
                'index_directory': [{'ts_code': '881101.TDX', 'name': '示例'}],
                'index_daily': [{'ts_code': '881101.TDX', 'trade_date': '20261123', 'close': 100.0}],
                'index_daily_errors': {},
            }

    result = capture_today_boards(
        tmp_path, provider=Provider(), full_daily=True,
        now=datetime(2026, 11, 24, 20, tzinfo=ZoneInfo('Asia/Shanghai')),
    )
    assert result['index_daily_status'] == 'incomplete'
    assert result['published_to_history'] is False


def test_capture_download_failure_writes_nothing(tmp_path: Path):
    class Provider:
        def capture(self, trade_date):
            raise RuntimeError('bad hash')

    with pytest.raises(RuntimeError, match='bad hash'):
        capture_today_boards(tmp_path, provider=Provider())
    assert list(tmp_path.iterdir()) == []


def test_direct_881_members_are_keyed_by_index_code(monkeypatch):
    import sys
    from types import SimpleNamespace

    class Client:
        def __init__(self, **kwargs):
            assert kwargs['mac_servers'][0] == '103.251.85.94'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get_index_members(self, index):
            assert index == 'sh881352'
            return [SimpleNamespace(symbol='sz000066', name='中国长城'),
                    SimpleNamespace(symbol='sh688001', name='测试')]

    monkeypatch.setitem(sys.modules, 'pytdxdata', SimpleNamespace(TdxData=Client))
    members, errors = PytdxBoardProvider().capture_881_members([
        {'ts_code': '881352.TDX', 'name': 'IT设备'},
        {'ts_code': '880301.TDX', 'name': '其他'},
    ])
    assert errors == {}
    assert members == [
        {'ts_code': '881352.TDX', 'con_code': '000066.SZ', 'con_name': '中国长城'},
        {'ts_code': '881352.TDX', 'con_code': '688001.SH', 'con_name': '测试'},
    ]


def test_881_capture_writes_current_members_without_historical_date(tmp_path: Path):
    class Provider:
        def capture(self, trade_date, *, full_daily=False):
            assert full_daily and trade_date == date(2026, 11, 24)
            return {
                'files': {'block_gn.dat': block_file()}, 'file_metadata': {},
                'members': parse_blocks(block_file(), 'block_gn.dat'),
                'boards': parse_block_file(block_file(), 'block_gn.dat')[0],
                'industry_assignments': [], 'daily': [], 'daily_errors': {},
                'host': ['example', 7709],
                'index_directory': [{'ts_code': '881352.TDX', 'name': 'IT设备'}],
                'index_daily': [{'ts_code': '881352.TDX', 'trade_date': '20261124', 'close': 100.0}],
                'index_daily_errors': {},
            }

        def capture_881_members(self, directory, *, host):
            assert directory[0]['ts_code'] == '881352.TDX'
            assert host == 'example'
            return ([{'ts_code': '881352.TDX', 'con_code': '000066.SZ', 'con_name': '中国长城'}], {})

    result = capture_today_boards(
        tmp_path, provider=Provider(), full_881_members=True,
        now=datetime(2026, 11, 24, 20, tzinfo=ZoneInfo('Asia/Shanghai')),
    )
    assert result['index_881_status'] == 'complete'
    assert result['index_881_member_rows'] == 1
    assert result['membership_date_verified'] is False
    member_file = Path(result['output_dir']) / 'index_881_members_current.parquet'
    import polars as pl
    assert 'trade_date' not in pl.read_parquet(member_file).columns
    assert not (tmp_path / 'tdx_board_history_recent').exists()
    observed = load_881_current_membership(tmp_path, trade_date=date(2026, 11, 24))
    assert observed.height == 1
    assert observed.row(0, named=True)['con_code'] == '000066.SZ'
    from types import SimpleNamespace

    from app.services.screener import _load_pytdx_wyckoff_context
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    assert _load_pytdx_wyckoff_context(repo, date(2026, 11, 24)) == {
        '000066.SZ': ['IT设备 [881352.TDX]'],
    }
    assert load_881_current_membership(tmp_path, trade_date=date(2026, 11, 23)).is_empty()


def test_881_capture_rejects_backdated_current_members(tmp_path: Path):
    with pytest.raises(ValueError, match='不能指定历史日期'):
        capture_today_boards(
            tmp_path, full_881_members=True, trade_date=date(2026, 11, 23),
            now=datetime(2026, 11, 24, 20, tzinfo=ZoneInfo('Asia/Shanghai')),
        )
    assert list(tmp_path.iterdir()) == []


def test_881_comparison_uses_latest_previous_tushare_snapshot_and_infers_change_date(tmp_path: Path):
    import polars as pl

    root = tmp_path / 'tdx_board_history_recent'
    members_dir = root / 'tdx_members' / 'trade_date=20261123'
    members_dir.mkdir(parents=True)
    pl.DataFrame({
        'ts_code': ['881101.TDX', '881101.TDX', '881101.TDX'],
        'trade_date': ['20261123'] * 3,
        'con_code': ['000001.SZ', '000002.SZ', '000003.SZ'],
        'con_name': ['甲', '乙', '丙'],
    }).write_parquet(members_dir / 'part.parquet')
    pl.DataFrame({
        'ts_code': ['881101.TDX'], 'trade_date': ['20261123'], 'name': ['防水材料'],
        'idx_type': ['行业板块'], 'idx_count': [3], 'snapshot_scope': ['fine_industry'],
    }).write_parquet(root / 'tdx_index.parquet')
    current = [
        {'ts_code': '881101.TDX', 'con_code': '000001.SZ', 'con_name': '甲'},
        {'ts_code': '881101.TDX', 'con_code': '000003.SZ', 'con_name': '丙'},
        {'ts_code': '881101.TDX', 'con_code': '000004.SZ', 'con_name': '丁'},
    ]

    changes, metadata = compare_881_members_with_previous_tushare(
        tmp_path, trade_date=date(2026, 11, 24), current_members=current,
    )

    assert metadata['status'] == 'compared'
    assert metadata['overlapping_board_count'] == 1
    assert metadata['effective_date_semantics'] == 'inferred_first_observed_change_date'
    assert {(row['con_code'], row['change_type'], row['effective_date']) for row in changes} == {
        ('000004.SZ', 'added', '20261124'),
        ('000002.SZ', 'removed', '20261124'),
    }

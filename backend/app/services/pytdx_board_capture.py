"""Capture auditable TDX observations without publishing unverified trading dates."""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import polars as pl

from app.data_providers.pytdx_boards import PytdxBoardProvider


def capture_today_boards(data_dir: Path, *, provider=None, now: datetime | None = None,
                         trade_date: date | None = None, full_daily: bool = False,
                         full_881_members: bool = False) -> dict:
    observed_at = now or datetime.now(ZoneInfo('Asia/Shanghai'))
    if observed_at.tzinfo is None:
        raise ValueError('now must include timezone')
    observed_at = observed_at.astimezone(ZoneInfo('Asia/Shanghai'))
    requested_date = trade_date or observed_at.date()
    if requested_date > observed_at.date():
        raise ValueError('trade_date cannot be in the future (Asia/Shanghai)')
    if full_881_members and requested_date != observed_at.date():
        raise ValueError('当前 881 成分只能在北京时间采集日拉取, 不能指定历史日期')
    full_daily = full_daily or full_881_members
    source = provider or PytdxBoardProvider()
    capture = source.capture(requested_date, full_daily=True) if full_daily else source.capture(requested_date)
    if full_881_members and not capture.get('index_directory'):
        raise RuntimeError('通达信未返回 881 指数目录, 当前成分采集未发布')
    current_881_members, current_881_errors = (source.capture_881_members(
        capture['index_directory'], host=capture['host'][0])
                                               if full_881_members else ([], {}))
    captured_881_at = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat() if full_881_members else None
    output = data_dir / 'pytdx_board_observations' / observed_at.strftime('%Y%m%dT%H%M%S%f')
    # All downloads and parsing succeed before a new, non-overwriting capture is created.
    output.mkdir(parents=True, exist_ok=False)
    for filename, content in capture['files'].items():
        (output / filename).write_bytes(content)
    members = pl.DataFrame(capture['members'], schema={
        'block_file': pl.String, 'block_name': pl.String, 'block_type': pl.Int64, 'code': pl.String,
    }).with_columns(pl.lit(observed_at.isoformat()).alias('observed_at'))
    members.write_parquet(output / 'board_members.parquet', compression='zstd')
    members.write_csv(output / 'board_members.csv', include_bom=True)
    boards = pl.DataFrame(capture['boards']).with_columns(
        pl.lit(observed_at.isoformat()).alias('observed_at'),
    ).sort('block_file', 'block_name')
    boards.write_csv(output / 'boards.csv', include_bom=True)
    if capture['industry_assignments']:
        pl.DataFrame(capture['industry_assignments']).with_columns(
            pl.lit(observed_at.isoformat()).alias('observed_at'),
        ).write_parquet(output / 'industry_assignments.parquet', compression='zstd')
    if capture['daily']:
        pl.DataFrame(capture['daily']).write_parquet(output / 'daily_probes.parquet', compression='zstd')
    if full_daily:
        pl.DataFrame(capture.get('index_directory', [])).write_parquet(
            output / 'index_directory.parquet', compression='zstd',
        )
        pl.DataFrame(capture.get('index_daily', [])).write_parquet(
            output / 'index_daily.parquet', compression='zstd',
        )
    if full_881_members:
        pl.DataFrame(current_881_members, schema={
            'ts_code': pl.String, 'con_code': pl.String, 'con_name': pl.String,
        }).with_columns(pl.lit(captured_881_at).alias('observed_at')).write_parquet(
            output / 'index_881_members_current.parquet', compression='zstd',
        )
        pl.DataFrame([row for row in capture['index_directory']
                      if row['ts_code'].startswith('881')]).write_parquet(
            output / 'index_881_directory.parquet', compression='zstd',
        )
        pl.DataFrame([row for row in capture['index_daily']
                      if row['ts_code'].startswith('881')]).write_parquet(
            output / 'index_881_daily.parquet', compression='zstd',
        )
    metadata = {
        'source': 'pytdx', 'observed_at': observed_at.isoformat(),
        'requested_trade_date': requested_date.isoformat(),
        'membership_date_verified': False, 'published_to_history': False,
        'board_count': boards.height, 'member_rows': members.height,
        'nonempty_board_count': boards.filter(pl.col('member_count') > 0).height,
        'member_limit_hit_boards': boards.filter(pl.col('member_limit_hit')).height,
        'boards_by_file': dict(boards.group_by('block_file').len().iter_rows()),
        'industry_assignment_rows': len(capture['industry_assignments']),
        'daily_status': 'probe_only' if capture['daily'] else 'unavailable',
        'daily_probe_errors': capture['daily_errors'], 'daily_amount_unit': 'CNY',
        'daily_vol_unit': 'lots (100 shares)',
        'daily_pct_change_unit': 'percent', 'host': capture['host'],
        'files': capture['file_metadata'], 'output_dir': str(output.resolve()),
        'limitations': ['成分文件无生效日期; observed_at 仅为北京时间采集时间',
                        '板块名称可能截断, 文件不含 88 指数代码; 不按名称拼接旧目录',
                        'tdxhy.cfg 分类代码不等于 881 细分行业指数代码',
                        '二进制格式每板块最多 400 个成员, 达到上限的板块可能截断',
                        'daily_probes 仅为代表性接口探测, 非全板块行情'],
    }
    if full_daily:
        directory = capture.get('index_directory', [])
        daily = capture.get('index_daily', [])
        expected = {row['ts_code'] for row in directory}
        actual = {row['ts_code'] for row in daily if row.get('trade_date') == requested_date.strftime('%Y%m%d')}
        complete = (bool(expected) and len(expected) == len(directory) and actual == expected
                    and len(actual) == len(daily) and not capture.get('index_daily_errors'))
        metadata.update(index_directory_rows=len(directory), index_daily_rows=len(daily),
                        index_daily_errors=capture.get('index_daily_errors', {}),
                        index_daily_status='complete' if complete else 'incomplete')
        metadata['limitations'].append('88 指数目录含市场统计指数, 不能全部当成 Wyckoff 板块')
    if full_881_members:
        changes, comparison = compare_881_members_with_previous_tushare(
            data_dir, trade_date=requested_date, current_members=current_881_members,
        )
        pl.DataFrame(changes, schema={
            'ts_code': pl.String, 'con_code': pl.String, 'con_name': pl.String,
            'change_type': pl.String, 'effective_date': pl.String,
            'previous_snapshot_date': pl.String,
            'previous_source': pl.String, 'current_source': pl.String,
        }).write_parquet(output / 'index_881_membership_changes.parquet', compression='zstd')
        directory_881 = {row['ts_code'] for row in capture['index_directory']
                         if row['ts_code'].startswith('881')}
        daily_881 = {row['ts_code'] for row in capture['index_daily']
                     if row['ts_code'].startswith('881')
                     and row['trade_date'] == requested_date.strftime('%Y%m%d')}
        member_codes = {row['ts_code'] for row in current_881_members}
        complete = (directory_881 == daily_881 == member_codes
                    and not current_881_errors and bool(directory_881))
        metadata.update(index_881_count=len(directory_881),
                        index_881_daily_rows=len(daily_881),
                        index_881_member_rows=len(current_881_members),
                        index_881_member_boards=len(member_codes),
                        index_881_member_errors=current_881_errors,
                        index_881_status='complete' if complete else 'incomplete',
                        index_881_members_observed_at=captured_881_at,
                        index_881_members_source='TDX MAC index members via pytdxdata',
                        index_881_membership_comparison=comparison,
                        index_881_membership_change_rows=len(changes))
        metadata['limitations'].append('881 成分接口仅返回查询时的当前成员, 无历史生效日期; 不发布到历史仓库')
    # Metadata is the completion marker: incomplete disk writes are not valid captures.
    (output / 'metadata.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    return metadata


def compare_881_members_with_previous_tushare(
    data_dir: Path, *, trade_date: date, current_members: list[dict[str, str]],
) -> tuple[list[dict[str, str | None]], dict[str, str | int]]:
    """Diff today's direct TDX members against the latest earlier Tushare daily snapshot."""
    root = data_dir / 'tdx_board_history_recent'
    index_path = root / 'tdx_index.parquet'
    member_root = root / 'tdx_members'
    if not index_path.is_file() or not member_root.is_dir():
        return [], {'status': 'baseline_unavailable'}
    try:
        index = pl.read_parquet(index_path)
        target = trade_date.strftime('%Y%m%d')
        dates = []
        for partition in member_root.glob('trade_date=*'):
            match = re.fullmatch(r'trade_date=(\d{8})', partition.name)
            if match and match.group(1) < target and (partition / 'part.parquet').is_file():
                dates.append(match.group(1))
        if not dates:
            return [], {'status': 'baseline_unavailable'}
        previous_date = max(dates)
        dated_index = index.filter(pl.col('trade_date').cast(pl.Utf8) == previous_date)
        if 'idx_type' in dated_index.columns:
            dated_index = dated_index.filter(pl.col('idx_type') == '行业板块')
        if 'snapshot_scope' in dated_index.columns:
            scopes = dated_index['snapshot_scope'].unique().to_list()
            if 'fine_industry' in scopes:
                dated_index = dated_index.filter(pl.col('snapshot_scope') == 'fine_industry')
        previous_boards = set(dated_index.filter(pl.col('ts_code').str.starts_with('881'))['ts_code'].to_list())
        previous = pl.read_parquet(member_root / f'trade_date={previous_date}' / 'part.parquet')
        previous = previous.filter(pl.col('trade_date').cast(pl.Utf8) == previous_date)
        current_boards = {row['ts_code'] for row in current_members}
        common_boards = previous_boards & current_boards
        if not common_boards:
            return [], {'status': 'no_common_boards', 'previous_snapshot_date': previous_date}
        previous_rows = {
            (row['ts_code'], row['con_code']): row.get('con_name') or ''
            for row in previous.filter(pl.col('ts_code').is_in(common_boards))
            .select('ts_code', 'con_code', 'con_name').unique().iter_rows(named=True)
        }
        current_rows = {
            (row['ts_code'], row['con_code']): row.get('con_name') or ''
            for row in current_members if row['ts_code'] in common_boards
        }
        additions = current_rows.keys() - previous_rows.keys()
        removals = previous_rows.keys() - current_rows.keys()
        change_date = trade_date.strftime('%Y%m%d')
        changes = [
            {'ts_code': board, 'con_code': member, 'con_name': current_rows[(board, member)],
             'change_type': 'added', 'effective_date': change_date,
             'previous_snapshot_date': previous_date,
             'previous_source': 'tdx_member_daily_snapshot',
             'current_source': 'pytdx_mac_current'}
            for board, member in sorted(additions)
        ] + [
            {'ts_code': board, 'con_code': member, 'con_name': previous_rows[(board, member)],
             'change_type': 'removed', 'effective_date': change_date,
             'previous_snapshot_date': previous_date,
             'previous_source': 'tdx_member_daily_snapshot',
             'current_source': 'pytdx_mac_current'}
            for board, member in sorted(removals)
        ]
        return changes, {
            'status': 'compared', 'previous_snapshot_date': previous_date,
            'previous_source': 'tdx_member_daily_snapshot',
            'current_source': 'pytdx_mac_current', 'overlapping_board_count': len(common_boards),
            'previous_member_rows': len(previous_rows), 'current_member_rows': len(current_rows),
            'added_rows': len(additions), 'removed_rows': len(removals),
            'effective_date_semantics': 'inferred_first_observed_change_date',
        }
    except (OSError, ValueError, KeyError, pl.exceptions.PolarsError):
        return [], {'status': 'baseline_invalid'}


def load_881_current_membership(data_dir: Path, *, trade_date: date) -> pl.DataFrame:
    """Read a complete same-day 881 observation without treating it as dated history."""
    schema = {'ts_code': pl.String, 'name': pl.String, 'con_code': pl.String,
              'con_name': pl.String, 'observed_at': pl.String}
    root = data_dir / 'pytdx_board_observations'
    for marker in sorted(root.glob('*/metadata.json'), reverse=True):
        try:
            metadata = json.loads(marker.read_text(encoding='utf-8'))
            if (metadata.get('source') != 'pytdx'
                    or metadata.get('index_881_status') != 'complete'
                    or metadata.get('requested_trade_date') != trade_date.isoformat()):
                continue
            observed = datetime.fromisoformat(metadata['index_881_members_observed_at'])
            capture_started = datetime.fromisoformat(metadata['observed_at'])
            shanghai = ZoneInfo('Asia/Shanghai')
            if (observed.tzinfo is None or capture_started.tzinfo is None
                    or observed.astimezone(shanghai).date() != trade_date
                    or capture_started.astimezone(shanghai).date() != trade_date):
                continue
            directory = pl.read_parquet(marker.parent / 'index_881_directory.parquet')
            daily = pl.read_parquet(marker.parent / 'index_881_daily.parquet')
            members = pl.read_parquet(marker.parent / 'index_881_members_current.parquet')
            codes = set(directory['ts_code'].to_list())
            if (not codes or len(codes) != directory.height
                    or not all(code.startswith('881') for code in codes)
                    or set(daily['ts_code'].to_list()) != codes
                    or daily['ts_code'].n_unique() != daily.height
                    or set(daily['trade_date'].to_list()) != {trade_date.strftime('%Y%m%d')}
                    or set(members['ts_code'].to_list()) != codes
                    or members.select('ts_code', 'con_code').is_duplicated().any()
                    or set(members['observed_at'].to_list()) != {observed.isoformat()}):
                continue
            return members.join(directory, on='ts_code', how='inner').select(list(schema)).sort(
                'ts_code', 'con_code',
            )
        except (OSError, ValueError, KeyError, pl.exceptions.PolarsError):
            continue
    return pl.DataFrame(schema=schema)

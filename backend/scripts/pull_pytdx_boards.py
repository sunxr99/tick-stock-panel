"""Run from backend: uv run --frozen --extra pytdx python -m scripts.pull_pytdx_boards."""
from __future__ import annotations

import argparse
import json
from datetime import date

from app.config import settings
from app.data_providers.pytdx_boards import DEFAULT_HOSTS, PytdxBoardProvider
from app.services.pytdx_board_capture import capture_today_boards


def main() -> None:
    parser = argparse.ArgumentParser(description='采集当前 pytdx 板块文件并探测当日行情; 不发布未经验证的历史快照')
    parser.add_argument('--host', help='指定通达信服务器; 默认依次尝试内置节点')
    parser.add_argument('--port', type=int, default=7709)
    parser.add_argument('--date', type=date.fromisoformat, help='目标交易日 YYYY-MM-DD; 默认北京时间今天')
    parser.add_argument('--full-daily', action='store_true', help='枚举并拉取全部 88 指数日 K (含市场统计指数)')
    parser.add_argument('--881-members', dest='index_881_members', action='store_true',
                        help='直连通达信拉取全部 881 指数当日 K 线和当前成分')
    args = parser.parse_args()
    hosts = ((args.host, args.port),) if args.host else DEFAULT_HOSTS
    result = capture_today_boards(settings.data_dir, provider=PytdxBoardProvider(hosts=hosts),
                                  trade_date=args.date, full_daily=args.full_daily,
                                  full_881_members=args.index_881_members)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

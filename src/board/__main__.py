"""Entry point: `python src/board/__main__.py [--db PATH] [--port N] [--selftest]`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from board.data import BIND_HOST, DEFAULT_DB, DEFAULT_PORT  # noqa: E402
from board.selftest import _selftest  # noqa: E402
from board.server import BoardServer  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="wick 只读看板")
    ap.add_argument("--db", default=None, help="数据库路径（默认 WICK_DB 或 ~/.wick/wick.db）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"监听端口（默认 {DEFAULT_PORT}，只绑 {BIND_HOST}）")
    ap.add_argument("--selftest", action="store_true", help="自检")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()

    db_path = Path(args.db).expanduser() if args.db else DEFAULT_DB
    server = BoardServer(db_path, args.port)
    port = server.server_address[1]
    print(f"wick board: http://{BIND_HOST}:{port}/  (db: {db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""本地/生产启动入口：``python -m app``。

管理密钥只从环境变量读取；缺失即退出，不提供任何默认值。
"""

from __future__ import annotations

import sys

import uvicorn

from .config import ConfigError, SupportConfig
from .main import create_app


def main() -> int:
    try:
        config = SupportConfig.from_env()
    except ConfigError as exc:
        print(f"[lsc-support] 启动被拒绝: {exc}", file=sys.stderr)
        return 2
    app = create_app(config)
    uvicorn_kwargs: dict[str, object] = {
        "host": config.host,
        "port": config.port,
        "log_level": "info",
        "access_log": True,
        "proxy_headers": config.trust_proxy,
        "server_header": False,
    }
    if config.ssl_certfile and config.ssl_keyfile:
        uvicorn_kwargs["ssl_certfile"] = config.ssl_certfile
        uvicorn_kwargs["ssl_keyfile"] = config.ssl_keyfile
    uvicorn.run(app, **uvicorn_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

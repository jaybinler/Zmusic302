"""容器启动入口，不启用原始访问日志。"""
import logging
import sys

import uvicorn
from pydantic import ValidationError

from .gateway import create_app
from .settings import load


def main():
    """校验配置后监听指定端口，仅记录脱敏请求结果。"""
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s")
    logging.getLogger("zmusic").setLevel(logging.INFO)
    logging.getLogger("httpx").disabled = True
    try:
        cfg = load(sys.argv[1] if len(sys.argv) > 1 else "/config/config.yaml")
    except ValidationError as exc:
        for error in exc.errors(include_input=False):
            print(error["loc"], error["msg"], file=sys.stderr)
        raise SystemExit(2) from None
    except Exception:
        raise SystemExit("无法读取配置文件，请检查路径、权限和 YAML 格式") from None
    uvicorn.run(create_app(cfg), host="0.0.0.0", port=cfg.server.proxy_port,
                access_log=False, proxy_headers=False, log_level="error", ws="none")


if __name__ == "__main__":
    main()

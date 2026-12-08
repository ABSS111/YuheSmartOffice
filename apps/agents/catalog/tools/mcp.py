"""登记与运行 MCP 工具共用的地址校验。"""

import re
from urllib.parse import urlsplit


def normalize_mcp_server_url(value: str) -> str:
    """统一主机和默认端口，保留用于区分服务的路径及查询参数。"""
    if re.search(r"[\s\x00-\x1f\x7f#\\]", value):
        raise ValueError("MCP 地址包含无效字符。")

    address = urlsplit(value)
    if address.scheme not in {"http", "https"} or not address.hostname or address.username is not None:
        raise ValueError("MCP 地址必须是无登录凭证的 HTTP(S) URL。")

    host = address.hostname.encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    elif not re.fullmatch(r"[a-z0-9._-]+", host):
        raise ValueError("MCP 地址的主机名无效。")

    port = address.port
    default_port = 443 if address.scheme == "https" else 80
    if port is not None and port != default_port:
        host = f"{host}:{port}"

    return address._replace(netloc=host, path=address.path or "/").geturl()

"""Download Clash subscriptions and project their physical nodes into local Mihomo YAML."""

from __future__ import annotations

import http.client
import ipaddress
import queue
import re
import socket
import ssl
import threading
import time
from contextlib import closing, contextmanager
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from graphlib import TopologicalSorter, CycleError


GROUP = "SP970-OUT"
_MAX_BYTES = 2 * 1024 * 1024
_MAX_YAML_NODES = 40_000
_MAX_SECONDS = 18
_MAX_REDIRECTS = 3
_DNS_WORKERS = threading.BoundedSemaphore(2)
_DNS_HOST = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
_NON_PUBLIC_NETWORKS = tuple(map(ipaddress.ip_network, (
    "192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2002::/16", "3fff::/20",
)))
_PUBLIC_V6_SPACE = ipaddress.ip_network("2000::/3")
_SYSTEM_TARGETS = frozenset(("DIRECT", "REJECT", "REJECT-DROP", "PASS", "PASS-RULE", "COMPATIBLE"))


class SubscriptionError(ValueError):
    """User-facing exception whose message contains no subscription data."""


class SelectionMissing(SubscriptionError, LookupError):
    """The selected physical node is absent from the candidate."""


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _public(address):
    address = getattr(address, "ipv4_mapped", None) or address
    return (
        address.is_global and not address.is_multicast and not address.is_reserved
        and (address.version == 4 or address in _PUBLIC_V6_SPACE)
        and not any(address in network for network in _NON_PUBLIC_NETWORKS)
    )


def _host(host):
    if "%" in host:
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        host = host.encode("idna").decode("ascii").lower().rstrip(".")
        if not _DNS_HOST.fullmatch(host) or host.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa")):
            raise ValueError from None
        return host
    if not _public(address):
        raise ValueError
    return str(address)


def _https_target(url):
    try:
        if not isinstance(url, str) or len(url) > 8192 or not re.fullmatch(r"[!-~]+", url):
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
            raise ValueError
        port = 443 if parsed.port is None else parsed.port
        if not 1 <= port <= 65535:
            raise ValueError
        host = _host(parsed.hostname)
    except (ValueError, UnicodeError):
        raise SubscriptionError("订阅地址必须使用公开 HTTPS 主机") from None
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    return host, port, target


def _public_endpoints(host, port, deadline):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if address.version == 6:
            return [(socket.AF_INET6, (host, port, 0, 0))]
        return [(socket.AF_INET, (host, port))]

    # getaddrinfo has no per-call timeout. A bounded number of workers may
    # finish resolving after the caller deadline without opening a connection.
    if not _DNS_WORKERS.acquire(blocking=False):
        raise SubscriptionError("订阅域名解析繁忙")
    result = queue.Queue(maxsize=1)

    def lookup():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except (OSError, ValueError):
            result.put([])
        finally:
            _DNS_WORKERS.release()

    threading.Thread(target=lookup, daemon=True).start()
    try:
        records = result.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise TimeoutError from None
    endpoints = []
    for family, _, _, _, endpoint in records:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        address = ipaddress.ip_address(endpoint[0])
        if "%" in endpoint[0] or not _public(address):
            raise SubscriptionError("订阅域名解析到非公开地址")
        if (family, endpoint) not in endpoints:
            endpoints.append((family, endpoint))
    if not endpoints:
        raise SubscriptionError("无法解析订阅域名")
    return endpoints


@contextmanager
def _https_response(host, port, target, endpoints, deadline, user_agent="Clash Meta"):
    context = ssl.create_default_context()
    for family, endpoint in endpoints:
        raw = socket.socket(family, socket.SOCK_STREAM)
        try:
            raw.settimeout(min(4, _remaining(deadline)))
            raw.connect(endpoint)
        except OSError:
            raw.close()
            continue
        break
    else:
        _remaining(deadline)
        raise OSError

    with raw:
        # The TCP endpoint is numeric and validated. The original hostname
        # still controls SNI, certificate verification and the HTTP Host header.
        with context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False) as tls:
            def abort():
                try:
                    tls.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            with closing(http.client.HTTPSConnection(host, port, context=context)) as connection:
                connection.sock = tls
                tls.settimeout(_remaining(deadline))
                watchdog = threading.Timer(_remaining(deadline), abort)
                watchdog.daemon = True
                watchdog.start()
                try:
                    tls.do_handshake()
                    connection.request("GET", target, headers={
                        "User-Agent": user_agent, "Accept-Encoding": "identity", "Connection": "close",
                    })
                    with connection.getresponse() as response:
                        yield response
                        _remaining(deadline)
                finally:
                    watchdog.cancel()


def parse_subscription_quota(header):
    """Parse Clash's Subscription-Userinfo header without retaining raw response text."""
    fields = {}
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        value = value.strip()
        if key in {"upload", "download", "total", "expire"} and re.fullmatch(r"[0-9]{1,18}", value):
            fields[key] = int(value)
    return fields


def fetch_subscription(url: str, *, user_agent: str | None = None, include_quota=False):
    """Fetch a bounded HTTPS response with public-address validation on each hop."""
    if user_agent is not None and not re.fullmatch(r"[ -~]{1,120}", user_agent):
        raise SubscriptionError("订阅客户端标识无效")
    deadline = time.monotonic() + _MAX_SECONDS
    try:
        for redirect in range(_MAX_REDIRECTS + 1):
            host, port, target = _https_target(url)
            endpoints = _public_endpoints(host, port, deadline)
            headers = {"user_agent": user_agent} if user_agent else {}
            with _https_response(host, port, target, endpoints, deadline, **headers) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if redirect == _MAX_REDIRECTS or not location:
                        raise SubscriptionError("订阅重定向无效或次数超限")
                    if not re.fullmatch(r"[!-~]+", location):
                        raise SubscriptionError("订阅重定向地址无效")
                    url = urljoin(url, location)
                    continue
                if response.status != 200:
                    raise SubscriptionError(f"订阅服务返回 HTTP {response.status}")
                if (response.getheader("Content-Encoding") or "identity").lower() != "identity":
                    raise SubscriptionError("订阅服务返回了不支持的压缩格式")
                length = response.length
                if length is not None and length > _MAX_BYTES:
                    raise SubscriptionError("订阅超过下载大小限制")
                data = response.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise SubscriptionError("订阅超过下载大小限制")
                if length is not None and len(data) != length:
                    raise SubscriptionError("订阅响应未完整接收")
                if include_quota:
                    return data, parse_subscription_quota(response.getheader("Subscription-Userinfo"))
                return data
    except SubscriptionError:
        raise
    except (TimeoutError, socket.timeout):
        raise SubscriptionError("下载订阅超时") from None
    except (OSError, ValueError, http.client.HTTPException):
        if time.monotonic() >= deadline:
            raise SubscriptionError("下载订阅超时") from None
        raise SubscriptionError("订阅 HTTPS 请求失败") from None


def _yaml_load(content, label):
    try:
        import yaml
    except ImportError:
        raise SubscriptionError("设备缺少 Clash YAML 解析组件") from None

    class Loader(yaml.SafeLoader):
        # Mihomo interprets unquoted yes/no/on/off as strings in string fields.
        yaml_implicit_resolvers = {
            lead: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:bool"]
            for lead, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }
        depth = 0
        count = 0

        def compose_node(self, parent, index):
            self.count += 1
            if self.depth >= 48 or self.count > _MAX_YAML_NODES or self.check_event(yaml.AliasEvent):
                raise ValueError
            self.depth += 1
            try:
                return super().compose_node(parent, index)
            finally:
                self.depth -= 1

        def construct_mapping(self, node, deep=False):
            keys = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, (str, int, float, bool)) or key in keys:
                    raise ValueError
                keys.add(key)
            return super().construct_mapping(node, deep=deep)

    Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.I), "tTfF")
    try:
        if len(content) > _MAX_BYTES:
            raise ValueError
        return yaml.load(content, Loader=Loader), yaml
    except (yaml.YAMLError, ValueError, TypeError, OverflowError):
        raise SubscriptionError(f"{label}不是受支持的 Clash YAML") from None


# The validators describe the serializable part of each outbound, including
# nested options. Fields that select a dialer, bind a local interface, load
# credentials from disk, or configure arbitrary plugins are never copied.
_STRING_LIST = [str]
_HEADERS = {str: str}
_TLS = dict.fromkeys("sni servername fingerprint client-fingerprint name-cert-verify".split(), str)
_TLS.update({"alpn": _STRING_LIST, "tls": bool, "skip-cert-verify": bool})
_REALITY = {"public-key": str, "short-id": str, "support-x25519mlkem768": bool}
_WS = {
    "path": str, "headers": _HEADERS, "max-early-data": int, "early-data-header-name": str,
    "v2ray-http-upgrade": bool, "v2ray-http-upgrade-fast-open": bool,
}
_TRANSPORT = {
    "network": str,
    "ws-opts": _WS,
    "grpc-opts": {"grpc-service-name": str},
    "h2-opts": {"host": _STRING_LIST, "path": str},
    "http-opts": {"method": str, "path": _STRING_LIST, "headers": {str: _STRING_LIST}},
    "reality-opts": _REALITY,
    "smux": {
        "enabled": bool, "protocol": str, "max-connections": int, "min-streams": int,
        "max-streams": int, "padding": bool, "statistic": bool, "only-tcp": bool,
    },
}
_SOCKS_HTTP = {**_TLS, "username": str, "password": str}
_PROTOCOLS = {
    "ss": {"cipher": str, "password": str, "udp-over-tcp": bool, "udp-over-tcp-version": int},
    "ssr": dict.fromkeys(("cipher", "password", "obfs", "obfs-param", "protocol", "protocol-param"), str),
    "vmess": {
        **_TLS, **_TRANSPORT, "uuid": str, "alterId": int, "cipher": str, "packet-encoding": str,
        "global-padding": bool, "authenticated-length": bool,
    },
    "vless": {**_TLS, **_TRANSPORT, "uuid": str, "flow": str, "packet-encoding": str, "encryption": str},
    "trojan": {**_TLS, **_TRANSPORT, "password": str,
               "ss-opts": {"enabled": bool, "method": str, "password": str}},
    "hysteria": {
        **_TLS, "auth-str": str, "auth": str, "obfs": str, "protocol": str, "ports": str,
        "up": (str, int), "down": (str, int),
    },
    "hysteria2": {
        **_TLS, "password": str, "ports": str, "obfs": str, "obfs-password": str,
        "up": (str, int), "down": (str, int), "hop-interval": (str, int),
    },
    "tuic": {
        **_TLS, "uuid": str, "password": str, "token": str, "udp-relay-mode": str,
        "congestion-controller": str, "disable-sni": bool, "reduce-rtt": bool, "heartbeat-interval": int,
    },
    "anytls": {
        **_TLS, "password": str, "idle-session-check-interval": int,
        "idle-session-timeout": int, "min-idle-session": int,
    },
    "socks5": _SOCKS_HTTP,
    "http": {**_SOCKS_HTTP, "headers": _HEADERS},
}
_REQUIRED = {
    "ss": ("cipher", "password"), "ssr": ("cipher", "password", "obfs", "protocol"),
    "vmess": ("uuid", "cipher"), "vless": ("uuid",), "trojan": ("password",),
    "hysteria2": ("password",), "anytls": ("password",),
}
_PLUGIN = {
    "obfs": {"mode": str, "host": str},
    "v2ray-plugin": {**_TLS, "mode": str, "host": str, "path": str, "mux": bool, "headers": _HEADERS,
                    "v2ray-http-upgrade": bool},
    "shadow-tls": {"host": str, "password": str, "version": int},
}
_TRANSPORTS = {
    "vmess": {"", "tcp", "ws", "http", "h2", "grpc"},
    "vless": {"", "tcp", "ws", "http", "h2", "grpc"},
    "trojan": {"", "tcp", "ws", "grpc"},
}


def _project(value, schema):
    if isinstance(schema, dict) and isinstance(value, dict):
        if str in schema:
            return {key: _project(item, schema[str]) for key, item in value.items() if isinstance(key, str)}
        return {key: _project(value[key], shape) for key, shape in schema.items() if key in value}
    if isinstance(schema, list) and isinstance(value, list):
        return [_project(item, schema[0]) for item in value]
    if type(value) in (schema if isinstance(schema, tuple) else (schema,)):
        return value
    raise ValueError


def _physical_nodes(data):
    nodes = data.get("proxies") if isinstance(data, dict) else data
    if not isinstance(nodes, list) or not nodes:
        raise SubscriptionError("订阅缺少 Clash proxies 节点列表")
    result = []
    names = set()
    for index, node in enumerate(nodes, 1):
        if not isinstance(node, dict) or not isinstance(node.get("type"), str):
            raise SubscriptionError(f"订阅中第 {index} 个节点缺少类型")
        protocol = node["type"]
        if protocol not in _PROTOCOLS:
            continue
        try:
            name = node["name"]
            if (not isinstance(name, str) or not name or len(name) > 256 or name != name.strip()
                    or "," in name or not name.isprintable()
                    or name.upper() in _SYSTEM_TARGETS | {"GLOBAL", GROUP} or name in names):
                raise ValueError
            port = node["port"]
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError
            if not isinstance(node["server"], str):
                raise ValueError
            clean = {
                "name": name, "type": protocol, "server": _host(node["server"]), "port": port,
                **_project(node, {"udp": bool, "tfo": bool, "mptcp": bool, "ip-version": str,
                                 **_PROTOCOLS[protocol]}),
            }
            if protocol == "ss" and node.get("plugin"):
                plugin = node["plugin"]
                clean.update({"plugin": plugin, "plugin-opts": _project(node.get("plugin-opts", {}), _PLUGIN[plugin])})
            if any(not clean.get(field) for field in _REQUIRED.get(protocol, ())):
                raise ValueError
            if protocol == "tuic" and not (clean.get("token") or (clean.get("uuid") and clean.get("password"))):
                raise ValueError
            if "uuid" in clean:
                UUID(clean["uuid"])
            if protocol in _TRANSPORTS and clean.get("network", "") not in _TRANSPORTS[protocol]:
                raise ValueError
        except (KeyError, ValueError, TypeError, UnicodeError):
            raise SubscriptionError(f"订阅中第 {index} 个节点无效或使用了暂不支持的选项") from None
        names.add(name)
        result.append(clean)
    if not result:
        raise SubscriptionError("订阅中没有支持的物理节点")
    return result


_GROUP_TYPES = {"select", "url-test", "fallback", "load-balance"}
_GROUP_SOURCES = ("use", "include-all", "include-all-proxies", "include-all-providers")
DELAY_URL = "https://www.gstatic.com/generate_204"

def _subscription_groups(data, node_names, fixed_names):
    items = data.get("proxy-groups") if isinstance(data, dict) else None
    if items is None:
        return {}
    if not isinstance(items, list):
        raise SubscriptionError("订阅策略组须使用列表")
    groups = {}
    reserved = _SYSTEM_TARGETS | node_names | fixed_names | {"GLOBAL", GROUP}
    for index, item in enumerate(items, 1):
        name, kind = (item.get("name"), item.get("type")) if isinstance(item, dict) else (None, None)
        if (not isinstance(name, str) or not name or len(name) > 256 or name != name.strip()
                or "," in name or not name.isprintable() or name in reserved or name in groups
                or name.upper() in _SYSTEM_TARGETS | {"GLOBAL", GROUP}):
            raise SubscriptionError(f"订阅第 {index} 个策略组名称无效或冲突")
        if not isinstance(kind, str) or kind not in _GROUP_TYPES:
            raise SubscriptionError(f"订阅第 {index} 个策略组类型暂不支持")
        if any(item.get(field) for field in _GROUP_SOURCES):
            raise SubscriptionError(f"订阅第 {index} 个策略组使用动态成员或外部提供者")
        members = item.get("proxies")
        if not isinstance(members, list) or not members or any(not isinstance(p, str) for p in members):
            raise SubscriptionError(f"订阅第 {index} 个策略组须明确列出成员")
        group = {"name": name, "type": kind, "proxies": list(dict.fromkeys(members))}
        default = item.get("default-selected")
        if kind == "select" and default not in (None, ""):
            if default not in members:
                raise SubscriptionError(f"订阅第 {index} 个策略组的默认成员无效")
            group["default-selected"] = default
        if kind != "select":
            group["url"] = DELAY_URL
            group["expected-status"] = 204
            for field in ("interval", "timeout", "max-failed-times", "tolerance"):
                if type(item.get(field)) is int and 0 <= item[field] <= 2**31 - 1:
                    group[field] = item[field]
        for field in ("lazy", "disable-udp"):
            if type(item.get(field)) is bool:
                group[field] = item[field]
        strategy = item.get("strategy")
        if kind == "load-balance" and strategy not in (None, ""):
            if strategy not in ("consistent-hashing", "round-robin", "sticky-sessions"):
                raise SubscriptionError(f"订阅第 {index} 个均衡策略组使用了暂不支持的算法")
            group["strategy"] = strategy
        groups[name] = group

    allowed = _SYSTEM_TARGETS | node_names | {GROUP} | groups.keys()
    graph = TopologicalSorter()
    for index, (name, group) in enumerate(groups.items(), 1):
        members = group["proxies"]
        if any(member not in allowed for member in members):
            raise SubscriptionError(f"订阅第 {index} 个策略组引用了未知或不支持的成员")
        graph.add(name, *(member for member in members if member in groups))
    try:
        graph.prepare()
    except CycleError:
        raise SubscriptionError("订阅策略组相互引用形成循环") from None
    return groups

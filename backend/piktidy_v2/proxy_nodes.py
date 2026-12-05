"""Parse private share links and self-contained Mihomo proxy subscriptions.

Returned dictionaries contain credentials and must be encrypted before storage.
Only ``public_node`` is suitable for a public response. This module never fetches
subscriptions, loads provider/rule URLs, starts a core, or changes system routing.

Fields were checked against wiki.metacubex.one/config/proxies/{vmess,vless,ss,
trojan,hysteria2,tuic,tls,transport}/ and MetaCubeX/mihomo's outbound option
structures. A selected configuration still needs the managed core's ``-t`` check.
"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import ipaddress
import json
import re
import unicodedata
from collections import Counter
from urllib.parse import parse_qsl, quote, unquote_to_bytes, urlsplit
from uuid import UUID

import yaml

from .errors import AppError


MAX_LINK_BYTES = 64 * 1024
MAX_SUBSCRIPTION_BYTES = 5 * 1024 * 1024
MAX_NODES = 5000
_TYPES = {"http", "socks5", "vmess", "vless", "ss", "trojan", "hysteria2", "tuic"}
_FINGERPRINTS = {"chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq", "random"}
_VMESS_CIPHERS = {"auto", "none", "zero", "aes-128-gcm", "chacha20-poly1305"}
_SS_CIPHERS = {
    "aes-128-ctr", "aes-192-ctr", "aes-256-ctr", "aes-128-cfb", "aes-192-cfb", "aes-256-cfb",
    "aes-128-gcm", "aes-192-gcm", "aes-256-gcm", "aes-128-ccm", "aes-192-ccm", "aes-256-ccm",
    "aes-128-gcm-siv", "aes-256-gcm-siv", "chacha20-ietf", "chacha20", "xchacha20",
    "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305", "chacha8-ietf-poly1305", "xchacha8-ietf-poly1305",
    "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305",
    "lea-128-gcm", "lea-192-gcm", "lea-256-gcm", "rabbit128-poly1305", "aegis-128l", "aegis-256",
    "aez-384", "deoxys-ii-256-128", "rc4-md5", "none",
}
_BASIC = {"name", "type", "server", "port", "tfo", "mptcp", "ip-version", "smux"}
_TLS = {"tls", "sni", "servername", "alpn", "fingerprint", "client-fingerprint", "skip-cert-verify",
        "name-cert-verify", "certificate", "private-key", "ech-opts", "shadow-tls-opts", "restls-opts", "jls-opts", "reality-opts"}
_TRANSPORT = {"network", "ws-opts", "ws-headers", "http-opts", "h2-opts", "grpc-opts"}
_FIELDS = {
    "http": _BASIC | {"username", "password", "headers", "tls", "sni", "skip-cert-verify", "name-cert-verify", "fingerprint", "certificate", "private-key"},
    "socks5": _BASIC | {"username", "password", "udp"} | (_TLS - {"sni", "servername", "client-fingerprint", "alpn", "reality-opts", "ech-opts", "shadow-tls-opts", "restls-opts", "jls-opts"}),
    "vmess": _BASIC | (_TLS - {"sni"}) | _TRANSPORT | {"uuid", "alterId", "cipher", "udp", "packet-encoding", "packet-addr", "xudp", "global-padding", "authenticated-length", "tlsmirror-opts"},
    "vless": _BASIC | (_TLS - {"sni"}) | _TRANSPORT | {"uuid", "flow", "encryption", "udp", "packet-encoding", "packet-addr", "xudp"},
    "ss": _BASIC | {"cipher", "password", "udp", "plugin", "plugin-opts", "udp-over-tcp", "udp-over-tcp-version", "client-fingerprint"},
    "trojan": _BASIC | (_TLS - {"tls", "servername"}) | {"password", "udp", "network", "ws-opts", "grpc-opts", "ss-opts"},
    "hysteria2": _BASIC | (_TLS - {"tls", "servername", "client-fingerprint", "reality-opts", "shadow-tls-opts", "restls-opts", "jls-opts"}) | {
        "password", "ports", "hop-interval", "up", "down", "obfs", "obfs-password", "obfs-min-packet-size", "obfs-max-packet-size",
        "cwnd", "bbr-profile", "udp-mtu", "handshake-timeout", "initial-stream-receive-window", "max-stream-receive-window",
        "initial-connection-receive-window", "max-connection-receive-window"},
    "tuic": _BASIC | (_TLS - {"tls", "servername", "client-fingerprint", "reality-opts", "shadow-tls-opts", "restls-opts", "jls-opts"}) | {
        "token", "uuid", "password", "ip", "heartbeat-interval", "reduce-rtt", "request-timeout", "udp-relay-mode",
        "congestion-controller", "disable-sni", "max-udp-relay-packet-size", "fast-open", "max-open-streams", "cwnd", "bbr-profile",
        "recv-window-conn", "recv-window", "disable-mtu-discovery", "max-datagram-frame-size", "udp-over-stream", "udp-over-stream-version"},
}
_BOOLS = {"udp", "tls", "skip-cert-verify", "tfo", "mptcp", "packet-addr", "xudp", "global-padding", "authenticated-length",
          "udp-over-tcp", "reduce-rtt", "disable-sni", "fast-open", "disable-mtu-discovery", "udp-over-stream"}
# Advanced XHTTP/mKCP/Mekya transport settings cannot be losslessly mapped by
# the share-link importer. Report them instead of letting a core use defaults.
_NETWORKS = {"vmess": {"tcp", "ws", "http", "h2", "grpc"},
             "vless": {"tcp", "ws", "http", "h2", "grpc"}, "trojan": {"tcp", "ws", "grpc"}}
_NESTED = {
    "reality-opts": {"public-key", "short-id", "support-x25519mlkem768"},
    "ws-opts": {"path", "headers", "max-early-data", "early-data-header-name", "v2ray-http-upgrade", "v2ray-http-upgrade-fast-open"},
    "http-opts": {"method", "path", "headers"}, "h2-opts": {"host", "path"},
    "grpc-opts": {"grpc-service-name", "grpc-user-agent", "ping-interval", "max-connections", "min-streams", "max-streams"},
    "ech-opts": {"enable", "config", "query-server-name"}, "shadow-tls-opts": {"version", "password"},
    "restls-opts": {"password", "version-hint", "restls-script"}, "jls-opts": {"username", "password"},
    "ss-opts": {"enabled", "method", "password"}, "tlsmirror-opts": {"primary-key"},
    "smux": {"enabled", "protocol", "max-connections", "min-streams", "max-streams", "statistic", "only-tcp", "padding", "brutal-opts"},
}
_PLUGIN_FIELDS = {
    "obfs": {"mode", "host"},
    "v2ray-plugin": {"mode", "tls", "host", "path", "mux", "headers", "fingerprint", "skip-cert-verify", "name-cert-verify", "v2ray-http-upgrade"},
    "gost-plugin": {"mode", "tls", "host", "path", "headers", "fingerprint", "skip-cert-verify", "name-cert-verify"},
    "shadow-tls": {"host", "password", "version"},
    "restls": {"host", "password", "version-hint", "restls-script"},
    "jls": {"host", "username", "password", "alpn"},
    "kcptun": {"key", "crypt", "mode", "conn", "autoexpire", "scavengettl", "mtu", "ratelimit", "sndwnd", "rcvwnd", "datashard",
                "parityshard", "dscp", "nocomp", "acknodelay", "nodelay", "interval", "resend", "sockbuf", "smuxver", "smuxbuf",
                "framesize", "streambuf", "keepalive"},
}


def _fail(code="PROXY_NODE_INVALID", message="节点内容不完整或格式无效，请复制完整节点链接。"):
    raise AppError(code, message, 422)


def _unsupported():
    _fail("PROXY_NODE_UNSUPPORTED", "节点包含当前未支持的连接参数，请使用机场导出的 Clash/Mihomo 节点订阅。")


def _decode(value):
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        _fail()
    try:
        return unquote_to_bytes(value).decode("utf-8")
    except (UnicodeError, ValueError):
        _fail()


def _base64(value):
    if isinstance(value, str):
        try:
            value = value.encode("ascii")
        except UnicodeError:
            _fail()
    value = re.sub(rb"\s+", b"", value)
    if not value or len(value) % 4 == 1 or not re.fullmatch(rb"[A-Za-z0-9+/_-]*={0,2}", value):
        _fail()
    try:
        return base64.b64decode(value + b"=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        _fail()


def _string(value, *, empty=False, maximum=65536):
    if not isinstance(value, str) or len(value) > maximum or (not value and not empty) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _fail()
    return value


def _integer(value, lower=0, upper=2**31 - 1):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    if type(value) is not int or not lower <= value <= upper:
        _fail()
    return value


def _boolean(value):
    if type(value) is bool:
        return value
    if value in ("1", "true", "True", 1):
        return True
    if value in ("0", "false", "False", 0):
        return False
    _fail()


def _uuid(value):
    try:
        result = UUID(_string(value))
    except (ValueError, TypeError, AttributeError):
        _fail()
    return str(result)


def _host(value):
    value = _string(value, maximum=253).strip("[]")
    if any(c.isspace() or c in "/\\?#@%" for c in value):
        _fail()
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError:
        try:
            value = value.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError:
            _fail()
        if not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", value) or any(len(part) > 63 for part in value.split(".")):
            _fail()
        return value


def _name(value):
    if not isinstance(value, str) or "://" in value:
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).split())[:180]


def _tree(value):
    """Reject unsafe YAML graphs, non-JSON values and local certificate paths."""
    active, visits = set(), 0

    def walk(item, depth=0):
        nonlocal visits
        visits += 1
        if visits > 200000 or depth > 20:
            _fail("PROXY_SUBSCRIPTION_INVALID", "订阅结构过于复杂，请使用只包含节点的订阅。")
        if isinstance(item, (dict, list)):
            if id(item) in active:
                _fail("PROXY_SUBSCRIPTION_INVALID", "订阅包含循环引用，请使用普通节点订阅。")
            active.add(id(item))
            if isinstance(item, dict):
                for key, child in item.items():
                    if not isinstance(key, str):
                        _fail()
                    if key in {"certificate", "private-key"} and child and (not isinstance(child, str) or "-----BEGIN " not in child):
                        _fail("PROXY_NODE_EXTERNAL_FILE", "节点引用了外部证书文件，请使用自包含节点或内嵌 PEM 证书。")
                    walk(child, depth + 1)
            else:
                for child in item:
                    walk(child, depth + 1)
            active.remove(id(item))
        elif item is not None and type(item) not in (str, int, float, bool):
            _fail()
        elif isinstance(item, str) and (len(item) > MAX_LINK_BYTES or any(ord(c) == 0 for c in item)):
            _fail()
        elif type(item) is float and (item != item or abs(item) == float("inf")):
            _fail()

    walk(value)


def _headers(value, *, lists=False):
    if not isinstance(value, dict):
        _fail()
    for key, child in value.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+", key):
            _fail()
        if lists:
            if not isinstance(child, list) or not child:
                _fail()
            for text in child:
                _string(text, empty=True)
        else:
            _string(child, empty=True)


def _validate_proxy(value):
    """Validate/copy one standalone Mihomo mapping without running anything."""
    _tree(value)
    if not isinstance(value, dict):
        _fail()
    proxy = copy.deepcopy(value)
    kind = proxy.get("type")
    if not isinstance(kind, str) or kind.lower() not in _TYPES:
        _unsupported()
    kind = proxy["type"] = kind.lower()
    source, target = ("sni", "servername") if kind in {"vmess", "vless"} else ("servername", "sni")
    if source in proxy and kind != "ss":
        if target in proxy and proxy[target] != proxy[source]:
            _fail()
        proxy[target] = proxy.pop(source)
    if kind == "trojan" and "tls" in proxy:
        if not _boolean(proxy.pop("tls")):
            _fail()
    if any(key not in _FIELDS[kind] for key in proxy):
        _unsupported()
    proxy["server"] = _host(proxy.get("server"))
    proxy["port"] = _integer(proxy.get("port", 443 if kind == "hysteria2" else None), 1, 65535)
    for key in _BOOLS & proxy.keys():
        proxy[key] = _boolean(proxy[key])
    if kind in {"vmess", "vless"}:
        proxy["uuid"] = _uuid(proxy.get("uuid"))
    if kind == "vmess":
        proxy["alterId"] = _integer(proxy.get("alterId", 0), 0, 65535)
        proxy["cipher"] = _string(proxy.get("cipher", "auto")).lower()
        if proxy["cipher"] not in _VMESS_CIPHERS:
            _unsupported()
    if kind in {"ss", "trojan"}:
        _string(proxy.get("password"))
    if kind == "ss":
        proxy["cipher"] = _string(proxy.get("cipher")).lower()
        if proxy["cipher"] not in _SS_CIPHERS:
            _unsupported()
        if proxy["cipher"].startswith("2022-"):
            size = 16 if proxy["cipher"] == "2022-blake3-aes-128-gcm" else 32
            if any(len(_base64(key)) != size for key in proxy["password"].split(":")):
                _fail()
    if kind == "tuic":
        if proxy.get("token"):
            _string(proxy["token"])
            if proxy.get("uuid") or proxy.get("password"):
                _fail()
        else:
            proxy["uuid"] = _uuid(proxy.get("uuid"))
            _string(proxy.get("password"))
        if proxy.get("udp-relay-mode", "native") not in {"native", "quic"} or proxy.get("congestion-controller", "cubic") not in {"cubic", "new_reno", "bbr"}:
            _unsupported()
    if kind in {"http", "socks5"}:
        for key in ("username", "password"):
            if key in proxy:
                _string(proxy[key], empty=True)
    if kind == "hysteria2":
        if "password" in proxy:
            _string(proxy["password"], empty=True)
        if proxy.get("obfs", "") not in {"", "salamander", "gecko"}:
            _unsupported()
        if proxy.get("obfs"):
            _string(proxy.get("obfs-password"))
        if "ports" in proxy:
            _port_ranges(proxy["ports"])
        if "hop-interval" in proxy and not re.fullmatch(r"[1-9]\d*(?:-[1-9]\d*)?", str(proxy["hop-interval"])):
            _fail()
        for key in ("up", "down"):
            if key in proxy:
                proxy[key] = str(proxy[key])
                if not re.fullmatch(r"[1-9]\d*(?:\.\d+)?(?:\s*[kKmMgG]?[bB]ps)?", proxy[key]):
                    _fail()
    if kind in _NETWORKS:
        network = proxy["network"] = proxy.get("network", "tcp")
        if network not in _NETWORKS[kind]:
            _unsupported()
        for field, expected in (("ws-opts", "ws"), ("ws-headers", "ws"), ("http-opts", "http"), ("h2-opts", "h2"), ("grpc-opts", "grpc")):
            if field in proxy and network != expected:
                _fail()
    if "packet-encoding" in proxy and proxy["packet-encoding"] not in {"packetaddr", "xudp"}:
        _unsupported()
    if kind == "vless":
        if proxy.get("flow", "") not in {"", "xtls-rprx-vision"}:
            _unsupported()
        if proxy.get("flow") and (proxy["network"] != "tcp" or not proxy.get("tls")):
            _fail("PROXY_NODE_INVALID", "Vision 节点需要 TCP 和 TLS/Reality，请复制完整节点链接。")
        if proxy.get("encryption") in ("", "none"):
            proxy.pop("encryption", None)
        elif "encryption" in proxy and not _string(proxy["encryption"]).startswith("mlkem768x25519plus."):
            _unsupported()
    for key in ("sni", "servername", "name-cert-verify"):
        if key in proxy:
            if proxy[key] in (None, ""):
                proxy.pop(key)
            else:
                proxy[key] = _host(proxy[key])
    if "client-fingerprint" in proxy and proxy["client-fingerprint"] not in _FINGERPRINTS:
        _unsupported()
    if "alpn" in proxy:
        _string_list(proxy["alpn"])
    if "fingerprint" in proxy and (not isinstance(proxy["fingerprint"], str) or not re.fullmatch(r"[0-9a-fA-F]{64}", proxy["fingerprint"].replace(":", ""))):
        _fail()
    for key, allowed in _NESTED.items():
        if key in proxy and (not isinstance(proxy[key], dict) or set(proxy[key]) - allowed):
            _unsupported()
    if bool(proxy.get("certificate")) != bool(proxy.get("private-key")):
        _fail("PROXY_NODE_INVALID", "节点的客户端证书与私钥需要同时提供。")
    reality = proxy.get("reality-opts")
    if reality is not None:
        if kind not in {"vmess", "vless", "trojan"} or kind != "trojan" and not proxy.get("tls"):
            _fail()
        if len(_base64(_string(reality.get("public-key")))) != 32:
            _fail("PROXY_NODE_INVALID", "Reality 公钥格式无效，请复制完整节点链接。")
        if not isinstance(reality.get("short-id", ""), str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,8}", reality.get("short-id", "")):
            _fail("PROXY_NODE_INVALID", "Reality 短 ID 格式无效，请复制完整节点链接。")
        if "support-x25519mlkem768" in reality:
            reality["support-x25519mlkem768"] = _boolean(reality["support-x25519mlkem768"])
        proxy.setdefault("client-fingerprint", "chrome")
    if "headers" in proxy:
        _headers(proxy["headers"])
    if "ws-headers" in proxy:
        _headers(proxy["ws-headers"])
        opts = proxy.setdefault("ws-opts", {})
        # The legacy VLESS field is no longer consumed by the managed core;
        # VMess has no such field. Normalize both to the current WS schema.
        current = opts.setdefault("headers", {})
        _headers(current)
        for key, child in proxy.pop("ws-headers").items():
            existing = next((value for header, value in current.items() if header.lower() == key.lower()), child)
            if existing != child:
                _fail()
            if not any(header.lower() == key.lower() for header in current):
                current[key] = child
    if "ws-opts" in proxy:
        opts = proxy["ws-opts"]
        if "path" in opts:
            _string(opts["path"], empty=True)
        if "headers" in opts:
            _headers(opts["headers"])
        if "max-early-data" in opts:
            opts["max-early-data"] = _integer(opts["max-early-data"], 0, 2**24)
        if "early-data-header-name" in opts and not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+", _string(opts["early-data-header-name"])):
            _fail()
        for key in ("v2ray-http-upgrade", "v2ray-http-upgrade-fast-open"):
            if key in opts:
                opts[key] = _boolean(opts[key])
    if "http-opts" in proxy:
        opts = proxy["http-opts"]
        if "method" in opts and not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+", _string(opts["method"])):
            _fail()
        if "path" in opts:
            _string_list(opts["path"])
        if "headers" in opts:
            _headers(opts["headers"], lists=True)
    if "h2-opts" in proxy:
        if "host" in proxy["h2-opts"]:
            _string_list(proxy["h2-opts"]["host"])
        if "path" in proxy["h2-opts"]:
            _string(proxy["h2-opts"]["path"], empty=True)
    if "grpc-opts" in proxy:
        for key in ("grpc-service-name", "grpc-user-agent"):
            if key in proxy["grpc-opts"]:
                _string(proxy["grpc-opts"][key], empty=True)
        for key in ("ping-interval", "max-connections", "min-streams", "max-streams"):
            if key in proxy["grpc-opts"]:
                proxy["grpc-opts"][key] = _integer(proxy["grpc-opts"][key])
    if "smux" in proxy:
        opts = proxy["smux"]
        if opts.get("protocol", "smux") not in {"smux", "yamux", "h2mux"}:
            _unsupported()
        for key in ("enabled", "statistic", "only-tcp", "padding"):
            if key in opts:
                opts[key] = _boolean(opts[key])
        for key in ("max-connections", "min-streams", "max-streams"):
            if key in opts:
                opts[key] = _integer(opts[key])
        if "brutal-opts" in opts:
            brutal = opts["brutal-opts"]
            if not isinstance(brutal, dict) or set(brutal) - {"enabled", "up", "down"}:
                _unsupported()
            if "enabled" in brutal:
                brutal["enabled"] = _boolean(brutal["enabled"])
            for key in ("up", "down"):
                if key in brutal:
                    brutal[key] = _integer(brutal[key])
    if "plugin" in proxy or "plugin-opts" in proxy:
        plugin, opts = proxy.get("plugin"), proxy.get("plugin-opts", {})
        if plugin not in _PLUGIN_FIELDS or not isinstance(opts, dict) or set(opts) - _PLUGIN_FIELDS[plugin]:
            _unsupported()
        if plugin == "obfs" and opts.get("mode") not in {"http", "tls"}:
            _fail()
        if plugin in {"v2ray-plugin", "gost-plugin"} and opts.get("mode", "websocket") != "websocket":
            _unsupported()
        for key in ("tls", "mux", "skip-cert-verify", "v2ray-http-upgrade"):
            if key in opts:
                opts[key] = _boolean(opts[key])
        if "headers" in opts:
            _headers(opts["headers"])
    proxy["name"] = _name(proxy.get("name")) or kind.upper() + " · " + node_id(proxy)[:8]
    return proxy


def validate_proxy(value):
    """Safe public wrapper for YAML mappings as well as parsed share links."""
    try:
        return _validate_proxy(value)
    except AppError:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, UnicodeError, RecursionError):
        _fail()


def _string_list(value):
    if not isinstance(value, list) or not value or len(value) > 50:
        _fail()
    for text in value:
        _string(text)
    return value


def _port_ranges(value):
    if not isinstance(value, str) or not value or len(value) > 1000:
        _fail()
    for part in value.split(","):
        if not re.fullmatch(r"\d+(?:-\d+)?", part):
            _fail()
        numbers = [_integer(number, 1, 65535) for number in part.split("-")]
        if numbers[0] > numbers[-1]:
            _fail()


class _Query:
    def __init__(self, value):
        if re.search(r"%(?![0-9a-fA-F]{2})", value):
            _fail()
        self.values = {}
        try:
            pairs = parse_qsl(value, keep_blank_values=True, strict_parsing=False, encoding="utf-8", errors="strict", max_num_fields=100)
        except (ValueError, UnicodeError):
            _fail()
        for key, child in pairs:
            if key in self.values and self.values[key] != child:
                _fail()
            self.values[key] = child
        self.used = set()

    def take(self, *keys, default=None):
        found = [(key, self.values[key]) for key in keys if key in self.values]
        self.used.update(key for key, _ in found)
        if len({value for _, value in found}) > 1:
            _fail()
        return found[0][1] if found else default

    def finish(self):
        if set(self.values) - self.used:
            _unsupported()


def _tls(proxy, query, *, always=False):
    security = query.take("security", default="tls" if always else "none")
    if security not in {"", "none", "tls", "reality"} or always and security in {"", "none"}:
        _unsupported()
    enabled = security in {"tls", "reality"}
    if proxy["type"] in {"vmess", "vless", "http", "socks5"}:
        proxy["tls"] = enabled
    name = query.take("sni", "peer", "servername", "serverName")
    fingerprint = query.take("fp", "client-fingerprint")
    insecure = query.take("allowInsecure", "allow_insecure", "insecure", "skip-cert-verify")
    alpn = query.take("alpn")
    pin = query.take("pinSHA256", "fingerprint")
    if not enabled and any(value not in (None, "") for value in (name, fingerprint, insecure, alpn, pin)):
        _fail()
    if name:
        proxy["servername" if proxy["type"] in {"vmess", "vless"} else "sni"] = name
    if fingerprint:
        proxy["client-fingerprint"] = fingerprint
    if insecure not in (None, ""):
        proxy["skip-cert-verify"] = _boolean(insecure)
    if alpn:
        proxy["alpn"] = alpn.split(",")
    if pin:
        proxy["fingerprint"] = pin
    key, short = query.take("pbk", "public-key"), query.take("sid", "short-id")
    hybrid = query.take("support-x25519mlkem768")
    if security == "reality":
        proxy["reality-opts"] = {"public-key": _string(key), "short-id": short or ""}
        if hybrid is not None:
            proxy["reality-opts"]["support-x25519mlkem768"] = _boolean(hybrid)
    elif key is not None or short is not None or hybrid is not None:
        _fail()


def _transport(proxy, query):
    network = query.take("type", "network", default="tcp") or "tcp"
    header = query.take("headerType", default="none") or "none"
    if header not in {"none", "http"}:
        _unsupported()
    if header == "http":
        if network != "tcp":
            _fail()
        network = "http"
    if network == "httpupgrade":
        network = "ws"
        proxy["ws-opts"] = {"v2ray-http-upgrade": True}
    if network not in _NETWORKS.get(proxy["type"], set()):
        _unsupported()
    proxy["network"] = network
    host, path = query.take("host"), query.take("path")
    if network == "ws":
        opts = proxy.setdefault("ws-opts", {})
        opts["path"] = path or "/"
        if host:
            opts["headers"] = {"Host": host}
        early = query.take("ed", "maxEarlyData", "max-early-data")
        early_header = query.take("eh", "earlyDataHeaderName", "early-data-header-name")
        if early not in (None, ""):
            opts["max-early-data"] = _integer(early, 0, 2**24)
        if early_header:
            opts["early-data-header-name"] = early_header
    elif network == "http":
        proxy["http-opts"] = {"path": (path or "/").split(",")}
        if host:
            proxy["http-opts"]["headers"] = {"Host": host.split(",")}
    elif network == "h2":
        proxy["h2-opts"] = {"path": path or "/"}
        if host:
            proxy["h2-opts"]["host"] = host.split(",")
    elif network == "grpc":
        if host or path:
            _unsupported()
        mode = query.take("mode", default="gun")
        if mode not in {"", "gun"}:
            _unsupported()
        proxy["grpc-opts"] = {"grpc-service-name": query.take("serviceName", "service-name", "grpc-service-name", default="")}
    elif host or path:
        _unsupported()


def _vmess(value):
    try:
        payload = json.loads(_base64(_decode(value)).decode("utf-8"))
    except (ValueError, UnicodeError, TypeError):
        _fail()
    _tree(payload)
    if not isinstance(payload, dict) or set(payload) - {"v", "ps", "name", "remark", "remarks", "add", "port", "id", "aid", "scy", "net", "type", "host", "path", "tls", "sni", "alpn", "fp", "allowInsecure", "skip-cert-verify", "udp", "pbk", "sid"}:
        _unsupported()
    if str(payload.get("v", "2")) not in {"1", "2"}:
        _unsupported()
    proxy = {"type": "vmess", "server": payload.get("add"), "port": payload.get("port"), "uuid": payload.get("id"),
             "alterId": payload.get("aid", 0) or 0, "cipher": payload.get("scy", "auto") or "auto", "udp": payload.get("udp", True),
             "name": payload.get("ps") or payload.get("name") or payload.get("remarks") or payload.get("remark")}
    query_values = {"type": payload.get("net", "tcp"), "headerType": payload.get("type", "none"),
                    "security": payload.get("tls", "none") or "none"}
    if type(payload.get("tls")) is bool:
        query_values["security"] = "tls" if payload["tls"] else "none"
    for key in ("host", "path", "sni", "fp", "alpn", "allowInsecure", "skip-cert-verify", "pbk", "sid"):
        if key in payload and payload[key] not in (None, ""):
            query_values[key] = payload[key]
    if isinstance(query_values.get("alpn"), list):
        query_values["alpn"] = ",".join(_string_list(query_values["alpn"]))
    for key in ("allowInsecure", "skip-cert-verify"):
        if key in query_values and type(query_values[key]) is bool:
            query_values[key] = "true" if query_values[key] else "false"
    from urllib.parse import urlencode
    query = _Query(urlencode(query_values))
    _tls(proxy, query)
    _transport(proxy, query)
    query.finish()
    return proxy


def _plugin(value):
    parts = value.split(";")
    name = {"obfs-local": "obfs", "simple-obfs": "obfs"}.get(parts[0], parts[0])
    if name not in _PLUGIN_FIELDS:
        _unsupported()
    opts = {}
    for part in parts[1:]:
        if not part:
            continue
        key, separator, child = part.partition("=")
        key = {"obfs": "mode", "obfs-host": "host"}.get(key, key) if name == "obfs" else key
        if key in opts or key not in _PLUGIN_FIELDS[name]:
            _unsupported()
        opts[key] = child if separator else True
    if name in {"v2ray-plugin", "gost-plugin"}:
        opts.setdefault("mode", "websocket")
    return name, opts


def _ss(body):
    if "@" not in body.split("?", 1)[0]:
        encoded, marker, fragment = body.partition("#")
        try:
            decoded = _base64(_decode(encoded)).decode("utf-8")
        except UnicodeError:
            _fail()
        auth, separator, endpoint = decoded.rpartition("@")
        if not separator:
            _fail()
        # The old full-payload format stores password bytes rather than escaped
        # URL userinfo, so protect literal @/#/?/slashes before using urlsplit.
        body = quote(auth, safe="") + "@" + endpoint + ("#" + fragment if marker else "")
    parsed = _url("ss://" + body)
    raw = parsed.netloc.rsplit("@", 1)[0]
    if "@" not in parsed.netloc:
        _fail()
    auth = _decode(raw)
    if ":" not in auth:
        try:
            auth = _base64(auth).decode("utf-8")
        except UnicodeError:
            _fail()
    cipher, separator, password = auth.partition(":")
    if not separator:
        _fail()
    query = _Query(parsed.query)
    proxy = {"type": "ss", "server": parsed.hostname, "port": _port(parsed), "cipher": cipher, "password": password,
             "udp": True, "name": _decode(parsed.fragment)}
    plugin = query.take("plugin")
    if plugin:
        proxy["plugin"], proxy["plugin-opts"] = _plugin(plugin)
    udp = query.take("udp")
    uot = query.take("uot", "udp-over-tcp")
    version = query.take("udp-over-tcp-version")
    if udp is not None:
        proxy["udp"] = _boolean(udp)
    if uot is not None:
        proxy["udp-over-tcp"] = _boolean(uot)
    if version is not None:
        proxy["udp-over-tcp-version"] = _integer(version, 1, 2)
    query.finish()
    return proxy


def _url(value):
    try:
        parsed = urlsplit(value)
        if parsed.path not in ("", "/") or not parsed.hostname:
            _fail()
        parsed.port
        return parsed
    except ValueError:
        _fail()


def _port(parsed, default=None):
    try:
        return _integer(parsed.port if parsed.port is not None else default, 1, 65535)
    except ValueError:
        _fail()


def _uri(value):
    parsed = _url(value)
    scheme = parsed.scheme.lower()
    kind = {"https": "http", "socks": "socks5", "socks5h": "socks5", "hy2": "hysteria2"}.get(scheme, scheme)
    if kind not in _TYPES:
        _unsupported()
    defaults = {"http": 80, "https": 443, "socks": 1080, "socks5": 1080, "socks5h": 1080, "hysteria2": 443, "hy2": 443}
    proxy = {"type": kind, "server": parsed.hostname, "port": _port(parsed, defaults.get(scheme)), "name": _decode(parsed.fragment)}
    query = _Query(parsed.query)
    raw_auth = parsed.netloc.rsplit("@", 1)[0] if "@" in parsed.netloc else ""
    auth = _decode(raw_auth)
    if kind in {"http", "socks5"}:
        if raw_auth:
            username, separator, password = auth.partition(":")
            if not separator:
                _fail()
            proxy.update(username=username, password=password)
        tls = query.take("tls")
        if scheme == "https":
            if tls is not None and not _boolean(tls):
                _fail()
            tls = True
        if tls is not None:
            proxy["tls"] = _boolean(tls)
        insecure = query.take("insecure", "skip-cert-verify")
        if insecure is not None:
            if not proxy.get("tls"):
                _fail()
            proxy["skip-cert-verify"] = _boolean(insecure)
        if kind == "http":
            sni = query.take("sni")
            if sni:
                if not proxy.get("tls"):
                    _fail()
                proxy["sni"] = sni
        if kind == "socks5":
            proxy["udp"] = _boolean(query.take("udp", default="true"))
    elif kind == "vless":
        proxy.update(uuid=auth, udp=True)
        encryption = query.take("encryption", default="none")
        if encryption not in ("", "none"):
            _unsupported()
        flow = query.take("flow")
        if flow:
            proxy["flow"] = flow
        packet = query.take("packetEncoding", "packet-encoding")
        if packet:
            if packet not in {"packetaddr", "xudp"}:
                _unsupported()
            proxy["packet-encoding"] = packet
        _tls(proxy, query)
        _transport(proxy, query)
    elif kind == "trojan":
        proxy.update(password=auth, udp=True)
        _tls(proxy, query, always=True)
        _transport(proxy, query)
    elif kind in {"hysteria2", "tuic"}:
        if kind == "hysteria2":
            proxy["password"] = auth
            for key in ("obfs", "obfs-password", "up", "down", "hop-interval", "obfs-min-packet-size", "obfs-max-packet-size"):
                item = query.take(key)
                if item is not None:
                    proxy[key] = item
            ports = query.take("mport", "ports")
            if ports:
                proxy["ports"] = ports
        else:
            username, separator, password = auth.partition(":")
            if separator:
                proxy.update(uuid=username, password=password)
            else:
                proxy["token"] = auth
            for target, keys in (("congestion-controller", ("congestion_control", "congestion-controller")),
                                 ("udp-relay-mode", ("udp_relay_mode", "udp-relay-mode")),
                                 ("disable-sni", ("disable_sni", "disable-sni")), ("reduce-rtt", ("reduce_rtt", "reduce-rtt"))):
                item = query.take(*keys)
                if item is not None:
                    proxy[target] = item
        _tls(proxy, query, always=True)
    else:
        _unsupported()
    query.finish()
    return proxy


def parse_node(link: str) -> dict:
    """Return one private Mihomo proxy mapping; all failures are safe AppErrors."""
    if not isinstance(link, str) or len(link.encode("utf-8")) > MAX_LINK_BYTES:
        _fail()
    link = link.strip()
    if not link or any(ord(c) < 32 or ord(c) == 127 for c in link) or any(c.isspace() for c in link.split("#", 1)[0]):
        _fail()
    scheme, separator, body = link.partition("://")
    if not separator:
        _fail()
    try:
        if scheme.lower() == "vmess":
            proxy = _vmess(body)
        elif scheme.lower() == "ss":
            proxy = _ss(body)
        else:
            proxy = _uri(link)
        return validate_proxy(proxy)
    except AppError:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, UnicodeError, RecursionError):
        _fail()


def node_id(proxy: dict) -> str:
    """Stable identifier for credentials + options, independent of display name."""
    content = {key: value for key, value in proxy.items() if key != "name"}
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()[:32]


def public_node(proxy: dict) -> dict:
    """Only safe labels/identifiers; no address, UUID, password, URL or raw config."""
    return {"id": node_id(proxy), "name": _name(proxy.get("name")) or str(proxy.get("type", "")).upper(), "type": proxy.get("type")}


class _Loader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    explicit = set()
    for key_node, _ in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in explicit:
            _fail("PROXY_SUBSCRIPTION_INVALID", "订阅包含重复或无效字段，请使用普通 Clash/Mihomo 节点订阅。")
        explicit.add(key)
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            _fail("PROXY_SUBSCRIPTION_INVALID", "订阅包含重复或无效字段，请使用普通 Clash/Mihomo 节点订阅。")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _subscription_rows(content, content_type=None, *, depth=0):
    if isinstance(content, str):
        content = content.encode("utf-8")
    if not isinstance(content, bytes) or not content or len(content) > MAX_SUBSCRIPTION_BYTES:
        _fail("PROXY_SUBSCRIPTION_INVALID", "订阅为空或过大，请使用只包含节点的订阅。")
    try:
        text = content.decode("utf-8-sig").strip()
    except UnicodeError:
        _fail("PROXY_SUBSCRIPTION_INVALID", "订阅不是可读取的 UTF-8 节点文本。")
    if not text or re.match(r"\s*<(?:!doctype|html|head|body)", text, re.I) or content_type and "html" in content_type.lower():
        _fail("PROXY_SUBSCRIPTION_INVALID", "订阅返回了网页，请使用机场的 Clash/Mihomo 或 URI 节点订阅地址。")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if lines and any(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", line) for line in lines):
        return lines
    try:
        data = yaml.load(text, Loader=_Loader)
    except AppError:
        raise
    except (yaml.YAMLError, ValueError, RecursionError, UnicodeError):
        data = None
    if isinstance(data, dict):
        # Never resolve proxy-providers/rule-providers or apply any top-level keys.
        if not isinstance(data.get("proxies"), list) or not data["proxies"]:
            _fail("PROXY_SUBSCRIPTION_INVALID", "订阅没有内嵌节点，请选择包含 proxies 的 Clash/Mihomo 或 URI 订阅。")
        return data["proxies"]
    if isinstance(data, list) and data and all(isinstance(row, (dict, str)) for row in data):
        return data
    if depth < 2:
        try:
            decoded = _base64(text)
        except AppError:
            decoded = None
        if decoded:
            return _subscription_rows(decoded, None, depth=depth + 1)
    _fail("PROXY_SUBSCRIPTION_INVALID", "无法识别订阅，请使用包含 proxies 的 Clash/Mihomo 或 URI 节点订阅。")


def parse_subscription_with_warnings(content: bytes | str, content_type: str | None = None) -> tuple[list[dict], list[dict]]:
    """Parse usable nodes plus safe skipped-row notices (index/code only).

    Use this when showing partial imports to the user. ``parse_subscription`` is
    strict so unsupported nodes are never discarded without a caller's notice.
    """
    rows = _subscription_rows(content, content_type)
    if len(rows) > MAX_NODES:
        _fail("PROXY_SUBSCRIPTION_INVALID", "订阅节点数量过多，请使用较小的节点订阅。")
    proxies, warnings, seen = [], [], set()
    for index, row in enumerate(rows, 1):
        try:
            proxy = parse_node(row) if isinstance(row, str) else validate_proxy(row)
        except AppError as error:
            warnings.append({"index": index, "code": error.code})
            continue
        identity = node_id(proxy)
        if identity not in seen:
            proxies.append(proxy)
            seen.add(identity)
    if not proxies:
        _fail("PROXY_SUBSCRIPTION_INVALID", "订阅没有可用节点，请使用支持的自包含 Clash/Mihomo 或 URI 节点。")
    names = Counter(proxy["name"] for proxy in proxies)
    for proxy in proxies:
        if names[proxy["name"]] > 1:
            proxy["name"] = proxy["name"][:160] + " · " + node_id(proxy)[:8]
    return proxies, warnings


def parse_subscription(content: bytes | str, content_type: str | None = None) -> list[dict]:
    """Strict list API. Private configs never appear in partial-import errors."""
    proxies, warnings = parse_subscription_with_warnings(content, content_type)
    if warnings:
        raise AppError("PROXY_SUBSCRIPTION_PARTIAL", "订阅中有不支持或无效的节点，请使用可解析的节点订阅，或仅导入可用节点。", 422,
                       details={"valid_count": len(proxies), "invalid": warnings})
    return proxies

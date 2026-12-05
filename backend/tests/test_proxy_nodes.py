"""Synthetic proxy import compatibility; no network or personal credentials."""
import base64
import copy
import json
from urllib.parse import quote, urlencode

import pytest

from piktidy_v2.errors import AppError
from piktidy_v2.proxy_nodes import (node_id, parse_node, parse_subscription,
                                    parse_subscription_with_warnings, public_node, validate_proxy)


UUID = "11111111-2222-4333-8444-555555555555"
PUBLIC_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
PASSWORD = "fixture:secret@+/ with unicode 中文"


def b64(value, *, urlsafe=True, padded=False):
    if isinstance(value, str):
        value = value.encode()
    encoded = (base64.urlsafe_b64encode if urlsafe else base64.b64encode)(value).decode()
    return encoded if padded else encoded.rstrip("=")


def vless(**query):
    return "vless://" + UUID + "@relay.example:443?" + urlencode(query) + "#" + quote("香港主节点")


def vmess(**changes):
    payload = {"v": "2", "ps": "日本 VMess", "add": "relay.example", "port": "443", "id": UUID,
               "aid": "0", "scy": "auto", "net": "ws", "type": "none", "host": "cdn.example", "path": "/socket", "tls": "tls",
               "sni": "secure.example", "alpn": "h2,http/1.1", "fp": "chrome", **changes}
    return "vmess://" + b64(json.dumps(payload, ensure_ascii=False))


def ss(password=PASSWORD, *, fragment="美国 SS"):
    return "ss://" + b64("aes-128-gcm:" + password) + "@[2001:db8::1]:8388#" + quote(fragment)


def test_vmess_json_base64_preserves_tls_websocket_and_chinese_name():
    node = parse_node(vmess())
    assert node == {"name": "日本 VMess", "type": "vmess", "server": "relay.example", "port": 443, "uuid": UUID,
                    "alterId": 0, "cipher": "auto", "udp": True, "tls": True, "servername": "secure.example",
                    "client-fingerprint": "chrome", "alpn": ["h2", "http/1.1"], "network": "ws",
                    "ws-opts": {"path": "/socket", "headers": {"Host": "cdn.example"}}}
    assert parse_node(vmess(tls=True))["tls"] is True


def test_vmess_http_disguise_and_grpc_do_not_become_plain_tcp():
    disguised = parse_node(vmess(net="tcp", type="http", host="a.example,b.example", path="/one,/two"))
    assert disguised["network"] == "http"
    assert disguised["http-opts"] == {"path": ["/one", "/two"], "headers": {"Host": ["a.example", "b.example"]}}
    grpc = parse_node(vmess(net="grpc", host="", path=""))
    assert grpc["network"] == "grpc" and grpc["grpc-opts"] == {"grpc-service-name": ""}


def test_vless_reality_vision_public_key_and_short_id_match_mihomo_fields():
    node = parse_node(vless(security="reality", encryption="none", type="tcp", flow="xtls-rprx-vision",
                            sni="edge.example", fp="chrome", pbk=PUBLIC_KEY, sid="12ab", **{"support-x25519mlkem768": "true"}))
    assert node["reality-opts"] == {"public-key": PUBLIC_KEY, "short-id": "12ab", "support-x25519mlkem768": True}
    assert node["tls"] and node["servername"] == "edge.example" and node["flow"] == "xtls-rprx-vision"
    assert "encryption" not in node
    plain = parse_node(vless(type="tcp", security="none", encryption="none"))
    assert not plain["tls"] and "reality-opts" not in plain


def test_vless_websocket_early_data_http_upgrade_and_grpc_names_are_retained():
    ws = parse_node(vless(type="ws", security="tls", sni="edge.example", host="cdn.example", path="/vless?x=1", ed=2048, eh="Sec-WebSocket-Protocol"))
    assert ws["ws-opts"] == {"path": "/vless?x=1", "headers": {"Host": "cdn.example"},
                              "max-early-data": 2048, "early-data-header-name": "Sec-WebSocket-Protocol"}
    upgrade = parse_node(vless(type="httpupgrade", security="tls", host="cdn.example", path="/upgrade"))
    assert upgrade["network"] == "ws" and upgrade["ws-opts"]["v2ray-http-upgrade"] is True
    grpc = parse_node(vless(type="grpc", security="tls", serviceName="service/path", mode="gun"))
    assert grpc["grpc-opts"] == {"grpc-service-name": "service/path"}


@pytest.mark.parametrize("query", [
    {"type": "quic"}, {"type": "grpc", "mode": "multi"}, {"type": "grpc", "authority": "edge.example"},
    {"security": "reality", "pbk": PUBLIC_KEY, "sid": "f"}, {"security": "reality", "pbk": "short", "sid": "12ab"},
    {"security": "reality", "pbk": PUBLIC_KEY, "spx": "/"}, {"security": "tls", "flow": "xtls-rprx-direct"},
    {"security": "none", "sni": "edge.example"}, {"security": "tls", "flow": "xtls-rprx-vision", "type": "ws"},
    {"encryption": "unsupported-cipher"}, {"security": "tls", "unsupported-secret-key": PASSWORD},
])
def test_unusable_or_xray_only_parameters_are_reported_without_secret_echo(query):
    link = vless(**query)
    with pytest.raises(AppError) as error:
        parse_node(link)
    serialized = json.dumps(error.value.public(), ensure_ascii=False)
    assert UUID not in serialized and PUBLIC_KEY not in serialized and PASSWORD not in serialized and "vless://" not in serialized


def test_shadowsocks_sip002_raw_legacy_and_base64_keep_exact_password_and_ipv6():
    node = parse_node(ss())
    assert node["server"] == "2001:db8::1" and node["port"] == 8388 and node["password"] == PASSWORD
    raw = "ss://aes-128-gcm:" + quote(PASSWORD, safe="") + "@[2001:db8::1]:8388#different-name"
    legacy = "ss://" + b64("aes-128-gcm:" + PASSWORD + "@[2001:db8::1]:8388") + "#old-format"
    assert node_id(parse_node(raw)) == node_id(node) == node_id(parse_node(legacy))


def test_shadowsocks_builtin_plugins_are_parsed_without_external_programs():
    auth = b64("chacha20-ietf-poly1305:password")
    base = "ss://" + auth + "@relay.example:443?"
    obfs = parse_node(base + urlencode({"plugin": "obfs-local;obfs=tls;obfs-host=cdn.example"}))
    assert obfs["plugin"] == "obfs" and obfs["plugin-opts"] == {"mode": "tls", "host": "cdn.example"}
    ws = parse_node(base + urlencode({"plugin": "v2ray-plugin;tls;host=cdn.example;path=/socket;mux=true"}))
    assert ws["plugin-opts"] == {"mode": "websocket", "tls": True, "host": "cdn.example", "path": "/socket", "mux": True}
    with pytest.raises(AppError):
        parse_node(base + urlencode({"plugin": "external-program;command=secret-command"}))


def test_shadowsocks_2022_key_lengths_are_checked_before_the_core_is_started():
    key = b64(bytes(range(16)), urlsafe=False, padded=True)
    good = "ss://" + b64("2022-blake3-aes-128-gcm:" + key) + "@relay.example:443"
    assert parse_node(good)["password"] == key
    with pytest.raises(AppError):
        parse_node("ss://" + b64("2022-blake3-aes-256-gcm:" + key) + "@relay.example:443")


def test_trojan_password_tls_and_websocket_are_not_reinterpreted_as_uuid():
    link = "trojan://" + quote(PASSWORD, safe="") + "@relay.example:443?" + urlencode({"sni": "secure.example", "type": "ws", "path": "/trojan", "host": "cdn.example", "allowInsecure": "0"})
    node = parse_node(link)
    assert node["password"] == PASSWORD and node["sni"] == "secure.example" and node["skip-cert-verify"] is False
    assert node["ws-opts"] == {"path": "/trojan", "headers": {"Host": "cdn.example"}}
    assert "uuid" not in node and "tls" not in node


def test_hysteria2_auth_obfuscation_bandwidth_and_port_hopping():
    query = {"sni": "secure.example", "obfs": "salamander", "obfs-password": "obfs-secret", "up": "30 Mbps", "down": "200",
             "mport": "443-8443,9000", "hop-interval": "15-30", "insecure": "0", "alpn": "h3", "pinSHA256": "ab" * 32}
    node = parse_node("hy2://" + quote(PASSWORD, safe="") + "@relay.example/?" + urlencode(query))
    assert node["type"] == "hysteria2" and node["password"] == PASSWORD and node["port"] == 443
    assert node["ports"] == "443-8443,9000" and node["hop-interval"] == "15-30"
    assert node["obfs"] == "salamander" and node["obfs-password"] == "obfs-secret" and node["up"] == "30 Mbps"
    assert node["fingerprint"] == "ab" * 32 and node["alpn"] == ["h3"]


def test_tuic_v5_and_v4_authentication_and_quic_options():
    query = urlencode({"congestion_control": "bbr", "udp_relay_mode": "quic", "allow_insecure": "1", "disable_sni": "0", "alpn": "h3"})
    node = parse_node("tuic://" + UUID + ":" + quote(PASSWORD, safe="") + "@relay.example:10443?" + query)
    assert node["uuid"] == UUID and node["password"] == PASSWORD and "token" not in node
    assert node["congestion-controller"] == "bbr" and node["udp-relay-mode"] == "quic"
    assert node["skip-cert-verify"] is True and node["disable-sni"] is False
    v4 = parse_node("tuic://fixture-token@relay.example:10443")
    assert v4["token"] == "fixture-token" and "uuid" not in v4


@pytest.mark.parametrize("scheme,kind,port", [("http", "http", 80), ("https", "http", 443), ("socks5", "socks5", 1080), ("socks5h", "socks5", 1080)])
def test_existing_http_and_socks_proxy_forms_preserve_credentials(scheme, kind, port):
    node = parse_node(scheme + "://user:" + quote(PASSWORD, safe="") + "@localhost")
    assert node["type"] == kind and node["server"] == "localhost" and node["port"] == port
    assert node["username"] == "user" and node["password"] == PASSWORD
    assert bool(node.get("tls")) is (scheme == "https")


def test_yaml_extracts_only_nodes_and_preserves_supported_nested_options():
    config = f'''mixed-port: 7890
external-controller: 0.0.0.0:9090
secret: NOT-OUR-SECRET
tun: {{enable: true}}
proxy-providers:
  remote: {{type: http, url: "https://provider.example/?token=private"}}
rule-providers:
  remote: {{type: http, url: "https://rules.example/"}}
rules: [MATCH,DIRECT]
proxies:
  - name: 我的 Reality
    type: vless
    server: relay.example
    port: 443
    uuid: {UUID}
    tls: true
    sni: secure.example
    flow: xtls-rprx-vision
    reality-opts: {{public-key: {PUBLIC_KEY}, short-id: "12ab"}}
    smux:
      enabled: true
      protocol: h2mux
      max-connections: 4
      brutal-opts: {{enabled: true, up: 20, down: 50}}
'''
    nodes = parse_subscription(config.encode(), "application/yaml")
    assert len(nodes) == 1 and nodes[0]["servername"] == "secure.example" and "sni" not in nodes[0]
    assert nodes[0]["smux"]["brutal-opts"] == {"enabled": True, "up": 20, "down": 50}
    assert nodes[0]["reality-opts"] == {"public-key": PUBLIC_KEY, "short-id": "12ab"}
    assert not any(key in nodes[0] for key in ("tun", "proxy-providers", "rule-providers", "rules", "external-controller", "secret"))


def test_yaml_anchors_work_with_explicit_override_but_duplicate_keys_are_rejected():
    config = '''template: &base
  type: ss
  server: relay.example
  port: 443
  cipher: aes-128-gcm
  password: fixture-password
proxies:
  - <<: *base
    name: 节点一
    port: 8443
  - <<: *base
    name: 节点二
'''
    nodes = parse_subscription(config)
    assert [node["port"] for node in nodes] == [8443, 443]
    with pytest.raises(AppError):
        parse_subscription('proxies:\n- {name: duplicate, type: ss, server: relay.example, port: 443, port: 8443, cipher: aes-128-gcm, password: secret}')


@pytest.mark.parametrize("content", [
    '!!python/object/apply:os.system ["echo private-value"]',
    'proxies: [&loop {name: cycle, type: ss, cipher: aes-128-gcm, password: secret, server: relay.example, port: 443, smux: *loop}]',
    'proxy-providers: {remote: {type: http, url: "https://private.example/?token=private-value"}}',
    '<html>Sign in using private-value</html>',
])
def test_untrusted_subscription_graphs_and_provider_only_documents_are_safe_errors(content):
    with pytest.raises(AppError) as error:
        parse_subscription(content)
    assert "private-value" not in json.dumps(error.value.public()) and "private.example" not in str(error.value)


def test_local_file_references_and_chain_dependencies_are_not_imported():
    for extra in ({"certificate": "C:/private/client.crt", "private-key": "C:/private/client.key"},
                  {"dialer-proxy": "external-provider-chain"}, {"routing-mark": 42}, {"interface-name": "Ethernet"}):
        node = {"type": "trojan", "name": "label", "server": "relay.example", "port": 443, "password": PASSWORD, **extra}
        with pytest.raises(AppError) as error:
            validate_proxy(node)
        assert PASSWORD not in json.dumps(error.value.public()) and "C:/private" not in str(error.value)


def test_subscriptions_decode_plain_and_base64_uri_and_deduplicate_independently_of_name():
    first, renamed = ss(fragment="节点一"), ss(fragment="订阅更名")
    second = ss(password="other-password", fragment="节点一")
    text = "# comments\n" + first + "\n" + renamed + "\n" + second + "\n"
    direct = parse_subscription(text)
    encoded = parse_subscription(b64(text, urlsafe=False, padded=True).encode())
    assert direct == encoded and len(direct) == 2
    assert len({node["name"] for node in direct}) == 2 and len({node_id(node) for node in direct}) == 2
    assert {node_id(node) for node in parse_subscription(second + "\n" + first)} == {node_id(node) for node in direct}


def test_partial_subscription_reports_bad_rows_and_keeps_other_usable_nodes():
    text = ss() + "\nunsupported://private-credential@private.example:443\nnot-a-node"
    nodes, warnings = parse_subscription_with_warnings(text)
    assert len(nodes) == 1 and warnings == [{"index": 2, "code": "PROXY_NODE_UNSUPPORTED"}, {"index": 3, "code": "PROXY_NODE_INVALID"}]
    with pytest.raises(AppError) as error:
        parse_subscription(text)
    public = error.value.public()
    assert public["code"] == "PROXY_SUBSCRIPTION_PARTIAL" and public["details"]["valid_count"] == 1
    assert "private-credential" not in json.dumps(public) and PASSWORD not in json.dumps(public)
    with pytest.raises(AppError):
        parse_subscription_with_warnings("unsupported://private-credential@private.example:443")


def test_stable_id_ignores_display_name_but_covers_security_and_password():
    node = parse_node(ss())
    renamed = {**node, "name": "新的名字"}
    changed = {**node, "password": "changed-password"}
    assert node_id(node) == node_id(renamed) and node_id(node) != node_id(changed)
    exposed = public_node(node)
    assert exposed["name"] == node["name"] and exposed["id"] == node_id(node)
    assert set(exposed) == {"id", "name", "type"}
    assert not any(key in exposed for key in ("server", "port", "password", "uuid", "proxy", "config", "url"))
    assert PASSWORD not in json.dumps(exposed, ensure_ascii=False)


@pytest.mark.parametrize("link", [
    "vless://invalid-uuid@relay.example:443", "vless://" + UUID + "@relay.example:70000",
    "vless://" + UUID + "@relay.example:443?security=tls&security=none", "trojan://secret@relay.example:443/%ZZ",
    "ss://not-base64@relay.example:8388", "vmess://not-json", "http://user:secret@relay.example:8080/path?token=secret",
])
def test_bad_share_links_have_no_raw_input_in_errors(link):
    with pytest.raises(AppError) as error:
        parse_node(link)
    assert link not in str(error.value) and "relay.example" not in json.dumps(error.value.public()) and "secret" not in json.dumps(error.value.public())


def test_yaml_invalid_nested_values_are_application_errors_instead_of_internal_errors():
    node = parse_node("tuic://fixture-token@relay.example:10443")
    invalid = copy.deepcopy(node)
    invalid["udp-relay-mode"] = {"private-value": "secret"}
    with pytest.raises(AppError):
        validate_proxy(invalid)
    invalid = parse_node(ss())
    invalid.update(plugin={"private-value": "secret"}, **{"plugin-opts": {}})
    with pytest.raises(AppError):
        validate_proxy(invalid)


@pytest.mark.parametrize("kind,network", [("vmess", "mkcp"), ("vmess", "mekya"), ("vless", "xhttp")])
def test_unmapped_advanced_transports_are_reported_for_uri_and_yaml(kind, network):
    link = vmess(net=network, host="", path="") if kind == "vmess" else vless(type=network, security="tls")
    with pytest.raises(AppError) as error:
        parse_node(link)
    assert error.value.code == "PROXY_NODE_UNSUPPORTED"
    node = parse_node(vmess(net="tcp", host="", path="")) if kind == "vmess" else parse_node(vless(type="tcp", security="tls"))
    node.update(network=network, **{network + "-opts": {"unmapped-secret-option": PASSWORD}})
    with pytest.raises(AppError) as error:
        validate_proxy(node)
    assert error.value.code == "PROXY_NODE_UNSUPPORTED" and PASSWORD not in json.dumps(error.value.public())


@pytest.mark.parametrize("kind", ["vmess", "vless"])
def test_legacy_websocket_headers_are_normalized_to_consumed_mihomo_options(kind):
    modern = parse_node(vmess()) if kind == "vmess" else parse_node(vless(type="ws", security="tls", host="cdn.example", path="/socket"))
    legacy = copy.deepcopy(modern)
    headers = legacy["ws-opts"].pop("headers")
    legacy["ws-headers"] = headers
    normalized = validate_proxy(legacy)
    assert "ws-headers" not in normalized and normalized["ws-opts"]["headers"] == headers
    assert node_id(normalized) == node_id(modern)
    legacy["ws-opts"]["headers"] = {"host": "replaced.example"}
    with pytest.raises(AppError):
        validate_proxy(legacy)


@pytest.mark.parametrize("field,options,network", [
    ("reality-opts", {"public-key": PUBLIC_KEY, "short-id": "12ab", "spider-x": "/secret"}, "tcp"),
    ("ws-opts", {"path": "/socket", "unknown-secret-option": PASSWORD}, "ws"),
    ("grpc-opts", {"grpc-service-name": "fixture", "authority": "private.example"}, "grpc"),
    ("grpc-opts", {"grpc-service-name": "fixture", "mode": "multi"}, "grpc"),
    ("smux", {"enabled": True, "brutal-opts": {"enabled": True, "unknown-secret-option": PASSWORD}}, "tcp"),
])
def test_unsupported_nested_parameters_cannot_be_silently_ignored_by_the_core(field, options, network):
    node = parse_node(vless(type="tcp", security="tls"))
    node.update(network=network, **{field: options})
    with pytest.raises(AppError) as error:
        validate_proxy(node)
    assert error.value.code == "PROXY_NODE_UNSUPPORTED"
    assert PASSWORD not in json.dumps(error.value.public()) and "private.example" not in str(error.value)

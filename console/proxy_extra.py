"""JZ hotspot outbound catalog. API responses contain public display fields only."""
import concurrent.futures
import contextlib
import copy
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlencode
import uuid

sys.path.insert(0, str(Path(__file__).with_name("proxy_yaml.zip")))
from proxy_source import (SubscriptionError, _https_target, _physical_nodes, _public_endpoints,
                          _subscription_groups, _yaml_load, fetch_subscription)

ROOT = Path("/opt/jz07u-proxy")
CONFIG = ROOT / "config.yaml"
SOCKET = "/run/jz-mihomo.sock"
FIELD = "x-jz-profiles"
ENDPOINT = "/api/proxy-plus"
ALERT = re.compile(r"^(traffic\s*:|expire\s*:|剩余流量[：:]|套餐到期[：:]|距离下次重置|过期时间[：:])", re.I)
LOCK = threading.Lock()
JOB = {"state": "idle"}
RESULTS = {}
PROXY_DOMAINS = (
    "chatgpt.com", "openai.com", "oaistatic.com", "oaiusercontent.com",
    "google.com", "gstatic.com", "googleapis.com", "googleusercontent.com",
    "youtube.com", "youtu.be", "googlevideo.com", "ytimg.com", "telegram.org", "t.me",
)
PROBE_HOST = "www.cloudflare.com"
RULE_LIST = "jz-proxy-domains"


def parse_profile(item, config):
    if not isinstance(config, dict):
        raise SubscriptionError("订阅服务未返回 Clash 配置，已保留现有节点")
    raw = config.get("proxies") or []
    skip = {n["name"] for n in raw if isinstance(n, dict) and ALERT.match(str(n.get("name", "")))}
    nodes = _physical_nodes([n for n in raw if not isinstance(n, dict) or n.get("name") not in skip])
    names = {n["name"] for n in nodes}
    if "JZ-OUT" in names:
        raise ValueError("订阅节点名称与本机出口冲突")
    source = []
    for g in config.get("proxy-groups") or []:
        source.append(dict(g, proxies=[n for n in g.get("proxies", []) if n not in skip]))
    groups = _subscription_groups({"proxy-groups": source}, names, {"JZ-OUT"})
    return dict(item, nodes=nodes, groups=list(groups.values()))


def selection(profile, previous=None):
    names = [n["name"] for n in profile["nodes"]]
    return previous if previous in names else names[0]


def render(cfg):
    catalog = cfg[FIELD]
    profile = catalog["profiles"][catalog["active"]]
    node = profile["selected"]
    # Only the selected outbound stays resident. The original groups are kept in
    # the private catalog and expanded in the picker; tests load a temporary core.
    cfg["proxies"] = [next(n for n in profile["nodes"] if n["name"] == node)]
    cfg["proxy-groups"] = [{"name": "JZ-OUT", "type": "select", "proxies": [node]}]
    cfg["external-controller-unix"] = SOCKET
    cfg["mode"] = "rule"
    cfg["rule-providers"] = {RULE_LIST: {"type": "file", "behavior": "domain", "format": "mrs",
                                        "path": "./rules/gfw.mrs"}}
    cfg["rules"] = [f"DOMAIN,{PROBE_HOST},JZ-OUT", *(f"DOMAIN-SUFFIX,{host},JZ-OUT" for host in PROXY_DOMAINS),
                    "DOMAIN-SUFFIX,cn,DIRECT", f"RULE-SET,{RULE_LIST},JZ-OUT", "MATCH,DIRECT"]
    dns = cfg.setdefault("dns", {})
    proxy_dns = ["https://1.1.1.1/dns-query#JZ-OUT", "https://1.0.0.1/dns-query#JZ-OUT"]
    dns["nameserver"] = ["https://dns.alidns.com/dns-query", "https://doh.pub/dns-query"]
    dns["nameserver-policy"] = {PROBE_HOST: proxy_dns, **{f"+.{host}": proxy_dns for host in PROXY_DOMAINS},
                                 "+.cn": dns["nameserver"], f"rule-set:{RULE_LIST}": proxy_dns}
    return cfg


def write_cfg(path, obj):
    # ASCII surrogate pairs for emoji are not accepted by Mihomo's YAML reader.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    os.replace(tmp, path)


def ctl(sock, method, path, data=None, timeout=9):
    c = http.client.HTTPConnection("localhost", timeout=timeout)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock))
        c.sock = s
        try:
            c.request(method, path, None if data is None else json.dumps(data).encode(),
                      {"Content-Type": "application/json"})
            r = c.getresponse()
            body = r.read(512 * 1024)
            if not 200 <= r.status < 300:
                raise ValueError("代理内核返回 HTTP " + str(r.status))
            return json.loads(body) if body else {}
        finally:
            c.close()


def persist(old, new, activate=False):
    if not activate:
        write_cfg(CONFIG, new)
        return
    candidate = ROOT / "console-candidate.json"
    write_cfg(candidate, render(new))
    try:
        tested = subprocess.run([str(ROOT/"mihomo"), "-t", "-d", str(ROOT), "-f", str(candidate)],
                                timeout=12, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if tested.returncode:
            raise ValueError("节点配置未通过内核校验")
        try:
            ctl(SOCKET, "GET", "/configs", timeout=2)
        except (FileNotFoundError, ConnectionRefusedError):
            running = False
            with socket.socket() as check:
                if check.connect_ex(("127.0.0.1", 17890)) == 0:
                    raise ValueError("代理内核尚未加载节点控制接口")
        else:
            running = True
        os.replace(candidate, CONFIG)
        try:
            if running:
                ctl(SOCKET, "PUT", "/configs?force=true", {"path": str(CONFIG)})
                result = subprocess.run(["curl","-fsS","--noproxy","","--max-time","8","-x",
                                         "http://127.0.0.1:17890","https://www.cloudflare.com/cdn-cgi/trace"],
                                        capture_output=True)
                if result.returncode or b"\nloc=" not in result.stdout:
                    raise ValueError("新节点出网失败，已恢复原配置")
        except Exception:
            write_cfg(CONFIG, old)
            if running:
                ctl(SOCKET, "PUT", "/configs?force=true", {"path": str(CONFIG)})
            raise
    finally:
        candidate.unlink(missing_ok=True)


def seed():
    cfg = json.loads(CONFIG.read_text())
    if FIELD in cfg:
        print("profiles already installed")
        return
    data = json.load(sys.stdin)
    profiles = {}
    for item in data["profiles"]:
        profile = parse_profile({k: v for k, v in item.items() if k != "config"}, item["config"])
        profile["selected"] = selection(profile, cfg["proxies"][0]["name"])
        profiles[item["id"]] = profile
    active = data["active"]
    if profiles[active]["selected"] != cfg["proxies"][0]["name"]:
        raise ValueError("现用出口与 Mac 档案不一致，请先核对")
    cfg[FIELD] = {"profiles": profiles, "active": active, "previous": None}
    write_cfg(CONFIG, render(cfg))
    print("seeded",len(profiles),"profiles")


def get(path, query=None):
    if path != ENDPOINT:
        raise KeyError(path)
    cfg = json.loads(CONFIG.read_text())
    catalog = cfg.get(FIELD, {})
    listed = []
    for p in catalog.get("profiles", {}).values():
        row = {k: p.get(k) for k in ("id","name","quota","updated","quota_updated","selected")}
        row["nodes"] = [{"name": n["name"],"type": n["type"]} for n in p["nodes"]]
        row["groups"] = [{"name": g["name"],"type":g["type"],"proxies":g["proxies"]} for g in p["groups"]]
        listed.append(row)
    with LOCK:
        return {"profiles":listed,"active":catalog.get("active"),"previous":bool(catalog.get("previous")),
                "routing":"rule-direct" if cfg.get("mode") == "rule" and cfg.get("rules", [])[-1:] == ["MATCH,DIRECT"] else None,
                "job":dict(JOB),"results":copy.deepcopy(RESULTS)}


@contextlib.contextmanager
def test_core(nodes):
    with tempfile.TemporaryDirectory(prefix="jz-test-",dir="/run") as directory:
        folder = Path(directory)
        sock = folder / "controller"
        cfg = {"mode":"rule","ipv6":False,"log-level":"silent","proxies":nodes,
               "external-controller-unix":str(sock),"rules":["MATCH,REJECT"]}
        write_cfg(folder/"test.json",cfg)
        proc = subprocess.Popen([str(ROOT/"mihomo"),"-d",directory,"-f",str(folder/"test.json")],
                                env=dict(os.environ,GOMAXPROCS="1",GOMEMLIMIT="28MiB"),
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            for _ in range(80):
                if proc.poll() is not None:
                    raise ValueError("测速内核启动失败")
                if sock.is_socket():
                    break
                time.sleep(.05)
            else:
                raise ValueError("测速内核启动超时")
            yield sock
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def delay(sock, name, url):
    params = urlencode({"url":url,"timeout":5500,"expected":"200-299"})
    try:
        ms = ctl(sock,"GET","/proxies/"+quote(name,safe="")+"/delay?"+params).get("delay")
        return ms if type(ms) is int and ms > 0 else None
    except (ValueError,OSError,http.client.HTTPException):
        return None


def execute(body):
    old = json.loads(CONFIG.read_text())
    cfg = copy.deepcopy(old)
    catalog = cfg[FIELD]
    profiles = catalog["profiles"]
    action = body["action"]
    pid = body.get("profile",catalog["active"])
    if action == "rollback":
        if not catalog.get("previous"):
            raise ValueError("没有可回退的出口")
        pid, node = catalog["previous"]
    else:
        node = body.get("node")
    if action in ("import","update"):
        if action == "import":
            url, name = body["url"].strip(), body["name"].strip()
            if not 1 <= len(name) <= 80 or len(profiles) >= 24:
                raise ValueError("订阅名为空、过长或档案数已满")
            pid = uuid.uuid4().hex
        else:
            url, name = profiles[pid]["url"], profiles[pid]["name"]
        content, quota = fetch_subscription(url,include_quota=True)
        parsed, _ = _yaml_load(content,"订阅")
        p = parse_profile({"id":pid,"name":name,"url":url,"quota":quota or profiles.get(pid,{}).get("quota",{}),
                           "updated":int(time.time()), "quota_updated":int(time.time()) if quota else
                           profiles.get(pid,{}).get("quota_updated",profiles.get(pid,{}).get("updated"))},parsed)
        old_node = profiles.get(pid,{}).get("selected")
        if pid == catalog["active"] and old_node not in {n["name"] for n in p["nodes"]}:
            raise ValueError("新版订阅已移除当前节点，请先切换出口再刷新")
        p["selected"] = selection(p,old_node)
        profiles[pid] = p
        if catalog["active"] is None:
            catalog["active"] = pid
        persist(old,cfg,activate=pid==catalog["active"])
        with LOCK:
            RESULTS.pop(pid,None)
        return
    p = profiles[pid]
    if action in ("switch","rollback"):
        target = node or p["selected"]
        if target not in {n["name"] for n in p["nodes"]}:
            raise ValueError("所选节点已移除")
        current = [catalog["active"],profiles[catalog["active"]]["selected"]]
        if current == [pid,target]:
            return
        candidate = next(n for n in p["nodes"] if n["name"]==target)
        with test_core([candidate]) as sock:
            if delay(sock,target,"https://www.cloudflare.com/cdn-cgi/trace") is None:
                raise ValueError("所选节点未通过出网测试")
        catalog["previous"] = current
        catalog["active"] = pid
        p["selected"] = target
        persist(old,cfg,activate=True)
        return
    if action != "delay":
        raise ValueError("未知操作")
    url = body["target"].strip()
    host, port, _ = _https_target(url)
    _public_endpoints(host,port,time.monotonic()+6)
    nodes = [n for n in p["nodes"] if not node or n["name"]==node]
    if not nodes:
        raise ValueError("没有待测节点")
    with LOCK:
        JOB.update(done=0,total=len(nodes),profile=pid,target=url)
        cache = RESULTS.setdefault(pid,{})
        if cache.get("target") != url:
            cache.clear()
            cache.update(target=url,values={})
    with test_core(nodes) as sock, concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pending={pool.submit(delay,sock,n["name"],url):n["name"] for n in nodes}
        for f in concurrent.futures.as_completed(pending):
            with LOCK:
                cache["values"][pending[f]] = f.result()
                JOB["done"] += 1


def post(path,body):
    if path != ENDPOINT:
        raise KeyError(path)
    if body.get("action") not in ("switch","rollback","import","update","delay"):
        raise ValueError("无效操作")
    def work():
        try:
            execute(body)
        except SubscriptionError as e:
            message=str(e)
        except (KeyError,TypeError,AttributeError):
            message="订阅或节点参数无效"
        except ValueError as e:
            # URL or JSON library exceptions may contain credentials.
            message=str(e) if str(e).startswith(("没有","所选","测速","代理内核","订阅名","新版订阅","新节点","节点配置")) else "数据校验失败"
        except Exception:
            message="操作失败，请检查内核或连接"
        else:
            message=""
        with LOCK:
            JOB.update(state="error" if message else "done",message=message)
    with LOCK:
        if JOB.get("state") == "running":
            raise ValueError("已有节点操作正在进行")
        JOB.clear()
        JOB.update(state="running",action=body["action"])
        threading.Thread(target=work,daemon=True).start()
    return {"accepted":True}


if __name__=="__main__" and sys.argv[1:] == ["seed"]:
    seed()

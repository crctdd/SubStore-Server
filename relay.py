import base64
import csv
import hashlib
import http.server
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(os.environ.get('RELAY_STATE_DIR', '/var/lib/substore-relay'))
RUN = pathlib.Path('/run/substore-relay')
DATABASE = ROOT / 'bindings.json'
PAUSE_STATE = ROOT / 'paused.json'
HANDOVER = ROOT / '.preserve-containers-once'
ORIGIN = 'http://127.0.0.1:13001'
PUBLIC = os.environ['PUBLIC_IP']
IMAGE = 'ghcr.io/sagernet/sing-box@sha256:b9ae4fd0fc4fee5ee15d660ee6f7d9d1fa9865a18ce6012377e62e39482ce3fa'
# The stable image cannot decode whole-certificate SHA-256 pins.
PINNED_TLS_IMAGE = 'ghcr.io/sagernet/sing-box@sha256:00f7366aeef6bdb1186dd2dcd33d7bab6be12db03ca8800a500248b76f52f044'
LABEL = 'substore.managed-relay=1'
PORTS = range(int(os.environ.get('PORT_FIRST', 24443)), int(os.environ.get('PORT_LAST', 24542)) + 1)
CIPHER = 'chacha20-ietf-poly1305'
FORMATS = {'Surge','SurgeMac','Stash','Loon','QX','Shadowrocket','Clash','ClashMeta','sing-box','URI','V2Ray','Surfboard','Egern','JSON'}
lock = threading.RLock()
active = {}
pending_edits = {}
paused = set()
shares = {}
last_sync = 0.0
ready = False


class ClientError(Exception):
    pass


def api(path, payload=None, method=None):
    body = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(ORIGIN + path, data=body, method=method, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=4) as response:
            obj = json.load(response)
            return response.status, obj
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def data(path, payload=None):
    status, obj = api(path, payload)
    if status >= 400 or obj.get('status') != 'success':
        raise RuntimeError('Sub-Store API failed')
    return obj['data']


def docker(*args, timeout=12):
    return subprocess.run(['docker', *args], capture_output=True, timeout=timeout, text=True)


def stop_container(name):
    result = docker('rm', '-f', name, timeout=6)
    if result.returncode:
        state = docker('inspect', '-f', '{{.State.Running}}', name, timeout=4)
        if state.returncode == 0 or 'no such' not in state.stderr.lower():
            raise RuntimeError('Could not stop relay container')


def cleanup():
    listed = docker('ps', '-aq', '--filter', 'label=' + LABEL)
    if listed.returncode:
        raise RuntimeError('Could not enumerate relay containers')
    for name in listed.stdout.split():
        stop_container(name)


def save_state(path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as handle:
        json.dump(value, handle, separators=(',', ':'))
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def save_bindings():
    save_state(DATABASE, bindings)


def save_paused():
    save_state(PAUSE_STATE, sorted(paused))


def ident(kind, name, token):
    return hashlib.sha256(json.dumps([kind,name,token], separators=(',', ':')).encode()).hexdigest()


def enabled(row, now):
    exp = row.get('exp')
    return (row.get('mode') != 'count'
            and (exp is None or isinstance(exp, (int,float)) and exp > now * 1000))


def legacy_sources(kind, name, subs=None, cols=None):
    if kind not in ('sub','col'):
        raise ClientError('中转分享目前支持单条和组合订阅。')
    if subs is None:
        subs = {r.get('name'):r for r in data('/api/subs')}
    if kind == 'col':
        if cols is None:
            cols = {r.get('name'):r for r in data('/api/collections')}
        collection = cols.get(name)
        if not collection or not collection.get('subscriptions'):
            raise ClientError('组合订阅没有可用成员。')
        members = list(dict.fromkeys(collection['subscriptions']))
    else:
        members = [name]
    upstreams = []
    for member in members:
        row = subs.get(member)
        if not row or row.get('source') != 'local':
            raise ClientError('中转分享需要包含 Trojan 配置的本地订阅。')
        for index, line in enumerate(str(row.get('content') or '').splitlines()):
            if not re.search(r'=\s*trojan\s*,', line, re.I):
                continue
            label, text = line.split('=',1)
            fields = [p.strip() for p in next(csv.reader([text], skipinitialspace=True))]
            if len(fields) < 4 or fields[0].lower() != 'trojan':
                continue
            params = {k.strip():v.strip() for k,v in (p.split('=',1) for p in fields[3:] if '=' in p)}
            if not params.get('password'):
                continue
            host = fields[1]
            upstreams.append((json.dumps([member,index]), label.strip(), {
                'type':'trojan','server':host,'server_port':int(fields[2]),
                'password':params['password'],
                'tls':{'enabled':True,'server_name':params.get('sni') or host,
                       'insecure':params.get('skip-cert-verify','').lower()=='true'}
            }))
            break
        else:
            raise ClientError('所选订阅有成员缺少可用的 Trojan 上游。')
    return upstreams


# Only node protocols may become relay exits. Reject routing, local file
# references and unrecognized options from subscriptions.
PROTOCOLS = {'trojan', 'hysteria2', 'snell', 'vmess', 'anytls', 'shadowsocks', 'vless', 'tuic'}
NODE_FIELDS = {'type', 'server', 'server_port', 'password', 'uuid', 'psk', 'version',
               'mode', 'userkey', 'reuse', 'obfs_mode', 'obfs_host', 'obfs', 'tls',
               'transport', 'network', 'security', 'alter_id', 'method', 'flow',
               'up_mbps', 'down_mbps', 'packet_encoding', 'congestion_control',
               'udp_relay_mode', 'udp_over_stream', 'zero_rtt_handshake', 'heartbeat',
               'idle_session_check_interval', 'idle_session_timeout', 'min_idle_session'}
TLS_FIELDS = {'enabled', 'server_name', 'insecure', 'alpn', 'certificate_sha256',
              'certificate_public_key_sha256', 'utls', 'reality', 'disable_sni'}
TRANSPORT_FIELDS = {'type', 'path', 'headers', 'host', 'service_name', 'max_early_data',
                    'early_data_header_name', 'method', 'idle_timeout', 'ping_timeout'}


def checked_outbound(raw):
    if not isinstance(raw, dict) or raw.get('type') not in PROTOCOLS:
        raise ClientError('订阅包含不支持的中转协议。')
    node = {k:v for k,v in raw.items() if k != 'tag'}
    if not node.keys() <= NODE_FIELDS or not isinstance(node.get('server'), str) or not node['server']:
        raise ClientError('节点包含不支持的选项。')
    if type(node.get('server_port')) is not int or not 1 <= node['server_port'] <= 65535:
        raise ClientError('节点端口无效。')
    for field, allowed in [('tls', TLS_FIELDS), ('transport', TRANSPORT_FIELDS)]:
        if field in node and (not isinstance(node[field], dict) or not node[field].keys() <= allowed):
            raise ClientError('节点传输配置不受支持。')
    tls = node.get('tls', {})
    if tls.get('certificate_sha256'):
        tls['insecure'] = False
    if node['type'] == 'snell' and node.get('version') not in (4, 6):
        raise ClientError('仅支持 Snell v4 和 v6。')
    if node['type'] in ('trojan', 'hysteria2', 'anytls', 'tuic') and not node.get('tls', {}).get('enabled'):
        raise ClientError('该协议需要 TLS。')
    return node


def sources(kind, name):
    if kind not in ('sub', 'col'):
        raise ClientError('中转分享目前支持单条和组合订阅。')
    path = '/download/' + ('collection/' if kind == 'col' else '') + urllib.parse.quote(name, safe='')
    with urllib.request.urlopen(ORIGIN + path + '?target=sing-box', timeout=20) as response:
        result = json.load(response)
    rows = result.get('outbounds') if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows or result.get('endpoints'):
        raise ClientError('没有可用的中转节点，或订阅包含不支持的端点。')
    upstreams = []
    seen = set()
    for raw in rows:
        node = checked_outbound(raw)
        identity = hashlib.sha256(json.dumps(node, sort_keys=True).encode()).hexdigest()
        if identity not in seen:
            seen.add(identity)
            upstreams.append((identity, f"{node['type']} {len(upstreams)+1}", node))
    return upstreams


def selected_sources(key, row):
    binding = bindings.get(key)
    if binding and not binding.get('multi'):
        # Existing shares retain their single Trojan per member and their credentials.
        return legacy_sources(row['type'], row['name'])
    nodes = sources(row['type'], row['name'])
    if not binding:
        return nodes
    # Do not expand a previously issued share when a subscription gains new nodes.
    by_id = {item[0]: item for item in nodes}
    if not binding['channels'].keys() <= by_id.keys():
        stop(key)
        raise ClientError('原分享节点已变更，请重新创建分享。')
    return [by_id[node_id] for node_id in binding['channels']]


def reserve(key, upstreams):
    binding = bindings.setdefault(key, {'channels':{}, 'seen':time.time(), 'multi':True})
    binding['seen'] = time.time()
    channels = binding['channels']
    used = {ch['port'] for b in bindings.values() for ch in b['channels'].values()}
    required = {item[0] for item in upstreams}.difference(channels)
    if len(required) > len(set(PORTS).difference(used)):
        if not channels:
            bindings.pop(key, None)
        raise ClientError('中转端口不足。')
    wanted = {}
    for upstream_id, label, outbound in upstreams:
        channel = channels.get(upstream_id)
        if channel is None:
            port = next((p for p in PORTS if p not in used), None)
            if port is None:
                raise ClientError('中转端口已满。')
            channel = {'port':port,'password':secrets.token_urlsafe(27)}
            channels[upstream_id] = channel
            used.add(port)
        wanted[upstream_id] = (label,channel,outbound)
    return wanted


def stop(key):
    row = active.get(key)
    if row is not None:
        stop_container(row['container'])
        (RUN / (key + '.json')).unlink(missing_ok=True)
        active.pop(key)


def start(key, upstreams):
    channels = reserve(key, upstreams)
    spec = {'log':{'level':'error'},'inbounds':[],'outbounds':[],
            'route':{'rules':[
                {'ip_is_private':True,'action':'reject'},
                {'domain_suffix':['localhost','local','ts.net'],'action':'reject'}
            ]}}
    node_lines = []
    ports = []
    for i,(label,ch,outbound) in enumerate(channels.values()):
        inbound = 'entry-' + str(i)
        exit_tag = 'upstream-' + str(i)
        port = ch['port']
        password = ch['password']
        for protocol in ('tcp', 'udp'):
            ports.extend(['-p',f'{PUBLIC}:{port}:{port}/{protocol}'])
        spec['inbounds'].append({'type':'shadowsocks','tag':inbound,'listen':'0.0.0.0','listen_port':port,'method':CIPHER,'password':password})
        spec['outbounds'].append({**outbound,'tag':exit_tag})
        spec['route']['rules'].append({'inbound':[inbound],'action':'route','outbound':exit_tag})
        encoded = base64.urlsafe_b64encode(f'{CIPHER}:{password}'.encode()).decode().rstrip('=')
        node_lines.append(f'ss://{encoded}@{PUBLIC}:{port}?udp=1#{urllib.parse.quote(label+" Relay",safe="")}')
    spec['route']['rules'].append({'action':'reject'})
    encoded_config = json.dumps(spec,sort_keys=True)
    digest = hashlib.sha256(encoded_config.encode()).hexdigest()
    if key in active and active[key]['digest'] == digest:
        active[key]['nodes'] = '\n'.join(node_lines)
        return
    stop(key)
    save_bindings()
    path = RUN / (key + '.json')
    path.write_text(encoded_config)
    container = 'substore-relay-' + key[:24]
    image = PINNED_TLS_IMAGE if any(o.get('tls', {}).get('certificate_sha256')
                                    for o in spec['outbounds']) else IMAGE
    try:
        result = docker('run','-d','--rm','--name',container,'--label',LABEL,'--cap-drop','ALL',
                        '--security-opt','no-new-privileges','--read-only','--memory','128m',
                        '--log-opt','max-size=1m','--log-opt','max-file=2',
                        '-v',f'{path}:/relay.json:ro',*ports,image,'run','-c','/relay.json',
                        timeout=max(12, 3 * len(channels)))
        if result.returncode:
            raise RuntimeError('Could not start relay')
        time.sleep(0.5)
        if docker('inspect','-f','{{.State.Running}}',container,timeout=4).stdout.strip() != 'true':
            raise RuntimeError('Relay did not stay running')
    except (OSError, RuntimeError, subprocess.SubprocessError):
        stop_container(container)
        path.unlink(missing_ok=True)
        raise
    active[key] = {'container':container,'digest':digest,'nodes':'\n'.join(node_lines)}


def reconcile():
    global shares, last_sync, ready
    now = time.time()
    token_rows = data('/api/tokens')
    parsed = {ident(row['type'],row['name'],row['token']):row for row in token_rows}
    candidates = {key:row for key,row in parsed.items() if key not in paused and enabled(row,now)}
    for key in list(active):
        if key not in candidates:
            stop(key)
    for key, deadline in list(pending_edits.items()):
        if key in parsed or deadline <= now:
            pending_edits.pop(key)
    removed_pauses = paused.difference(parsed, pending_edits)
    if removed_pauses:
        paused.difference_update(removed_pauses)
        save_paused()
    unbound = set(bindings).difference(parsed, pending_edits, active)
    if unbound:
        for key in unbound:
            bindings.pop(key)
        save_bindings()
        print(f'Released {len(unbound)} deleted share binding(s)', flush=True)
    if not ready:
        for key in set(bindings).intersection(candidates).difference(active):
            try:
                ensure(key,candidates[key])
            except (OSError,ValueError,RuntimeError,ClientError,subprocess.SubprocessError):
                print('Saved relay will be restored on next authorized download',file=sys.stderr)
    shares = parsed
    last_sync = time.monotonic()
    ready = True


def ensure(key, row, upstreams=None):
    if upstreams is None:
        upstreams = selected_sources(key, row)
    if key in paused or not enabled(row,time.time()):
        stop(key)
        return None
    if key in active and docker('inspect','-f','{{.State.Running}}',active[key]['container'],timeout=4).stdout.strip() != 'true':
        stop(key)
    start(key,upstreams)
    return active.get(key)


def sync_loop():
    while True:
        with lock:
            try:
                reconcile()
            except Exception:
                for key,row in list(shares.items()):
                    if not enabled(row,time.time()) or time.monotonic()-last_sync>5:
                        try:
                            stop(key)
                        except Exception:
                            print('relay cutoff retry pending', file=sys.stderr)
        time.sleep(0.35)


def target_format(query, path_target, user_agent):
    target = path_target or query.get('target',[''])[0]
    if not target:
        ua = user_agent.lower()
        for needle,value in [('surge mac','SurgeMac'),('surge','Surge'),('stash','Stash'),('loon','Loon'),('quantumult','QX'),('shadowrocket','Shadowrocket'),('mihomo','ClashMeta'),('clash','ClashMeta'),('sing-box','sing-box'),('egern','Egern')]:
            if needle in ua:
                return value
        return 'URI'
    if target not in FORMATS:
        raise ClientError('不支持所选的订阅格式。')
    return target


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 48

    def get_request(self):
        sock,address = super().get_request()
        sock.settimeout(10)
        return sock,address


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def reply(self,status,body=b'',content_type='text/plain; charset=utf-8'):
        self.send_response(status)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        if self.command != 'HEAD' and body:
            self.wfile.write(body)

    def json_reply(self,status,body):
        self.reply(status,json.dumps(body,ensure_ascii=False).encode(),'application/json; charset=utf-8')

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path == '/api/tokens':
            try:
                status,obj = api(self.path)
                if status < 400 and obj.get('status') == 'success':
                    with lock:
                        for row in obj['data']:
                            if row.get('type') not in ('sub','col') or row.get('mode') == 'count':
                                continue
                            key = ident(row['type'],row['name'],row['token'])
                            row['relayPaused'] = key in paused
                self.json_reply(status,obj)
            except (OSError,ValueError,RuntimeError):
                self.reply(503)
            return
        self.download()

    def do_HEAD(self):
        self.download()

    def download(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == '/health':
            self.reply(200 if ready else 503)
            return
        path = url.path.split('/')
        try:
            q = urllib.parse.parse_qs(url.query,max_num_fields=20)
        except ValueError:
            self.reply(400)
            return
        if len(path) not in (4,5) or path[1]!='share' or path[2] not in ('sub','col') or len(q.get('token',[])) != 1:
            self.reply(404)
            return
        name = urllib.parse.unquote(path[3])
        key = ident(path[2],name,q['token'][0])
        try:
            with lock:
                # Every download must be authorized by the current token list.
                # Never serve a cached grant when the origin is unavailable.
                reconcile()
                row = shares.get(key)
                if row is None or key in paused or not enabled(row,time.time()):
                    self.reply(404)
                    return
                target = target_format(q,path[4] if len(path)==5 else '',self.headers.get('User-Agent',''))
                relay = ensure(key,row)
                if relay is None:
                    self.reply(404)
                    return
                out = data('/api/proxy/parse',{'data':relay['nodes'],'client':target})['par_res']
                if not enabled(row,time.time()):
                    stop(key)
                    self.reply(404)
                    return
            if not isinstance(out,str) or not out.strip():
                raise RuntimeError('Empty converted subscription')
            self.reply(200,out.encode())
        except ClientError as error:
            self.reply(422,str(error).encode())
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            self.reply(503,b'Relay temporarily unavailable')

    def do_DELETE(self):
        url = urllib.parse.urlsplit(self.path)
        match = re.fullmatch(r'/api/token/([^/]+)', url.path)
        try:
            query = urllib.parse.parse_qs(url.query, max_num_fields=6)
            if not match or any(len(query.get(k, []))!=1 for k in ('type','name')):
                self.reply(400)
                return
            kind,name = query['type'][0],query['name'][0]
            token = urllib.parse.unquote(match[1])
            key = ident(kind,name,token)
            mode = query.get('mode',[''])[0]
            if mode not in ('','permanent','archive'):
                self.reply(400)
                return
            with lock:
                status,obj = api(self.path,method='DELETE')
                if status < 400 and obj.get('status')=='success':
                    if mode:
                        pending_edits.pop(key,None)
                    elif key in bindings or key in paused:
                        pending_edits[key] = time.time() + 45
                    stop(key)
                    if mode:
                        # A permanent removal must invalidate the credential
                        # even if the next token-list request fails.
                        shares.pop(key, None)
                        if key in bindings:
                            bindings.pop(key)
                            save_bindings()
                        if key in paused:
                            paused.remove(key)
                            save_paused()
                    reconcile()
            self.json_reply(status,obj)
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            self.reply(503)

    def set_pause(self, body):
        kind,name,token = (body[k] for k in ('type','name','token'))
        requested = body['paused']
        if not isinstance(requested,bool) or not all(isinstance(v,str) and v for v in (kind,name,token)):
            self.reply(400)
            return
        key = ident(kind,name,token)
        with lock:
            reconcile()
            row = shares.get(key)
            if row is None:
                self.reply(404)
                return
            if not enabled(row,time.time()):
                self.json_reply(409,{'status':'failed','error':{'message':'分享已到期，请先续期。'}})
                return
            if requested:
                paused.add(key)
                save_paused()
                stop(key)
            elif key in paused:
                paused.remove(key)
                try:
                    if ensure(key,row) is None:
                        raise RuntimeError('Share expired during resume')
                    save_paused()
                except Exception:
                    paused.add(key)
                    stop(key)
                    raise
        self.json_reply(200,{'status':'success','data':{'relayPaused':requested}})

    def do_POST(self):
        if self.path not in ('/api/token','/api/token/pause'):
            self.reply(404)
            return
        try:
            length = int(self.headers.get('Content-Length','0'))
            if not 0 < length <= 65536:
                self.reply(400)
                return
            body = json.loads(self.rfile.read(length))
            if self.path == '/api/token/pause':
                self.set_pause(body)
                return
            payload = body['payload']
            options = body.get('options') or {}
            if options.get('mode') == 'count' or options.get('count') is not None:
                raise ClientError('中转分享目前支持时间到期，请选择有效时长或指定到期时间。')
            if any('age' in k.lower() and val for k,val in payload.items()):
                raise ClientError('中转分享目前不支持 AGE 加密输出。')
            kind, name = payload['type'],payload['name']
            with lock:
                requested = payload.get('token')
                existing = ident(kind, name, requested) if requested else None
                upstreams = sources(kind, name) if existing not in bindings else None
                status,obj = api('/api/token',body)
                if status < 400 and obj.get('status') == 'success':
                    created_token = obj['data']['token']
                    key = ident(kind,name,created_token)
                    try:
                        reconcile()
                        row = shares.get(key)
                        if row is None:
                            raise RuntimeError('New share not available')
                        if key not in paused and enabled(row,time.time()):
                            ensure(key,row,upstreams)
                            if not enabled(row,time.time()):
                                stop(key)
                    except Exception:
                        stop(key)
                        bindings.pop(key, None)
                        save_bindings()
                        query = urllib.parse.urlencode({'type':kind,'name':name,'mode':'permanent'})
                        req = urllib.request.Request(ORIGIN+'/api/token/'+urllib.parse.quote(created_token,safe='')+'?'+query,method='DELETE')
                        with urllib.request.urlopen(req,timeout=4) as response:
                            if json.load(response).get('status')!='success':
                                raise RuntimeError('Could not roll back new share')
                        raise
            self.json_reply(status,obj)
        except ClientError as error:
            self.json_reply(422,{'status':'failed','error':{'message':str(error)}})
        except (KeyError,TypeError,ValueError):
            self.reply(400)
        except (OSError,RuntimeError,subprocess.SubprocessError):
            self.reply(503)


def handover_requested():
    return HANDOVER.exists() and time.time() - HANDOVER.stat().st_mtime < 45


def adopt_live_relays():
    listed = docker('ps', '--filter','label='+LABEL,'--format','{{.Names}}')
    if listed.returncode:
        raise RuntimeError('Could not inspect live relay containers')
    keys = {'substore-relay-'+key[:24]:key for key in bindings}
    for container in listed.stdout.split():
        key = keys.get(container)
        if key is None:
            raise RuntimeError('Unrecognized relay during handover')
        config = (RUN/(key+'.json')).read_bytes()
        active[key] = {'container':container,
                       'digest':hashlib.sha256(config).hexdigest(),'nodes':''}
    print(f'Adopted {len(active)} existing relay container(s)', flush=True)


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[1:] == ['cleanup']:
        if not handover_requested():
            cleanup()
        raise SystemExit(0)
    RUN.mkdir(exist_ok=True,mode=0o700)
    bindings = json.loads(DATABASE.read_text()) if DATABASE.exists() else {}
    paused = set(json.loads(PAUSE_STATE.read_text())) if PAUSE_STATE.exists() else set()
    if handover_requested():
        adopt_live_relays()
        reconcile()
        HANDOVER.unlink()
    else:
        cleanup()
    threading.Thread(target=sync_loop,daemon=True).start()
    Server(('127.0.0.1',13004),Handler).serve_forever()

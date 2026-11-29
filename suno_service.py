import json
import math
import unicodedata
import re
import base64
import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit
import requests
import streamlit as st

BASE = 'https://studio-api-prod.suno.com/api/v2/external/oauth'
CALLBACK = 'https://jjangbiwon-music-video.streamlit.app/'
RESOURCE = 'https://api.suno.com/mcp'
SCOPE = 'api:v0 library:read profile:read library:write credits:spend offline_access download'
KNOWN_SCOPES = {'api:v0','credits:spend','download','library:read','library:search','library:write','offline_access','profile:read','read_profile','read_music','generate_music','create:generate','create:read','create:search','create:playback','profile:write','create:upload','catalog:read','catalog:sync','catalog:link','studio:write','telemetry:write','session:create'}
KNOWN_ERRORS = {'invalid_token','insufficient_scope','invalid_request','unauthorized','access_denied','invalid_client','invalid_grant','invalid_scope','authentication_required','forbidden','unauthorized_client'}

def safe_scopes(value):
    if not isinstance(value, str):
        return '미제공'
    parts = value.split()
    known = [part for part in parts if part in KNOWN_SCOPES]
    return ', '.join(known) + (' (기타 권한 생략)' if len(known) != len(parts) else '') if parts else '미제공'

def auth_diagnostic(response):
    header = response.headers.get('WWW-Authenticate', '')
    st.write('인증 응답 헤더 존재:', '있음' if header else '없음')
    if header:
        st.write('Bearer 인증 요구:', '있음' if re.search(r'\bBearer\b', header, re.I) else '없음')
        for field in ('error', 'scope'):
            match = re.search(r'(?:^|[ ,])'+field+r'\s*=\s*(?:"([^"]*)"|([^,\s]+))', header, re.I)
            value = (match.group(1) or match.group(2) or '') if match else ''
            if field == 'error':
                st.write('서버 인증 오류 코드:', value if value in KNOWN_ERRORS else ('기타 코드 (보안상 생략)' if value else '미제공'))
            else:
                st.write('서버 요구 권한:', safe_scopes(value))
    # Never display raw headers, token, error descriptions or body.
    st.caption('원본 인증 헤더와 토큰은 표시하지 않습니다.')


@st.cache_resource
def pending_store():
    return {}, threading.Lock()

class TokenRejected(ValueError):
    pass

def remember_token(data, client_id, previous_refresh=None):
    token = data.get('access_token')
    if not isinstance(token, str) or not token:
        raise ValueError('Missing access token')
    if str(data.get('token_type', 'Bearer')).lower() != 'bearer':
        raise ValueError('Unsupported token type')
    lifetime = data.get('expires_in')
    valid_lifetime = type(lifetime) in (int, float) and 0 < lifetime <= 31536000
    st.session_state['suno_access_token'] = token
    st.session_state['suno_token_client'] = client_id
    st.session_state['suno_token_lifetime'] = lifetime if valid_lifetime else None
    st.session_state['suno_expires_at'] = time.monotonic() + lifetime if valid_lifetime else None
    refresh = data.get('refresh_token') or previous_refresh
    st.session_state['suno_refresh_token'] = refresh if isinstance(refresh, str) and refresh else None
    if 'scope' in data:
        st.session_state['suno_granted_scope'] = safe_scopes(data['scope'])
    st.session_state['suno_requested_scope'] = SCOPE
    st.session_state['suno_auth_ok'] = True

def clear_auth():
    for key in ('suno_access_token','suno_refresh_token','suno_token_client','suno_expires_at','suno_auth_ok','suno_granted_scope','suno_requested_scope','suno_token_lifetime','usage_result','tool_list_result','preview_results','selected_clip','login_url_scope_v7_generation','refresh_status','download_result','download_clip','generation_result','generation_attempt','batch_ids','library_result','alignment_result','alignment_clip','alignment_checked_at','confirmed_srt','confirmed_srt_clip'):
        st.session_state.pop(key, None)

def refresh_access():
    refresh = st.session_state.get('suno_refresh_token')
    client = st.session_state.get('suno_token_client')
    if not refresh or not client:
        st.warning('갱신 토큰이 없습니다. 수노에 다시 로그인하세요.')
        raise ValueError('Refresh unavailable')
    try:
        r = requests.post(BASE+'/token/', data={'grant_type':'refresh_token','client_id':client,'refresh_token':refresh,'resource':RESOURCE}, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
        pass
        if r.status_code != 200:
            raise ValueError('Refresh rejected')
        remember_token(r.json(), client, previous_refresh=refresh)
        st.session_state['refresh_status'] = '자동 갱신 성공'
        pass
        return st.session_state['suno_access_token']
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        st.session_state['refresh_status'] = '갱신 실패 — 다시 로그인 필요'
        st.warning('갱신 실패. 인증 정보 지우기 / 다시 로그인을 이용하세요.')
        raise ValueError('Refresh failed') from None

def current_token():
    expiry = st.session_state.get('suno_expires_at')
    if expiry is not None and expiry-time.monotonic() <= 60:
        return refresh_access()
    return st.session_state['suno_access_token']

def list_mcp_tools(token=None, usage=False, tool_name=None, arguments=None):
    # Creation is explicit and never automatically retried. Downloads never confirm credit spending.
    if tool_name not in (None, 'audio-retrieve', 'audio-download', 'library-list', 'audio-create', 'audio-lyrics-alignment', 'audio-wait') or (tool_name == 'audio-download' and type((arguments or {}).get('confirm')) is not bool):
        raise ValueError('Read-only build')
    try:
        return _list_mcp_tools(current_token(), usage, tool_name, arguments)
    except TokenRejected:
        if tool_name == 'audio-create':
            raise
        return _list_mcp_tools(refresh_access(), usage, tool_name, arguments)

def _list_mcp_tools(token, usage=False, tool_name=None, arguments=None):
    headers = {'Authorization': 'Bearer '+token, 'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
    def rpc(method, params=None, request_id=None):
        payload = {'jsonrpc':'2.0','method':method}
        if params is not None:
            payload['params'] = params
        if request_id is not None:
            payload['id'] = request_id
        with requests.post(RESOURCE, json=payload, headers=headers, timeout=(8,65), allow_redirects=False, stream=True) as r:
            pass
            if r.status_code not in (200, 202, 204):
                if r.status_code in (401, 403):
                    pass
                if r.status_code == 401:
                    raise TokenRejected('HTTP 401')
                raise ValueError(f'HTTP {r.status_code}')
            if method == 'initialize' and r.headers.get('Mcp-Session-Id'):
                headers['Mcp-Session-Id'] = r.headers['Mcp-Session-Id']
            if request_id is None:
                return {}
            if 'text/event-stream' in r.headers.get('Content-Type','').lower():
                chunks = []
                started = time.monotonic()
                for line in r.iter_lines(chunk_size=1024):
                    if time.monotonic()-started > 45:
                        raise ValueError('SSE timeout')
                    if line.startswith(b'data:'):
                        chunks.append(line[5:].lstrip())
                    elif not line and chunks:
                        msg = json.loads(b'\n'.join(chunks))
                        chunks = []
                        if isinstance(msg,dict) and msg.get('id') == request_id:
                            break
                else:
                    raise ValueError('SSE response missing')
            else:
                msg = r.json()
            if not isinstance(msg,dict) or msg.get('id') != request_id or 'result' not in msg:
                if isinstance(msg,dict) and isinstance(msg.get('error'),dict):
                    pass
                raise ValueError('RPC response invalid')
            return msg['result']
    init = rpc('initialize', {'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'Music Video Maker MCP Test','version':'1.0'}}, 1)
    version = init.get('protocolVersion')
    if version not in ('2024-11-05','2025-03-26','2025-06-18','2025-11-25'):
        raise ValueError('Unsupported protocol version')
    headers['MCP-Protocol-Version'] = version
    pass
    rpc('notifications/initialized')
    if tool_name is not None:
        return rpc('tools/call', {'name':tool_name,'arguments':arguments or {}}, 2)
    if usage:
        return rpc('tools/call', {'name':'account-usage','arguments':{}}, 2)
    tools = []
    cursor = None
    seen = set()
    for i in range(10):
        result = rpc('tools/list', {'cursor':cursor} if cursor else {}, i+2)
        tools.extend(result.get('tools', []))
        cursor = result.get('nextCursor')
        if not cursor:
            return tools
        if cursor in seen:
            break
        seen.add(cursor)
    raise ValueError('Pagination limit')

def safe_usage(value):
    if isinstance(value, dict):
        return {k:safe_usage(v) for k,v in value.items() if not any(x in k.lower() for x in ('token','secret','password','email','authorization','cookie','user_id','account_id','client_id','url'))}
    if isinstance(value,list):
        return [safe_usage(v) for v in value]
    return value

# Existing test clips can be recovered after a Streamlit restart without creating music.
# IDs are obtained from the generation response or authenticated library.
def unpack_result(result):
    data = result.get('structuredContent')
    if data is not None:
        return data
    items = []
    for part in result.get('content', []):
        if part.get('type') == 'text':
            try:
                items.append(json.loads(part.get('text', '')))
            except (ValueError, TypeError):
                pass
    return items

def find_values(value, key):
    if isinstance(value, dict):
        if key in value:
            yield value[key]
        for child in value.values():
            yield from find_values(child, key)
    elif isinstance(value, list):
        for child in value:
            yield from find_values(child, key)

def valid_clip_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', value))

def safe_media_url(value):
    if not isinstance(value, str):
        return False
    try:
        p = urlsplit(value)
        host = p.hostname or ''
        return p.scheme == 'https' and not p.username and not p.password and (host == 'suno.com' or host.endswith('.suno.com') or host == 'suno.ai' or host.endswith('.suno.ai'))
    except ValueError:
        return False


def alignment_payload(data):
    # MCP may return JSON in content or structuredContent, sometimes wrapped.
    if isinstance(data, dict):
        if 'words' in data and isinstance(data['words'], list):
            return data
        if data.get('status') in ('processing', 'unavailable', 'complete'):
            return data
        for value in data.values():
            found = alignment_payload(value)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = alignment_payload(value)
            if found is not None:
                return found
    return None

def alignment_rows(words):
    # Only explicit second-based time fields; no invented or guessed timings.
    rows = []
    for item in words:
        if not isinstance(item, dict):
            continue
        text = next((item[k] for k in ('word','text','token') if isinstance(item.get(k),str)), '')
        start = next((item[k] for k in ('start','start_s','start_time','start_seconds','start_time_s','startS','startTime') if type(item.get(k)) in (int,float)), None)
        end = next((item[k] for k in ('end','end_s','end_time','end_seconds','end_time_s','endS','endTime') if type(item.get(k)) in (int,float)), None)
        if not text.strip() or start is None or end is None or not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start or end > 86400:
            continue
        rows.append({'word':text.strip(), 'start':float(start), 'end':float(end), 'estimated':item.get('success') is False})
    return sorted(rows,key=lambda x:x['start'])

def srt_timestamp(seconds):
    ms = round(seconds * 1000)
    return f'{ms//3600000:02d}:{ms//60000%60:02d}:{ms//1000%60:02d},{ms%1000:03d}'

def normalized_lyric(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def lyric_lines(lyrics):
    if not isinstance(lyrics, str):
        return []
    return [line for raw in lyrics.splitlines()
            if normalized_lyric(line := re.sub(r'\[[^\]\n]*\]', '', raw).strip())]


def lyric_line_cues(rows, lyrics):
    # Match the original lines to the timed syllables, tolerating extra sung
    # material and small internal text differences. Never invent timestamps.
    from difflib import SequenceMatcher
    lines = lyric_lines(lyrics)
    if not lines:
        return [], '원본 가사를 찾지 못했습니다.'
    chars, owners = [], []
    in_tag = False
    for row in rows:
        kept = []
        for ch in row['word']:
            if ch == '[':
                in_tag = True
            elif ch == ']':
                in_tag = False
            elif not in_tag:
                kept.append(ch)
        token = normalized_lyric(''.join(kept))
        chars.extend(token)
        owners.extend([row] * len(token))
    actual = ''.join(chars)
    expected = ''.join(normalized_lyric(line) for line in lines)
    mapping = {}
    for block in SequenceMatcher(None, expected, actual, autojunk=False).get_matching_blocks():
        for k in range(block.size):
            mapping[block.a+k] = block.b+k
    cues, pos, skipped, approximate = [], 0, 0, 0
    for line in lines:
        n = len(normalized_lyric(line))
        indexes = [mapping[i] for i in range(pos,pos+n) if i in mapping]
        pos += n
        if not indexes or len(indexes)/n < .85 or indexes[-1]-indexes[0]+1 > max(n+3, n*1.3):
            skipped += 1
            continue
        group = [owners[i] for i in indexes]
        start, end = group[0]['start'], max(x['end'] for x in group)
        if cues and start <= cues[-1]['start']:
            skipped += 1
            continue
        if len(indexes) != n or indexes[-1]-indexes[0]+1 != n or any(x['estimated'] for x in group):
            approximate += 1
        cues.append({'text':line, 'start':start, 'end':end})
    valid = []
    for i, cue in enumerate(cues):
        if i+1 < len(cues):
            cue['end'] = min(cue['end'], cues[i+1]['start'])
        if round(cue['end']*1000) > round(cue['start']*1000):
            valid.append(cue)
        else:
            skipped += 1
    if not valid or len(valid)/len(lines) < .8:
        return [], '가사와 시간 정보의 일치율이 낮아 자막을 확정할 수 없습니다.'
    notes = []
    if skipped:
        notes.append(f'시간을 확인하지 못한 {skipped}문장은 자막에서 제외됩니다.')
    if approximate:
        notes.append(f'{approximate}문장은 일부 음절이 달라 실제 영상에서 싱크 확인이 필요합니다.')
    if len(mapping) != len(actual) and not notes:
        notes.append('원본 가사에 없는 추가 음절은 자막에 넣지 않았습니다.')
    return valid, ' '.join(notes) or None


def show_lyric_preview(lines):
    from html import escape
    if lines:
        html = '<div style="background:white;color:#222;padding:12px;border:1px solid #C7A9E2;border-radius:8px;line-height:1.8;overflow-wrap:anywhere;max-height:320px;overflow-y:auto">' + '<br>'.join(escape(line) for line in lines) + '</div>'
        st.markdown(html, unsafe_allow_html=True)

def make_srt(cues):
    return '\n\n'.join(f"{i}\n{srt_timestamp(c['start'])} --> {srt_timestamp(c['end'])}\n{c['text']}" for i,c in enumerate(cues,1)) + ('\n' if cues else '')


@st.cache_resource
def main_client_registry():
    return {}, threading.Lock()

def main_client():
    configured = str(st.secrets.get('SUNO_MAIN_CLIENT_ID', '')).strip()
    if configured:
        return configured
    cache, lock = main_client_registry()
    with lock:
        if not cache.get('id'):
            r = requests.post(BASE+'/register/', json={'client_name':'AI Music Video Maker','redirect_uris':[CALLBACK],'grant_types':['authorization_code','refresh_token'],'response_types':['code'],'token_endpoint_auth_method':'none'}, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
            r.raise_for_status()
            data = r.json()
            if not data.get('client_id') or data.get('client_secret'):
                raise ValueError('클라이언트 등록 실패')
            cache['id'] = data['client_id']
        return cache['id']

def pending_item():
    state = st.query_params.get('state','')
    if not state or not st.query_params.get('code',''):
        return None
    pending, lock = pending_store()
    with lock:
        item = pending.get(state)
        return dict(item) if item and item['expires'] > time.monotonic() else None

def finish_login(role, grant_token=None):
    if 'code' not in st.query_params and 'error' not in st.query_params:
        return
    pending, lock = pending_store()
    state = st.query_params.get('state','')
    code = st.query_params.get('code','')
    error = st.query_params.get('error','')
    issuer = st.query_params.get('iss',BASE)
    with lock:
        item = pending.pop(state,None)
    st.query_params.clear()
    if not item or item['expires'] <= time.monotonic() or item['role'] != role or item.get('grant_token') != grant_token or issuer != BASE or error or not code:
        raise ValueError('수노 연결이 취소되었거나 만료되었습니다. 다시 연결해 주세요.')
    r = requests.post(BASE+'/token/',data={'grant_type':'authorization_code','client_id':item['client_id'],'code':code,'code_verifier':item['verifier'],'redirect_uri':CALLBACK,'resource':RESOURCE},headers={'Accept':'application/json'},timeout=(8,20),allow_redirects=False)
    r.raise_for_status()
    remember_token(r.json(),item['client_id'])

def prepare_login(role, grant_token=None):
    client = main_client()
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    pending, lock = pending_store()
    with lock:
        for key in list(pending):
            if pending[key]['expires'] <= time.monotonic():
                pending.pop(key,None)
        pending[state] = {'client_id':client,'verifier':verifier,'expires':time.monotonic()+600,'role':role,'grant_token':grant_token}
    return BASE+'/authorize/?'+urlencode({'response_type':'code','client_id':client,'redirect_uri':CALLBACK,'scope':SCOPE,'state':state,'code_challenge':challenge,'code_challenge_method':'S256','resource':RESOURCE})

def call(name, args=None):
    result = list_mcp_tools(tool_name=name, arguments=args or {})
    if result.get('isError'):
        # Download refusals are handled by the caller without displaying raw data.
        if name != 'audio-download':
            raise ValueError('수노에서 요청을 처리하지 못했습니다.')
    return unpack_result(result)

def clips(value):
    if isinstance(value,dict):
        if valid_clip_id(value.get('id')) and isinstance(value.get('title'),str):
            yield value
        else:
            for child in value.values():
                yield from clips(child)
    elif isinstance(value,list):
        for child in value:
            yield from clips(child)

def select_song(clip_id):
    if st.session_state.get('mv_selected') != clip_id:
        for key in ('mv_audio','mv_cues','mv_lyrics','mv_download_needs_credit','mv_alignment_note','mv_source_id'):
            st.session_state.pop(key,None)
        st.session_state['mv_selected']=clip_id

def retrieve_batch():
    songs = st.session_state.setdefault('mv_songs',{})
    for clip_id in st.session_state.get('mv_ids',[]):
        data = call('audio-retrieve',{'id':clip_id})
        found = next((x for x in clips(data) if x['id']==clip_id),None)
        if found:
            songs[clip_id] = found
    return songs

def generate(title,genre,duration,sections):
    # Never retry an ambiguous credit-spending request automatically.
    params={'title':title,'description':f'한국어 노래. 제목: {title}. 장르: {genre}. 가사 구성: {sections}. 자연스러운 한국어 발음과 감성적인 멜로디.','duration':duration,'duration_strict':False,'idempotency_key':secrets.token_hex(24)}
    st.session_state['mv_generation_uncertain']=True
    data=call('audio-create',params)
    ids=next((v for v in find_values(data,'clip_ids') if isinstance(v,list)),[])
    ids=list(dict.fromkeys(x for x in ids if valid_clip_id(x)))
    if not ids:
        raise ValueError('생성 결과 확인 실패')
    st.session_state['mv_ids']=ids
    st.session_state['mv_songs']={}
    select_song(None)
    st.session_state['mv_generation_uncertain']=False

def song_lyrics(song):
    return next((x for x in find_values(song,'lyrics') if isinstance(x,str) and x.strip()),'')

def get_alignment(clip_id, lyrics):
    data=call('audio-lyrics-alignment',{'id':clip_id})
    payload=alignment_payload(data) or {}
    if payload.get('status')=='complete':
        return lyric_line_cues(alignment_rows(payload.get('words',[])),lyrics)
    return [], '가사 시간 분석 중이거나 제공되지 않았습니다.'

def get_mp3(clip_id, confirm=False):
    data=call('audio-download',{'id':clip_id,'format':'mp3','confirm':confirm})
    markers={str(v) for k in ('status','reason','code','error') for v in find_values(data,k)}
    if 'requires_credit' in markers or any(v is True for v in find_values(data,'requires_credit')):
        return None,'credit'
    if markers.intersection({'quota_exhausted','insufficient_credits','no_permission','plan_required','feature_not_on_plan','daily_limit_exceeded','rate_limited'}):
        return None,'blocked'
    if 'processing' in markers:
        return None,'processing'
    url=next((u for u in find_values(data,'url') if safe_media_url(u)),None)
    if not url:
        return None,'blocked'
    # Only official returned download URLs; do not use playback as a download workaround.
    import io
    data=io.BytesIO()
    for _ in range(4):
        if not safe_media_url(url):
            raise ValueError('허용되지 않은 음원 주소입니다.')
        with requests.get(url,stream=True,timeout=(10,90),allow_redirects=False) as r:
            if r.is_redirect:
                from urllib.parse import urljoin
                url=urljoin(url,r.headers.get('Location',''))
                continue
            r.raise_for_status()
            for chunk in r.iter_content(1024*1024):
                if chunk:
                    data.write(chunk)
                    if data.tell()>40*1024*1024:
                        raise ValueError('MP3 40MB 초과')
            if not data.tell():
                raise ValueError('빈 음원')
            return data.getvalue(),'ok'
    return None,'blocked'

def clear_music_session():
    clear_auth()
    for k in list(st.session_state):
        if k.startswith('mv_'):
            st.session_state.pop(k,None)

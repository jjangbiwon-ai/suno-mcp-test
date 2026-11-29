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
CALLBACK = 'https://jjangbiwon-suno-test.streamlit.app/'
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
        st.write('토큰 갱신 HTTP 응답:', r.status_code)
        if r.status_code != 200:
            raise ValueError('Refresh rejected')
        remember_token(r.json(), client, previous_refresh=refresh)
        st.session_state['refresh_status'] = '자동 갱신 성공'
        st.success('인증 토큰 갱신 성공')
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
    if tool_name not in (None, 'audio-retrieve', 'audio-download', 'library-list', 'audio-create', 'audio-lyrics-alignment') or (tool_name == 'audio-download' and (arguments or {}).get('confirm') is not False):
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
            st.session_state.setdefault('rpc_trace', []).append(f'{method}: HTTP {r.status_code}')
            if r.status_code not in (200, 202, 204):
                if r.status_code in (401, 403):
                    auth_diagnostic(r)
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
                    st.write('JSON-RPC 오류 코드:', msg['error'].get('code'))
                raise ValueError('RPC response invalid')
            return msg['result']
    init = rpc('initialize', {'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'Music Video Maker MCP Test','version':'1.0'}}, 1)
    version = init.get('protocolVersion')
    if version not in ('2024-11-05','2025-03-26','2025-06-18','2025-11-25'):
        raise ValueError('Unsupported protocol version')
    headers['MCP-Protocol-Version'] = version
    st.session_state.setdefault('rpc_trace', []).append(f'MCP 프로토콜: {version}')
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

st.set_page_config(page_title='AI 자동 뮤직비디오 제작기', page_icon='🎵')
st.markdown("""<style>
[data-testid="stMainBlockContainer"], .block-container {max-width:380px; padding:4.5rem 0.8rem 2rem; margin:auto;}
[data-testid="stExpander"] {background:#F0E6FC; border:1px solid #C7A9E2; border-radius:9px;}
[data-testid="stExpander"] summary {padding:8px 10px; color:#380070; font-weight:700;}
[data-testid="stExpander"] summary p {color:#380070; font-weight:700; font-size:0.9rem;}
[data-testid="stAppViewContainer"] {background:#FAF6FF;}
[data-testid="stExpander"] details, [data-testid="stExpander"] summary, [data-testid="stExpanderDetails"] {background:#F0E6FC !important;}
[data-testid="stExpander"] [data-testid="stMarkdownContainer"] p, [data-testid="stExpander"] label p {color:#222222;}
[data-testid="stExpander"] summary p {color:#380070 !important;}
[data-testid="stTextInput"] input, [data-testid="stTextArea"] textarea {background:white !important;color:#222222 !important; -webkit-text-fill-color:#222222 !important;}
.stButton button, .stLinkButton a {width:100%;}
/* Purple defaults; blue for reads, red only for generation, green for confirmed. */
.stButton button, .stLinkButton a {background:#5900B8 !important;border:1px solid #5900B8 !important;color:#fff !important;}
.stButton button p, .stLinkButton a p {color:#fff !important;font-weight:700 !important;}
.st-key-list_tools button, .st-key-usage_query button, .st-key-recover_library button,
.st-key-song_query button, .st-key-alignment_query button {background:#003399 !important;border-color:#003399 !important;}
.st-key-generate_music button {background:#C52635 !important;border-color:#C52635 !important;}
.st-key-song_confirmed_1 button, .st-key-song_confirmed_2 button, .st-key-subtitle_confirmed button {background:#16843D !important;border-color:#16843D !important;}
.stButton button:disabled {opacity:0.5;}
.stDownloadButton button {background:#5900B8 !important;border-color:#5900B8 !important;color:white !important;}
.stDownloadButton button p {color:white !important;font-weight:700 !important;}
[data-testid="stMultiSelect"] [data-baseweb="tag"] {background:#003399 !important;color:white !important;}
[data-testid="stMultiSelect"] [data-baseweb="tag"] span {color:white !important;}
[data-testid="stExpander"] summary:focus-visible, button:focus-visible, a:focus-visible {outline:2px solid #8739C5 !important;outline-offset:2px;}
[data-testid="stExpander"] details:focus-within {border-color:#C7A9E2 !important;}
[data-testid="stMultiSelect"] [data-baseweb="select"]:focus-within > div, [data-testid="stTextInput"] [data-baseweb="input"]:focus-within {border-color:#8739C5 !important;}
</style>""", unsafe_allow_html=True)
st.markdown('<h3 style="color:#C00000;text-align:center;font-weight:800;font-size:20px;margin:0">🎵 AI 자동 뮤직비디오 제작기</h3><p style="color:#003399;text-align:center;font-weight:700;font-size:14px">원클릭으로 완성하는 나만의 뮤직비디오</p>', unsafe_allow_html=True)
st.caption('10단계 · 간편 가사 자막 테스트')
password = st.secrets.get('SUNO_TEST_PASSWORD', '')
if not isinstance(password, str) or len(password) < 12:
    st.error('기존 SUNO_TEST_PASSWORD 설정을 확인하세요.')
    st.stop()
with st.expander('관리자 인증', expanded=not st.session_state.get('suno_auth_ok',False)):
    entered = st.text_input('관리자 테스트 암호', type='password')
if not hmac.compare_digest(entered.encode(), password.encode()):
    st.stop()

pending, lock = pending_store()
with lock:
    for k in list(pending):
        if pending[k]['expires'] < time.monotonic():
            del pending[k]

if 'code' in st.query_params or 'error' in st.query_params:
    state = st.query_params.get('state', '')
    code = st.query_params.get('code', '')
    error = st.query_params.get('error', '')
    iss = st.query_params.get('iss', BASE)
    with lock:
        item = pending.pop(state, None)
    st.query_params.clear()
    if not item or item['expires'] < time.monotonic() or iss != BASE or item.get('scope') != SCOPE:
        st.error('인증 요청이 만료되었거나 일치하지 않습니다. 로그인 링크를 다시 준비하세요.')
    elif error or not code:
        st.warning('수노 로그인이 거절되었거나 취소되었습니다.')
    else:
        try:
            r = requests.post(BASE+'/token/', data={'grant_type':'authorization_code','client_id':item['client_id'],'code':code,'code_verifier':item['verifier'],'redirect_uri':CALLBACK,'resource':RESOURCE}, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
            st.write('토큰 발급 HTTP 응답:', r.status_code)
            if r.status_code == 200 and r.json().get('access_token'):
                remember_token(r.json(), item['client_id'])
            else:
                st.error('토큰 발급 실패. 응답 본문은 보안상 표시하지 않습니다.')
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            st.error('토큰 발급 응답 확인 실패. 재시도하려면 새 로그인 링크를 준비하세요.')

if st.session_state.get('suno_auth_ok') and st.session_state.get('suno_requested_scope') != SCOPE:
    clear_auth()
if st.session_state.get('suno_auth_ok'):
    with st.expander('01. 수노 연결 상태 · 완료'):
        st.success('수노 OAuth 인증 완료')
        st.write('요청 권한:', SCOPE)
        st.write('승인 권한:', st.session_state.get('suno_granted_scope', '미제공'))
        st.write('발급 시 유효기간(초):', st.session_state.get('suno_token_lifetime'))
        expiry = st.session_state.get('suno_expires_at')
        remaining = max(0, int(expiry-time.monotonic())) if expiry is not None else None
        st.write('남은 유효시간:', f'{remaining//60}분 {remaining%60}초' if remaining is not None else '미제공')
        st.caption('남은 시간은 화면 실행 시점 기준입니다. 기능 실행 전에 만료 60초 이내이면 자동 갱신합니다.')
        has_refresh = bool(st.session_state.get('suno_refresh_token'))
        st.write('갱신 토큰 발급:', '있음' if has_refresh else '없음')
        if st.session_state.get('refresh_status'):
            st.write('갱신 상태:', st.session_state['refresh_status'])
        if st.button('인증 토큰 갱신 테스트', disabled=not has_refresh):
            try:
                refresh_access()
            except ValueError:
                pass
        if st.button('인증 정보 지우기 / 다시 로그인'):
            clear_auth()
            st.rerun()
    with st.expander('02. MCP 기능 목록 조회'):
        if st.button('기능 목록 조회', key='list_tools'):
            try:
                st.session_state['tool_list_result'] = list_mcp_tools(st.session_state['suno_access_token'])
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                st.error('목록 조회 실패. 인증 오류라면 다시 로그인하세요.')
        tools = st.session_state.get('tool_list_result')
        if tools is not None:
            st.success(f'기능 {len(tools)}개 조회 성공')
            # Nested expanders are avoided for compatibility with Streamlit versions.
            names = [str(t.get('name','')) for t in tools]
            if names:
                name = st.selectbox('세부 기능 선택', names)
                tool = next(t for t in tools if t.get('name') == name)
                st.write(str(tool.get('description','')))
                st.json(tool.get('inputSchema',{}))
    with st.expander('03. 계정 요금제 및 크레딧 조회'):
        st.caption('읽기 전용 테스트입니다. 노래 생성이나 다운로드는 실행하지 않습니다.')
        if st.button('수노 계정 사용량 조회', type='primary', key='usage_query'):
            st.session_state.pop('usage_result',None)
            try:
                result = list_mcp_tools(st.session_state['suno_access_token'], usage=True)
                # Keep the response inside the password-protected session.
                st.session_state['usage_result'] = result
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                st.error('사용량 조회 실패. 위 응답을 확인하세요. 인증 오류라면 다시 로그인하세요.')
        result = st.session_state.get('usage_result')
        if result is not None:
            if result.get('isError'):
                st.error('수노 기능 실행 오류')
            else:
                st.success('계정 사용량 응답 수신 성공')
            # Render only usage-related data, not credentials or account identifiers.
            data = result.get('structuredContent')
            if data is None:
                data = []
                for part in result.get('content',[]):
                    if part.get('type') == 'text':
                        try:
                            data.append(json.loads(part.get('text','')))
                        except (ValueError,TypeError):
                            data.append({'notice':'비정형 텍스트 응답은 보안상 생략했습니다.'})
            st.json(safe_usage(data))
    with st.expander('04. AI 음악 자동 생성'):
        st.caption('수노 V6-mini · 자동 작사·작곡 · 요청 1회당 2곡')
        title = st.text_input('노래 제목', '인생길에서 만난 당신', max_chars=100)
        genre = st.selectbox('장르', ['한국형 감성 트로트 발라드','트로트','발라드','포크','댄스','팝'])
        vocal = st.selectbox('보컬 분위기', ['남성 중저음','여성 감성 보컬','자동 선택'])
        duration = st.selectbox('목표 재생시간', [210,90,330], format_func=lambda x: {210:'3~4분',90:'1~2분',330:'5~6분'}[x])
        description = st.text_area('노래 주제', '오랜 세월 함께한 사람에게 전하는 감사와 사랑, 따뜻하고 애절한 한국어 가사', max_chars=1500)
        st.warning('새 노래 생성 시 수노 크레딧이 차감됩니다. 기존 노래 테스트는 05번에서 불러오세요.')
        grant = st.session_state.get('suno_granted_scope','')
        can_spend = bool(re.search(r'(?<![\w:])credits:spend(?![\w:])', grant))
        agreed = st.checkbox('크레딧 사용에 동의하고 1회 생성합니다.')
        previous = st.session_state.get('generation_attempt')
        if st.button('수노 노래 2곡 생성', key='generate_music', type='primary', disabled=not agreed or not can_spend or bool(previous) or not title.strip() or not description.strip()):
            params = {'title':title.strip(),'description':f'한국어 노래. 제목: {title.strip()}. 장르: {genre}. 보컬: {vocal}. 주제: {description.strip()}', 'duration':duration, 'duration_strict':False, 'model':'v6-mini', 'idempotency_key':secrets.token_hex(24)}
            st.session_state['generation_attempt'] = {'state':'submitted'}
            try:
                with st.spinner('수노에 음악 생성 요청 중…'):
                    result = list_mcp_tools(tool_name='audio-create', arguments=params)
                st.session_state['generation_result'] = result
                raw = next((v for v in find_values(unpack_result(result),'clip_ids') if isinstance(v,list)), [])
                new_ids = list(dict.fromkeys(x for x in raw if valid_clip_id(x)))
                if not result.get('isError') and len(new_ids) == 2:
                    st.session_state['batch_ids'] = new_ids
                    for key in ('preview_results','selected_clip','download_result','download_clip','alignment_result','alignment_clip','alignment_checked_at','confirmed_srt','confirmed_srt_clip'):
                        st.session_state.pop(key,None)
                    st.session_state['generation_attempt']['state'] = 'response'
                    st.success('두 곡 생성 요청 완료 · ID 자동 연결')
                else:
                    st.warning('생성 결과를 확정하지 못했습니다. 재요청하지 말고 라이브러리를 확인하세요.')
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                st.session_state['generation_attempt']['state'] = 'unknown'
                st.error('생성 응답 확인 실패. 중복 차감 방지를 위해 다시 요청하지 않습니다. 라이브러리를 확인하세요.')
        if st.session_state.get('generation_attempt'):
            st.caption('이번 세션의 추가 생성 요청은 잠겼습니다.')
        st.link_button('🎵 SUNO 홈페이지 바로가기', 'https://suno.com/')
        st.link_button('🎧 SUNO 라이브러리 바로가기', 'https://suno.com/library')
    with st.expander('05. 음악 조회 및 미리듣기'):
        st.caption('새로 생성한 노래 ID는 자동 연결됩니다. 기존 노래도 ID 입력 없이 불러올 수 있습니다.')
        if st.button('기존 노래 불러오기', key='recover_library'):
            try:
                result = list_mcp_tools(tool_name='library-list', arguments={'limit':20})
                if result.get('isError'):
                    st.error('라이브러리 조회 오류')
                else:
                    st.session_state['library_result'] = unpack_result(result)
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                st.error('라이브러리 조회 실패. 인증 및 진단 정보를 확인하세요.')
        def library_clips(value):
            if isinstance(value,dict):
                if valid_clip_id(value.get('id')) and isinstance(value.get('title'),str):
                    yield value
                else:
                    for child in value.values():
                        yield from library_clips(child)
            elif isinstance(value,list):
                for child in value:
                    yield from library_clips(child)
        available = {x['id']:x for x in library_clips(st.session_state.get('library_result',[]))}
        if available:
            options = list(available)
            def label_song(x):
                item = available[x]
                d = item.get('duration', item.get('duration_s'))
                length = f'{int(d)//60}분 {int(d)%60}초' if isinstance(d,(float,int)) and d>=0 else '시간 미제공'
                return f'{options.index(x)+1}. {item["title"]} · {length}'
            picks = st.multiselect('불러올 기존 노래 (최대 2곡)', options, default=options[:2], max_selections=2, format_func=label_song)
            if st.button('선택한 기존 노래 연결', disabled=not picks, key='connect_library'):
                if picks != st.session_state.get('batch_ids'):
                    for key in ('preview_results','selected_clip','download_result','download_clip','alignment_result','alignment_clip','alignment_checked_at','confirmed_srt','confirmed_srt_clip'):
                        st.session_state.pop(key,None)
                    st.session_state['batch_ids'] = picks
        elif 'library_result' in st.session_state:
            st.info('라이브러리에서 조회 가능한 노래를 찾지 못했습니다.')
        ids = [x for x in st.session_state.get('batch_ids',[]) if valid_clip_id(x)]
        if ids:
            st.success(f'노래 {len(ids)}곡 자동 연결 완료')
        else:
            st.info('04번에서 생성하거나 기존 노래 불러오기를 이용하세요.')
        if st.button('노래 상태 및 가사 조회', type='primary', key='song_query', disabled=not ids):
            results = st.session_state.setdefault('preview_results',{})
            for clip_id in ids:
                try:
                    results[clip_id] = list_mcp_tools(tool_name='audio-retrieve', arguments={'id':clip_id})
                except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                    st.error('음악 조회 실패. 인증 상태를 확인하세요.')
        if st.session_state.get('selected_clip') not in ids:
            for key in ('selected_clip','download_result','download_clip','alignment_result','alignment_clip','alignment_checked_at','confirmed_srt','confirmed_srt_clip'):
                st.session_state.pop(key,None)
        def confirm_song(clip_id):
            if st.session_state.get('selected_clip') != clip_id:
                for key in ('download_result','download_clip','alignment_result','alignment_clip','alignment_checked_at','confirmed_srt','confirmed_srt_clip'):
                    st.session_state.pop(key,None)
                st.session_state['selected_clip'] = clip_id
        for index, clip_id in enumerate(ids, 1):
            result = st.session_state.get('preview_results', {}).get(clip_id)
            if not result:
                continue
            data = unpack_result(result)
            if result.get('isError'):
                st.error('수노 조회 오류')
                st.json(safe_usage(data))
                continue
            def get(key):
                return next(find_values(data,key),None)
            status = get('status')
            left, right = st.columns([1,1.2], vertical_alignment='center')
            with left:
                st.markdown(f'**🎵 노래 {index}**')
            with right:
                chosen = st.session_state.get('selected_clip') == clip_id
                st.button('✓ 확정 완료' if chosen else '선택 확정', key=f'song_confirmed_{index}' if chosen else f'song_pick_{index}', type='primary', disabled=status != 'complete', on_click=confirm_song, args=(clip_id,))
            st.write('제목:', get('title') or '미제공')
            st.write('상태:', status or '미제공')
            duration = get('duration')
            if duration is not None:
                st.write('재생시간:', f'{int(duration)//60}분 {int(duration)%60}초' if isinstance(duration,(int,float)) and duration>=0 else str(duration))
            song_url = get('song_url')
            if safe_media_url(song_url):
                st.link_button(f'수노에서 노래 {index} 재생', song_url)
            # Only play an explicitly returned audio URL, never fabricate CDN URLs.
            media = next((u for k in ('audio_url','stream_url','playback_url') for u in find_values(data,k) if safe_media_url(u)), None)
            if media:
                st.audio(media)
            else:
                st.caption('직접 재생 주소 미제공: 수노 재생 링크를 이용하세요.')
            lyrics = get('lyrics')
            if isinstance(lyrics,str) and lyrics.strip():
                if st.checkbox(f'노래 {index} 가사 보기', key=f'show_lyrics_{clip_id}'):
                    st.text(lyrics)
            else:
                st.caption('가사 미제공')
            st.divider()
        selected = st.session_state.get('selected_clip')
        if selected in ids and valid_clip_id(selected):
            st.success(f'노래 {ids.index(selected)+1} 선택 확정 완료')
    with st.expander('06. MP3 음원 가져오기'):
        st.caption('선택한 노래의 공식 MP3 다운로드 가능 여부를 확인합니다. 추가 크레딧 차감은 승인하지 않습니다.')
        selected = st.session_state.get('selected_clip')
        if not valid_clip_id(selected):
            st.info('05번에서 노래 조회 후 선택한 노래를 확정하세요.')
        else:
            chosen_data = unpack_result(st.session_state.get('preview_results',{}).get(selected,{ }))
            st.success('선택한 노래 연결 완료')
            st.write('제목:', next(find_values(chosen_data,'title'), '미제공'))
            if st.button('MP3 음원 가져오기', type='primary', key='download_mp3'):
                st.session_state.pop('download_result',None)
                st.session_state.pop('download_clip',None)
                try:
                    result = list_mcp_tools(tool_name='audio-download', arguments={'id':selected,'format':'mp3','confirm':False})
                    st.session_state['download_result'] = result
                    st.session_state['download_clip'] = selected
                except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                    st.error('다운로드 조회 실패. 인증 및 진단 정보를 확인하세요.')
            result = st.session_state.get('download_result') if st.session_state.get('download_clip') == selected else None
            if result is not None:
                data = unpack_result(result)
                status = next(find_values(data,'status'),None)
                reason = next(find_values(data,'reason'),None)
                code = next(find_values(data,'code'),None)
                markers = {str(v) for k in ('status','reason','code','error') for v in find_values(data,k)}
                url = next((u for u in find_values(data,'url') if safe_media_url(u)),None)
                if 'requires_credit' in markers or any(v is True for v in find_values(data,'requires_credit')):
                    st.warning('다운로드 크레딧 사용이 필요합니다. 이번 테스트에서는 차감하지 않습니다.')
                elif status == 'processing':
                    st.info('수노에서 파일 준비 중입니다. 잠시 후 MP3 음원 가져오기를 다시 누르세요.')
                elif result.get('isError') or markers.intersection({'quota_exhausted','insufficient_credits','no_permission','plan_required','feature_not_on_plan','daily_limit_exceeded','rate_limited'}):
                    st.error('수노에서 다운로드를 허용하지 않았습니다. 진단 정보를 확인하세요.')
                elif url:
                    st.success('공식 MP3 다운로드 주소 수신 성공')
                    st.audio(url, format='audio/mpeg')
                    st.link_button('MP3 파일 열기 / 저장',url)
                    st.caption('실제 재생과 저장 여부를 확인하세요. 영상 합성용 파일 저장은 후속 통합 단계에서 진행합니다.')
                else:
                    st.warning('다운로드 주소가 없거나 허용된 수노 도메인이 아닙니다. 진단 정보를 확인하세요.')
                st.json(safe_usage(data), expanded=False)

    with st.expander('07. 가사 자막 자동 싱크'):
        st.caption('수노의 공식 가사 시간 정보를 조회합니다. 음악 생성이나 다운로드 크레딧을 차감하지 않습니다.')
        selected = st.session_state.get('selected_clip')
        if not valid_clip_id(selected):
            st.info('05번에서 원하는 노래 한 곡을 확정하세요. MP3 다운로드는 필요하지 않습니다.')
        else:
            chosen = unpack_result(st.session_state.get('preview_results',{}).get(selected,{}))
            st.success('선택한 노래 연결 완료')
            st.write('제목:', next(find_values(chosen,'title'),'미제공'))
            original_lyrics = next((v for v in find_values(chosen,'lyrics') if isinstance(v,str) and v.strip()), '')
            if original_lyrics:
                st.markdown('**원본 가사 미리보기**')
                show_lyric_preview(lyric_lines(original_lyrics))
            if st.button('가사 자막 자동 생성', type='primary', key='alignment_query'):
                last = st.session_state.get('alignment_checked_at',0)
                if time.monotonic()-last < 3:
                    st.info('3초 후 다시 조회하세요.')
                else:
                    st.session_state['alignment_checked_at'] = time.monotonic()
                    try:
                        with st.spinner('가사 시간 정보 확인 중…'):
                            result = list_mcp_tools(tool_name='audio-lyrics-alignment', arguments={'id':selected})
                        st.session_state.pop('confirmed_srt',None)
                        st.session_state.pop('confirmed_srt_clip',None)
                        st.session_state['alignment_result'] = result
                        st.session_state['alignment_clip'] = selected
                    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                        st.error('가사 시간 조회 실패. 인증 상태와 통신 진단을 확인하세요.')
            result = st.session_state.get('alignment_result') if st.session_state.get('alignment_clip') == selected else None
            if result is not None:
                data = unpack_result(result)
                payload = alignment_payload(data)
                status = payload.get('status') if payload else None
                if result.get('isError'):
                    st.error('수노 가사 시간 조회 오류')
                elif status == 'processing':
                    st.info('수노에서 가사 시간을 분석 중입니다. 잠시 후 조회 버튼을 다시 누르세요.')
                elif status == 'unavailable':
                    st.warning('수노에서 가사 시간 정보를 제공할 수 없습니다. 이 곡은 반복 조회하지 마세요.')
                elif status == 'complete':
                    words = payload.get('words',[])
                    rows = alignment_rows(words) if isinstance(words,list) else []
                    if rows:
                        lyrics = next((v for v in find_values(chosen,'lyrics') if isinstance(v,str) and v.strip()), '')
                        cues, problem = lyric_line_cues(rows, lyrics)
                        if not cues:
                            st.warning(problem or '가사 시간 정보를 확인할 수 없습니다.')
                            st.session_state.pop('confirmed_srt',None)
                            st.session_state.pop('confirmed_srt_clip',None)
                        else:
                            srt = make_srt(cues)
                            st.success(f'가사 자막 생성 완료 · {len(cues)}문장')
                            if problem:
                                st.warning(problem)
                            st.markdown('**생성된 자막 미리보기**')
                            show_lyric_preview([c['text'] for c in cues])
                            confirmed = st.session_state.get('confirmed_srt_clip') == selected and st.session_state.get('confirmed_srt') == srt
                            label = '✓ 자막 확정 완료' if confirmed else ('확인한 자막 확정' if problem else '자막 확정')
                            if st.button(label, key='subtitle_confirmed' if confirmed else 'subtitle_confirm', disabled=confirmed):
                                st.session_state['confirmed_srt'] = srt
                                st.session_state['confirmed_srt_clip'] = selected
                                st.rerun()
                            if confirmed:
                                st.success('선택한 노래의 자막 확정 완료')
                                st.download_button('SRT 자막 파일 저장', srt.encode('utf-8-sig'), file_name='suno_lyrics.srt', mime='application/x-subrip', key='save_alignment_srt')
                            st.caption('실제 음악과 자막의 싱크는 영상 제작 시 확인합니다.')
                    else:
                        st.warning('시간 변환에 사용할 가사가 없습니다.')
                else:
                    st.warning('가사 시간 응답 형식을 확인해야 합니다.')
    with st.expander('관리자 통신 진단'):
        st.code('\n'.join(st.session_state.get('rpc_trace',[])[-40:]) or '통신 기록 없음', language=None)
    st.stop()

client_id = st.session_state.get('registered_client_id') or st.secrets.get('SUNO_CLIENT_ID','')
if not client_id:
    st.warning('이전 세션의 클라이언트 ID를 찾을 수 없습니다. 서버 재시작 등으로 사라졌을 수 있습니다.')
    if st.button('클라이언트 ID 다시 등록 (한 번만)', disabled=st.session_state.get('registration_attempted_v4',False)):
        st.session_state['registration_attempted_v4'] = True
        try:
            r = requests.post(BASE+'/register/', json={'client_name':'Music Video Maker MCP Test','redirect_uris':[CALLBACK],'grant_types':['authorization_code','refresh_token'],'response_types':['code'],'token_endpoint_auth_method':'none'}, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
            if r.status_code in (200,201) and r.json().get('client_id') and not r.json().get('client_secret'):
                st.session_state['registered_client_id'] = r.json()['client_id']
                st.rerun()
            st.error(f'등록 확인 실패: HTTP {r.status_code}')
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            st.error('등록 응답 확인 실패. 반복 등록하지 마세요.')
    st.stop()
st.success('클라이언트 ID 확인 완료')
with st.expander('클라이언트 ID 보관 (관리자 전용)'):
    st.code('SUNO_CLIENT_ID = '+__import__('json').dumps(client_id), language='toml')
    st.caption('테스트 앱 Secrets에 보관하면 서버 재시작 후에도 재사용할 수 있습니다. 토큰이나 비밀번호가 아닙니다.')
if st.button('수노 로그인 링크 준비', type='primary'):
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    with lock:
        old = st.session_state.get('pending_state_scope_v7_generation')
        if old:
            pending.pop(old,None)
        pending[state] = {'client_id':client_id,'verifier':verifier,'scope':SCOPE,'expires':time.monotonic()+600}
    st.session_state['pending_state_scope_v7_generation'] = state
    st.session_state['login_url_scope_v7_generation'] = BASE+'/authorize/?'+urlencode({'response_type':'code','client_id':client_id,'redirect_uri':CALLBACK,'scope':SCOPE,'state':state,'code_challenge':challenge,'code_challenge_method':'S256','resource':RESOURCE})
if st.session_state.get('login_url_scope_v7_generation'):
    st.link_button('수노 공식 로그인 및 연결 승인', st.session_state['login_url_scope_v7_generation'])
    st.caption('10분 이내에 수노 공식 화면에서 승인하세요. 돌아온 화면에서 관리자 암호를 다시 입력할 수 있습니다. 서버가 재시작하면 새 링크가 필요합니다.')
st.caption('노래 ID 자동 연결 테스트입니다. 음악 생성은 동의 후에만 실행하며 다운로드 크레딧 차감은 승인하지 않습니다.')

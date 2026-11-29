import json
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
SCOPE = 'api:v0 library:read profile:read library:write credits:spend'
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

def list_mcp_tools(token, usage=False, tool_name=None, arguments=None):
    headers = {'Authorization': 'Bearer '+token, 'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
    def rpc(method, params=None, request_id=None):
        payload = {'jsonrpc':'2.0','method':method}
        if params is not None:
            payload['params'] = params
        if request_id is not None:
            payload['id'] = request_id
        with requests.post(RESOURCE, json=payload, headers=headers, timeout=(8,65), allow_redirects=False, stream=True) as r:
            st.write(f'{method}: HTTP {r.status_code}')
            if r.status_code not in (200, 202, 204):
                if r.status_code in (401, 403):
                    auth_diagnostic(r)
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
    st.write('MCP 프로토콜:', version)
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
# IDs are entered by the administrator, not embedded in public source.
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

st.set_page_config(page_title='Suno MCP 연결 테스트', page_icon='🎵')
st.markdown("""<style>
[data-testid="stMainBlockContainer"], .block-container {max-width:380px; padding:4.5rem 0.8rem 2rem; margin:auto;}
[data-testid="stExpander"] {background:#f2e8ff; border:1px solid #ceb3e7; border-radius:9px;}
[data-testid="stExpander"] summary {padding:8px 10px; color:#380070; font-weight:700;}
[data-testid="stExpander"] summary p {color:#380070; font-weight:700; font-size:0.9rem;}
.stButton button, .stLinkButton a {width:100%;}
</style>""", unsafe_allow_html=True)
st.markdown('### 🎵 Suno MCP 연결 테스트')
st.caption('8단계 · 음악 조회 및 미리듣기 검증')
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
                token_data = r.json()
                st.session_state['suno_access_token'] = token_data['access_token']
                st.session_state['suno_granted_scope'] = safe_scopes(token_data.get('scope'))
                token_type = token_data.get('token_type', '')
                st.session_state['suno_token_type'] = 'Bearer' if isinstance(token_type, str) and token_type.lower() == 'bearer' else ('미제공' if not token_type else '기타 유형')
                lifetime = token_data.get('expires_in')
                st.session_state['suno_token_lifetime'] = lifetime if type(lifetime) in (int, float) and 0 <= lifetime <= 31536000 else None
                st.session_state['suno_requested_scope'] = SCOPE
                st.session_state['suno_auth_ok'] = True
            else:
                st.error('토큰 발급 실패. 응답 본문은 보안상 표시하지 않습니다.')
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            st.error('토큰 발급 응답 확인 실패. 재시도하려면 새 로그인 링크를 준비하세요.')

if st.session_state.get('suno_auth_ok') and st.session_state.get('suno_requested_scope') != SCOPE:
    st.session_state.pop('suno_access_token', None)
    st.session_state.pop('suno_auth_ok', None)
    st.session_state.pop('usage_result', None)
    st.session_state.pop('tool_list_result', None)
if st.session_state.get('suno_auth_ok'):
    with st.expander('01. 수노 연결 상태 · 완료'):
        st.success('수노 OAuth 인증 완료')
        st.write('요청 권한:', SCOPE)
        st.write('승인 권한:', st.session_state.get('suno_granted_scope', '미제공'))
        st.write('발급 시 유효기간(초):', st.session_state.get('suno_token_lifetime'))
        if st.button('인증 정보 지우기 / 다시 로그인'):
            for key in ('suno_access_token','suno_auth_ok','usage_result','tool_list_result','login_url_scope_v7_generation'):
                st.session_state.pop(key, None)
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
        if st.button('수노 계정 사용량 조회', type='primary'):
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
        st.info('7단계 음악 생성 성공. 이번 단계에서는 중복 차감을 방지하기 위해 신규 음악 생성을 잠갔습니다.')
        st.link_button('🎵 SUNO 홈페이지 바로가기', 'https://suno.com/')
        st.link_button('🎧 SUNO 라이브러리 바로가기', 'https://suno.com/library')
    with st.expander('05. 음악 조회 및 미리듣기'):
        st.caption('기존 두 곡을 조회합니다. 신규 음악 생성 및 다운로드는 하지 않습니다.')
        old_ids = list(find_values(unpack_result(st.session_state.get('generation_result') or {}), 'clip_ids'))
        recovered = next((v for v in old_ids if isinstance(v,list)), [])
        first = st.text_input('첫 번째 노래 ID', value=recovered[0] if len(recovered)>0 else '', key='step8_id1').strip()
        second = st.text_input('두 번째 노래 ID', value=recovered[1] if len(recovered)>1 else '', key='step8_id2').strip()
        ids = [first, second]
        valid = all(valid_clip_id(x) for x in ids) and first != second
        if st.button('두 곡 상태 및 가사 조회', type='primary', disabled=not valid):
            st.session_state['preview_results'] = {}
            st.session_state.pop('selected_clip', None)
            for clip_id in ids:
                try:
                    result = list_mcp_tools(st.session_state['suno_access_token'], tool_name='audio-retrieve', arguments={'id':clip_id})
                    st.session_state['preview_results'][clip_id] = result
                except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
                    st.error('음악 조회 실패. 인증 상태를 확인하세요.')
        ready = []
        for index, clip_id in enumerate(ids, 1):
            result = st.session_state.get('preview_results', {}).get(clip_id)
            if not result:
                continue
            st.markdown(f'**🎵 노래 {index}**')
            data = unpack_result(result)
            if result.get('isError'):
                st.error('수노 조회 오류')
                st.json(safe_usage(data))
                continue
            def get(key):
                return next(find_values(data,key),None)
            status = get('status')
            st.write('제목:', get('title') or '미제공')
            st.write('상태:', status or '미제공')
            duration = get('duration')
            if duration is not None:
                st.write('재생시간(초):', duration)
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
                st.text_area(f'노래 {index} 가사', lyrics, height=170, disabled=True, key=f'lyrics_{clip_id}')
            else:
                st.caption('가사 미제공')
            if status == 'complete':
                ready.append(clip_id)
            st.caption('조회 응답 (주소 및 인증 관련 정보 제외)')
            st.json(safe_usage(data), expanded=False)
        if ready:
            chosen = st.radio('최종 사용할 노래', ready, format_func=lambda x: f'노래 {ids.index(x)+1}', key='step8_pick')
            if st.button('선택한 노래 확정'):
                st.session_state['selected_clip'] = chosen
            if st.session_state.get('selected_clip') in ready:
                st.success(f'노래 {ids.index(st.session_state["selected_clip"])+1} 선택 완료')
    with st.expander('06. MP3 음원 가져오기'):
        st.caption('음악 선택 확인 후 공식 다운로드 기능을 검증합니다. 이번 단계에서는 실행하지 않습니다.')
    with st.expander('07. 가사 자막 자동 싱크'):
        st.caption('가사 시간 정보 조회는 다음 단계에서 검증합니다.')
    st.stop()

client_id = st.session_state.get('registered_client_id') or st.secrets.get('SUNO_CLIENT_ID','')
if not client_id:
    st.warning('이전 세션의 클라이언트 ID를 찾을 수 없습니다. 서버 재시작 등으로 사라졌을 수 있습니다.')
    if st.button('클라이언트 ID 다시 등록 (한 번만)', disabled=st.session_state.get('registration_attempted_v4',False)):
        st.session_state['registration_attempted_v4'] = True
        try:
            r = requests.post(BASE+'/register/', json={'client_name':'Music Video Maker MCP Test','redirect_uris':[CALLBACK],'grant_types':['authorization_code'],'response_types':['code'],'token_endpoint_auth_method':'none'}, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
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
st.caption('기존 인증 권한을 유지합니다. 이번 버전에는 신규 음악 생성 및 다운로드 실행 버튼이 없습니다.')

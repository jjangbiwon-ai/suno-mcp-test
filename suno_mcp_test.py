import json
import re
import base64
import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import urlencode
import requests
import streamlit as st

BASE = 'https://studio-api-prod.suno.com/api/v2/external/oauth'
CALLBACK = 'https://jjangbiwon-suno-test.streamlit.app/'
RESOURCE = 'https://api.suno.com/mcp'
SCOPE = 'api:v0 library:read'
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

def list_mcp_tools(token):
    headers = {'Authorization': 'Bearer '+token, 'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
    def rpc(method, params=None, request_id=None):
        payload = {'jsonrpc':'2.0','method':method}
        if params is not None:
            payload['params'] = params
        if request_id is not None:
            payload['id'] = request_id
        with requests.post(RESOURCE, json=payload, headers=headers, timeout=(8,20), allow_redirects=False, stream=True) as r:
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

st.set_page_config(page_title='Suno MCP 연결 테스트', page_icon='🎵')
st.title('🎵 Suno MCP 연결 테스트')
st.info('5단계 재검증: api:v0 + library:read 권한으로 MCP 기능 목록을 조회합니다. 음악 생성이나 결제 요청은 하지 않습니다.')
password = st.secrets.get('SUNO_TEST_PASSWORD', '')
if not isinstance(password, str) or len(password) < 12:
    st.error('기존 SUNO_TEST_PASSWORD 설정을 확인하세요.')
    st.stop()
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
if st.session_state.get('suno_auth_ok'):
    st.success('수노 OAuth 로그인 및 액세스 토큰 발급 성공! 음악 생성 권한은 아직 확인하지 않았습니다.')
    st.write('요청 권한:', SCOPE)
    st.write('토큰 응답의 권한:', st.session_state.get('suno_granted_scope', '미제공'))
    st.write('토큰 유형:', st.session_state.get('suno_token_type', '미제공'))
    lifetime = st.session_state.get('suno_token_lifetime')
    st.write('발급 시 토큰 유효기간(초):', lifetime if lifetime is not None else '미제공')
    if st.button('수노 MCP 기능 목록 조회 및 오류 진단', type='primary'):
        try:
            tools = list_mcp_tools(st.session_state['suno_access_token'])
            st.success(f'MCP 기능 목록 조회 성공: {len(tools)}개')
            for tool in tools:
                with st.expander(str(tool.get('name','이름 없음'))):
                    st.text(str(tool.get('description','')))
                    st.json(tool.get('inputSchema', {}))
            st.info('목록 조회만 완료했습니다. 실제 기능 실행이나 음악 생성 권한은 검증하지 않았습니다.')
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
            st.error('MCP 조회 실패. 위 HTTP 응답을 확인하세요. 토큰과 응답 본문은 표시하지 않습니다.')
    if st.button('테스트 인증 정보 지우기'):
        st.session_state.pop('suno_access_token', None)
        st.session_state.pop('suno_auth_ok', None)
        st.rerun()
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
        old = st.session_state.get('pending_state_scope_v6')
        if old:
            pending.pop(old,None)
        pending[state] = {'client_id':client_id,'verifier':verifier,'scope':SCOPE,'expires':time.monotonic()+600}
    st.session_state['pending_state_scope_v6'] = state
    st.session_state['login_url_scope_v6'] = BASE+'/authorize/?'+urlencode({'response_type':'code','client_id':client_id,'redirect_uri':CALLBACK,'scope':SCOPE,'state':state,'code_challenge':challenge,'code_challenge_method':'S256','resource':RESOURCE})
if st.session_state.get('login_url_scope_v6'):
    st.link_button('수노 공식 로그인 및 연결 승인', st.session_state['login_url_scope_v6'])
    st.caption('10분 이내에 수노 공식 화면에서 승인하세요. 돌아온 화면에서 관리자 암호를 다시 입력할 수 있습니다. 서버가 재시작하면 새 링크가 필요합니다.')
st.caption('api:v0 및 library:read 권한을 요청합니다. 승인 화면에 음악 생성 또는 크레딧 사용 권한이 나타나면 취소하세요. 토큰은 화면이나 공개 저장소에 표시하지 않습니다.')

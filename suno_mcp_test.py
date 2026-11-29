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
SCOPE = 'library:read'

@st.cache_resource
def pending_store():
    return {}, threading.Lock()

st.set_page_config(page_title='Suno MCP 연결 테스트', page_icon='🎵')
st.title('🎵 Suno MCP 연결 테스트')
st.info('4단계: 수노 로그인 및 읽기 권한 인증. 음악 생성이나 결제 요청은 하지 않습니다.')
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
    if not item or item['expires'] < time.monotonic() or iss != BASE:
        st.error('인증 요청이 만료되었거나 일치하지 않습니다. 로그인 링크를 다시 준비하세요.')
    elif error or not code:
        st.warning('수노 로그인이 거절되었거나 취소되었습니다.')
    else:
        try:
            r = requests.post(BASE+'/token/', data={'grant_type':'authorization_code','client_id':item['client_id'],'code':code,'code_verifier':item['verifier'],'redirect_uri':CALLBACK,'resource':RESOURCE}, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
            st.write('토큰 발급 HTTP 응답:', r.status_code)
            if r.status_code == 200 and r.json().get('access_token'):
                st.session_state['suno_access_token'] = r.json()['access_token']
                st.session_state['suno_auth_ok'] = True
            else:
                st.error('토큰 발급 실패. 응답 본문은 보안상 표시하지 않습니다.')
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            st.error('토큰 발급 응답 확인 실패. 재시도하려면 새 로그인 링크를 준비하세요.')

if st.session_state.get('suno_auth_ok'):
    st.success('수노 OAuth 로그인 및 액세스 토큰 발급 성공! 음악 생성 권한은 아직 확인하지 않았습니다.')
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
        old = st.session_state.get('pending_state_v4')
        if old:
            pending.pop(old,None)
        pending[state] = {'client_id':client_id,'verifier':verifier,'expires':time.monotonic()+600}
    st.session_state['pending_state_v4'] = state
    st.session_state['login_url_v4'] = BASE+'/authorize/?'+urlencode({'response_type':'code','client_id':client_id,'redirect_uri':CALLBACK,'scope':SCOPE,'state':state,'code_challenge':challenge,'code_challenge_method':'S256','resource':RESOURCE})
if st.session_state.get('login_url_v4'):
    st.link_button('수노 공식 로그인 및 연결 승인', st.session_state['login_url_v4'])
    st.caption('10분 이내에 수노 공식 화면에서 승인하세요. 돌아온 화면에서 관리자 암호를 다시 입력할 수 있습니다. 서버가 재시작하면 새 링크가 필요합니다.')
st.caption('읽기 권한만 요청합니다. 토큰은 화면이나 공개 저장소에 표시하지 않습니다.')

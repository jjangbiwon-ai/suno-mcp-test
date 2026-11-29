import hmac
import requests
import streamlit as st

REGISTER = 'https://studio-api-prod.suno.com/api/v2/external/oauth/register/'
CALLBACK = 'https://jjangbiwon-suno-test.streamlit.app/'
st.set_page_config(page_title='Suno MCP 연결 테스트', page_icon='🎵')
st.title('🎵 Suno MCP 연결 테스트')
st.info('3단계: OAuth 클라이언트 등록. 로그인, 음악 생성, 결제는 하지 않습니다.')
try:
    password = st.secrets.get('SUNO_TEST_PASSWORD', '')
except Exception:
    password = ''
if not isinstance(password, str) or len(password) < 12:
    st.warning('테스트 앱 Secrets에 SUNO_TEST_PASSWORD를 12자 이상으로 등록하세요.')
    st.stop()
entered = st.text_input('관리자 테스트 암호', type='password')
if not hmac.compare_digest(entered.encode(), password.encode()):
    st.stop()
st.write('등록 주소:', REGISTER)
st.write('인증 후 돌아올 주소:', CALLBACK)
st.caption('별도의 공개 클라이언트 등록 요청이며, 음악 생성 권한은 요청하지 않습니다.')
if 'registration_result' not in st.session_state:
    if st.button('수노 OAuth 클라이언트 등록', type='primary'):
        payload = {'client_name': 'Music Video Maker MCP Test', 'redirect_uris': [CALLBACK], 'grant_types': ['authorization_code'], 'response_types': ['code'], 'token_endpoint_auth_method': 'none'}
        try:
            r = requests.post(REGISTER, json=payload, headers={'Accept':'application/json'}, timeout=(8,20), allow_redirects=False)
            try:
                data = r.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            ok = r.status_code in (200,201) and isinstance(data.get('client_id'),str) and bool(data['client_id'])
            st.session_state.registration_result = {'status':r.status_code,'ok':ok,'method':data.get('token_endpoint_auth_method') if data.get('token_endpoint_auth_method') in ('none','client_secret_basic','client_secret_post') else '미표시','secret_returned':bool(data.get('client_secret')), 'error':data.get('error') if data.get('error') in ('invalid_client_metadata','invalid_redirect_uri','invalid_client','unauthorized_client','invalid_token','invalid_request','access_denied','unsupported_grant_type') else '기타 또는 없음'}
            if ok:
                st.session_state.registered_client_id = data['client_id']
            st.rerun()
        except requests.RequestException:
            st.session_state.registration_result = {'status':'통신 오류','ok':False,'error':'응답 확인 불가'}
            st.rerun()
if 'registration_result' in st.session_state:
    result = st.session_state.registration_result
    st.write('HTTP 응답:', result['status'])
    if result['ok']:
        st.success('클라이언트 ID 발급 확인. 사용자 로그인 및 음악 생성은 아직 미검증입니다.')
        st.write('토큰 인증 방식:',result['method'])
        st.write('비밀키 반환 여부:', '있음 (표시하지 않음)' if result['secret_returned'] else '없음')
    else:
        st.warning('클라이언트 등록이 확인되지 않았습니다.')
        st.write('오류 유형:',result['error'])
    st.caption('중복 등록 방지를 위해 현재 세션에서는 다시 요청하지 않습니다. 실제 ID와 비밀키는 화면에 표시하지 않습니다.')

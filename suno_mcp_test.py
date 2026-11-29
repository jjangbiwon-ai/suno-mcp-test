import re
from urllib.parse import urlsplit
import requests
import streamlit as st

URL = 'https://api.suno.com/mcp'

# Only fetch public metadata on Suno-controlled HTTPS hosts.
def trusted(url):
    p = urlsplit(url)
    return (p.scheme == 'https' and p.hostname and
            (p.hostname == 'suno.com' or p.hostname.endswith('.suno.com'))
            and not p.username and not p.password and p.port in (None, 443))

def metadata(url):
    if not trusted(url):
        st.warning('외부 인증 주소: 자동 조회하지 않습니다. 공식 주소인지 별도 확인이 필요합니다.')
        st.code(url)
        return None
    r = requests.get(url, headers={'Accept': 'application/json'}, timeout=(8, 15), allow_redirects=False)
    st.write(f'HTTP {r.status_code} — {url}')
    if r.status_code != 200:
        return None
    data = r.json()
    return data if isinstance(data, dict) else None

st.set_page_config(page_title='Suno MCP 연결 테스트', page_icon='🎵')
st.title('🎵 Suno MCP 연결 테스트')
st.info('2단계: 공개 OAuth 인증 정보 조회. 로그인, 토큰 발급, 음악 생성, 결제 요청은 하지 않습니다.')
if st.button('수노 OAuth 인증 정보 확인', type='primary'):
    try:
        payload = {'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'Music Video Maker Test','version':'1.0'}}}
        with requests.post(URL, json=payload, headers={'Accept':'application/json, text/event-stream'}, timeout=(8,15), allow_redirects=False, stream=True) as r:
            st.write(f'MCP 서버: HTTP {r.status_code}')
            header = r.headers.get('WWW-Authenticate', '')
            st.code(header or '인증 헤더 없음', language='text')
        match = re.search(r'resource_metadata\s*=\s*"([^"\s]+)"', header, re.I)
        resource_url = match.group(1) if match else 'https://api.suno.com/.well-known/oauth-protected-resource/mcp'
        st.subheader('1. 보호 리소스 정보')
        resource = metadata(resource_url)
        if resource is None and resource_url.endswith('/mcp'):
            resource = metadata('https://api.suno.com/.well-known/oauth-protected-resource')
        if resource:
            st.json({k:resource[k] for k in ('resource','authorization_servers','scopes_supported','bearer_methods_supported') if k in resource})
            servers = resource.get('authorization_servers', [])
            if not isinstance(servers, list) or not servers:
                st.warning('인증 서버 주소가 제공되지 않았습니다.')
            for issuer in servers[:3] if isinstance(servers,list) else []:
                if not isinstance(issuer,str) or not trusted(issuer):
                    st.warning('외부 인증 서버는 자동 조회하지 않습니다.')
                    st.write(issuer)
                    continue
                p = urlsplit(issuer)
                base = f'{p.scheme}://{p.netloc}'
                path = p.path.rstrip('/')
                candidates = [base+'/.well-known/oauth-authorization-server'+path, base+'/.well-known/openid-configuration'+path, issuer.rstrip('/')+'/.well-known/openid-configuration']
                st.subheader('2. 인증 서버 정보')
                auth = None
                for candidate in dict.fromkeys(candidates):
                    auth = metadata(candidate)
                    if auth:
                        break
                if not auth:
                    st.warning('인증 서버 메타데이터 조회 실패')
                    continue
                fields = ('issuer','authorization_endpoint','token_endpoint','registration_endpoint','grant_types_supported','response_types_supported','code_challenge_methods_supported','token_endpoint_auth_methods_supported','scopes_supported','client_id_metadata_document_supported')
                st.json({k:auth[k] for k in fields if k in auth})
                if auth.get('registration_endpoint'):
                    st.success('동적 클라이언트 등록 주소가 공개되어 있습니다. 실제 등록 허용 여부는 다음 단계에서 검증합니다.')
                else:
                    st.warning('동적 등록 주소가 표시되지 않습니다. 다른 클라이언트 등록 방식이 필요한지 확인해야 합니다.')
                st.write('PKCE S256 지원 표시:', '있음' if 'S256' in (auth.get('code_challenge_methods_supported') or []) else '확인되지 않음')
                st.info('공개 정보 조회 완료. OAuth 로그인이나 음악 생성 권한은 아직 검증하지 않았습니다.')
        else:
            st.warning('보호 리소스 정보를 가져오지 못했습니다.')
    except (requests.RequestException, ValueError, TypeError) as e:
        st.error('조회 오류: '+type(e).__name__)
st.caption('API 키와 비밀번호를 입력하지 마세요. 공개 메타데이터만 조회합니다.')

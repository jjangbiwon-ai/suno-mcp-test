import streamlit as st
import requests

URL = 'https://api.suno.com/mcp'
st.set_page_config(page_title='Suno MCP 연결 테스트', page_icon='🎵')
st.title('🎵 Suno MCP 연결 테스트')
st.info('1단계: 공식 서버 및 인증 요구 확인. 음악 생성이나 결제 요청은 보내지 않습니다.')
if st.button('수노 MCP 서버 연결 확인', type='primary'):
    try:
        payload = {'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'Music Video Maker Test','version':'1.0'}}}
        with requests.post(URL, json=payload, headers={'Accept':'application/json, text/event-stream'}, timeout=(10,20), allow_redirects=False, stream=True) as r:
            st.write(f'HTTP {r.status_code}')
            if r.status_code == 401:
                st.success('서버 응답 확인: 사용자 인증이 필요합니다. 아직 OAuth 인증은 완료되지 않았습니다.')
            elif r.status_code == 200:
                st.success('초기 연결 요청에 HTTP 200 응답. MCP 초기화 결과와 인증 상태는 추가 검증이 필요합니다.')
            elif r.status_code == 403:
                st.warning('접근 제한: 서버 정책 또는 인증 조건 확인이 필요합니다.')
            else:
                st.warning('추가 확인이 필요한 응답입니다.')
            st.write('인증 요구 헤더 (WWW-Authenticate)')
            st.code(r.headers.get('WWW-Authenticate', '없음'), language='text')
            st.write('응답 형식: ' + r.headers.get('Content-Type','없음'))
    except requests.RequestException as e:
        st.error('연결 실패: ' + type(e).__name__)
st.caption('이 테스트는 API 키, 비밀번호, 음악 생성 요청을 사용하지 않습니다.')

"""서버·단말기 설치 도우미 (12-07, 최종 제출물을 GPU PC·Raspberry Pi에서 풀어 설치하는 용도).

표준 라이브러리만 쓴다. 가상 환경을 만들기 전에도 돌아야 하기 때문이다. 셸 진입점(deploy/server/linux/*.sh,
deploy/server/windows/*.cmd, deploy/device/*.sh)이 Python 3.11~3.14를 찾은 뒤 `python -m ondevice_rag.install <명령>`으로
부른다. 받을 항목의 주소·SHA-256·크기는 deploy/install-manifest.json 한 곳에 있다. 안내 문서: deploy/server/INSTALL.md,
deploy/device/INSTALL.md.
"""

# PC Update Manager

Windows용 PC 정보 확인·선택 업데이트 프로그램입니다. 설치된 프로그램의 업데이트를 검사하고, 사용자가 선택한 항목만 순서대로 설치합니다.

## 다운로드

**[Windows x64 실행파일 다운로드](https://github.com/glasscola/PC-update/releases/download/v1.1.0/PCUpdateManager-v1.1.exe)**

[전체 릴리스 보기](https://github.com/glasscola/PC-update/releases/latest)

Python 설치 없이 실행할 수 있습니다. 업데이트에는 Microsoft 앱 설치 관리자에 포함된 WinGet과 인터넷 연결이 필요합니다. 기존 버전이 실행 중이면 트레이에서 **완전히 종료**한 뒤 새 버전을 실행하세요.

## 사용 방법

1. 실행 후 **지금 검사**를 누릅니다.
2. 원하는 프로그램의 체크박스를 선택합니다. 프로그램 아이콘과 현재·대상 버전을 함께 표시합니다.
3. **선택 항목 업데이트**를 누르고 확인창에서 대상과 안내를 확인합니다.
4. 동의 항목을 체크하면 하단의 **업데이트 시작** 버튼이 활성화됩니다.
5. 설치창·Windows 권한 요청이 나타나면 직접 확인합니다. 결과창과 설치 기록에 성공 여부, 실패 원인과 해결 방법을 표시합니다.

## 기능

- CPU·GPU·메인보드·메모리·저장장치·Windows 및 설치 드라이버 정보
- 설치된 데스크톱·Store/MSIX 프로그램 목록과 로컬 아이콘
- WinGet 지원 프로그램의 선택 업데이트와 설치 후 버전 확인
- 새 업데이트 알림, 같은 버전 중복 알림 방지, 항목별 제외
- 트레이 실행, 검사 주기, 로그인 자동 실행 설정
- 실패 원인·해결 방법·설치 응답 표시, 진단 ZIP 미리보기·저장

드라이버·BIOS는 현재 정보와 공식 제조사 도구·지원 페이지 연결을 제공합니다. 이 앱에서 직접 자동 설치하거나 최신 버전을 추정하지 않습니다. 로그는 PC에 저장하며 자동 전송하지 않습니다. 앱이 실행 중일 때만 검사하고, 자동으로 프로그램을 업데이트하지 않습니다. 아이콘을 찾지 못한 항목은 기본 아이콘으로 표시합니다.

## 1.1 변경 사항

- 확인창 크기와 관계없이 업데이트 시작 버튼이 하단에 보이도록 수정
- 프로그램 이름 앞에 PC의 실행파일·바로가기·Store 앱 아이콘 표시
- 실패 이유와 해결 방법을 결과 화면에 직접 표시하고 기존 실패 기록에도 적용

[상세 사용 설명서](docs/USAGE.md) · [변경 사항](docs/CHANGELOG-1.1.md) · [검증 범위](docs/VALIDATION.md)

## 소스 실행·테스트·빌드

Windows x64, Python 3.14 환경에서 확인했습니다. 실행 시 추가 Python 패키지는 필요 없습니다.

```powershell
python app.py
python app.py --demo
python -m unittest discover -p "test_*.py" -v
./build.ps1
```

빌드 도구는 `.build`에 내려받고 EXE는 `dist`에 생성합니다. `--demo`는 예시 데이터 미리보기이며 실제 설치를 하지 않습니다.

코드 서명 인증서는 포함하지 않았습니다. Python·Tcl/Tk·PyInstaller·zlib 관련 고지는 [licenses](licenses)에 포함했습니다. Microsoft·NVIDIA·Intel·AMD의 공식 제품은 아닙니다.

# 보안 안내

뷰어가 내 PC에서 건드리는 것, 생각한 위험과 막는 방법, 확인하지 못한 것을 적은 문서입니다.

앞부분은 쉬운 말로, 끝의 [기술 참고](#기술-참고)는 개발자용 표로 썼습니다. 2026년 12월 1일 기준입니다.

> **어떻게 점검했나**
>
> 외부 전문 기관의 보안 감사는 받지 않았습니다.
>
> AI 에이전트의 코드 검토, 자동 테스트, 자동 분석 도구로 점검했습니다.
> - 서버 코드(파이썬)는 Codex가 썼습니다.
> - 다른 에이전트인 Claude가 코드를 읽고, 공격을 흉내 낸 시험을 돌려 검토했습니다.
> - 찾은 문제는 Codex가 고쳤고, Claude가 같은 시험으로 다시 확인했습니다.
> - 화면 파일은 Claude가 써서, Claude의 다른 세션이 검토했습니다.
> - 그래서 화면 쪽은 서로 다른 에이전트의 검토가 아닙니다.
> - 파이썬 포함 ZIP을 만드는 스크립트와 워크플로는 Codex가 쓰고 시험했습니다.
> - Claude는 그 스크립트와 워크플로를 문서를 쓰며 읽어 대조했습니다.
>
> 이 문서는 이렇게 확인했다는 기록입니다. 문제가 없다는 보장은 아닙니다.

## 차례

1. [한눈에 보기](#한눈에-보기)
2. [뷰어가 건드리는 것](#뷰어가-건드리는-것)
3. [생각한 위험과 막는 방법](#생각한-위험과-막는-방법)
4. [검토에서 찾아 고친 것](#검토에서-찾아-고친-것)
5. [확인하지 못한 것과 한계](#확인하지-못한-것과-한계)
6. [문제를 알리는 방법](#문제를-알리는-방법)
7. [기술 참고](#기술-참고)

## 한눈에 보기

- 뷰어는 내 PC 안에서만 열리는 작은 웹 서버와 그 화면입니다.
- 서버는 `127.0.0.1`에만 열려, 다른 컴퓨터에서는 접속할 수 없습니다.
- 지키려는 것은 네 가지입니다.
  - 제거 기능이 엉뚱한 폴더를 지우지 않게 합니다.
  - 다른 웹사이트가 뷰어를 조종하거나 내 보유 목록을 읽지 못하게 합니다.
  - 사용자 이름 같은 개인정보가 오류 문구로 새지 않게 합니다.
  - 받은 배포판이 올린 것과 같은지 확인할 수 있게 합니다.
- 공개 전 검토에서 위험도 '낮음' 문제 4건을 찾아 고쳤고, 다시 시험했습니다.
- 높음·중간 문제는 찾지 못했습니다. 찾지 못했다고 해서 없다는 뜻은 아닙니다.
- 로그인 같은 잠금이 없어, 이 PC에서 실행 중인 다른 프로그램은 뷰어에 접속할 수 있습니다([한계](#확인하지-못한-것과-한계)).
- 파이썬 포함 ZIP에는 python.org의 공식 파이썬이 그대로 들어 있습니다.
- 그 ZIP은 깃허브가 공개된 절차로 만들어, SHA-256과 함께 올립니다([자세히](#4-받은-배포판이나-함께-든-파이썬이-바뀌었을-때)).

## 뷰어가 건드리는 것

**읽기만 하는 파일**
- 런처가 이 PC에 남긴 두 파일입니다. 동기화할 때 읽습니다.
  - `C:\ProgramData\Epic\EpicGamesLauncher\Data\Catalog\catcache.bin`
  - `C:\ProgramData\Epic\EpicGamesLauncher\VaultCache\FabLibrary\listings_v1.db`(읽기 전용 모드로 엽니다)
- 설치 폴더가 있는지 볼 때는 폴더 정보와, 경로 속 정션이 가리키는 위치만 읽습니다.

**읽고 쓰는 파일**
- `%USERPROFILE%\FabLibraryViewer\library_catalog.json` 하나입니다.
- 저장할 때는 같은 폴더에 임시 파일을 먼저 쓴 뒤 바꿔 끼웁니다.
- 그래서 저장 도중 꺼져도 원래 파일이 남습니다.

**지우는 것**
- 설치됨 탭에서 제거를 누르고 확인 창에서 한 번 더 누를 때만, 그 에셋의 설치 폴더를 지웁니다.
- 런처 보관 폴더(`VaultCache`) 바로 아래 폴더만 지울 수 있습니다.
- 보관 폴더를 정션으로 다른 곳에 옮겨 두었다면, 옮긴 곳 바로 아래 폴더입니다.
- 자세한 조건은 [제거가 거절하는 경우](#제거가-거절하는-경우)에 있습니다.

**여는 포트**
- `127.0.0.1:38765`를 엽니다. 이미 쓰이고 있으면 빈 포트를 골라 엽니다.

**밖으로 나가는 요청**
- 뷰어 서버는 Fab 공개 주소(`https://www.fab.com/i/...`)로만 요청을 보냅니다.
  - 동기화할 때: 제품 식별자를 담아 제품 정보를 요청합니다.
  - 동기화와 직접 가져오기 때: Fab의 태그 분류 목록을 요청합니다.
  - 요청에는 브라우저와 비슷한 User-Agent와 `Accept: application/json` 헤더만 붙습니다.
  - 쿠키, 카탈로그, 경로, 계정 정보는 보내지 않습니다.
  - Fab 서버가 다른 주소로 넘겨도(리디렉션) 따라가지 않습니다.
  - 다른 인터넷 요청과 마찬가지로 Fab은 요청을 보낸 IP 주소를 볼 수 있습니다.
- 브라우저는 썸네일을 `media.fab.com`, `cdn1.epicgames.com`에서만 불러옵니다.
- 썸네일을 불러올 때 뷰어 주소(리퍼러)는 보내지 않습니다.
- 카드와 직접 가져오기 창의 링크는 누를 때만 Fab 페이지나 런처의 라이브러리 화면을 엽니다.
- 폴더 열기는 누를 때만 탐색기를 엽니다.
- 시작할 때 기본 브라우저로 뷰어 주소를 엽니다.

## 생각한 위험과 막는 방법

### 1. 뷰어를 켜 둔 채 악성 웹 페이지를 열었을 때

**걱정한 것**
- 다른 웹사이트가 내 브라우저를 거쳐 뷰어에 요청을 보내는 것입니다.
- 그렇게 보유 목록을 읽거나, 태그를 바꾸거나, 에셋을 제거하게 할 수 있습니다.

**막는 방법**
- 뷰어는 자기 주소(`127.0.0.1:포트`, `localhost:포트`)로 온 요청만 받습니다.
  - 다른 도메인 이름으로 뷰어를 가리키는 공격(DNS 리바인딩)을 막기 위해서입니다.
- 다른 웹 페이지에서 온 요청은 읽기든 쓰기든 거절합니다.
  - 브라우저가 요청에 붙이는 출처 정보로 판단합니다.
- 바꾸는 요청은 JSON 형식만 받습니다. 그래서 다른 사이트가 폼 전송으로 보낼 수 없습니다.
- 다른 사이트가 뷰어 화면을 자기 페이지 안에 끼워 넣지 못하게 합니다.
  - 화면을 가려 클릭을 유도하는 공격을 막습니다.
- 제거는 확인 창에 보인 설치 경로와 저장된 경로가 정확히 같을 때만 진행합니다.

**확인한 것**
- 실제 브라우저(Edge)에서 다른 주소의 공격용 페이지를 열었습니다.
- 그 페이지에서 목록 읽기, JSON 요청, 폼 전송, 이미지 요청을 시도했고 모두 막혔습니다.
- 카탈로그 파일은 바뀌지 않았습니다.

### 2. Fab 정보나 붙여넣은 내용에 악성 문자열이 섞였을 때

**걱정한 것**
- 제품 이름이나 태그에 스크립트를 숨겨, 뷰어 화면에서 실행되게 하는 공격(XSS)입니다.
- 화면의 스크립트는 제거 기능까지 부를 수 있어서 가장 중요하게 봤습니다.
- 이상한 이미지 주소로 내 IP를 엿보는 것도 걱정했습니다.

**막는 방법**
- 화면에 넣는 모든 글자는 HTML로 해석되지 않게 바꿔(이스케이프) 넣습니다.
- 한 겹 더 막기 위해 브라우저 보안 정책(CSP)을 씁니다.
  - 페이지에 원래 있는 스크립트만 실행됩니다.
  - 이스케이프가 빠져도 글자 속 스크립트나 `onerror=` 같은 속성은 실행되지 않습니다.
  - 정책 값은 서버가 화면 파일을 보낼 때마다 그 파일에서 계산합니다.
  - 그래서 화면 파일을 고쳐도 정책이 어긋나지 않습니다.
- 썸네일은 `https://media.fab.com`, `https://cdn1.epicgames.com` 주소만 저장하고 그립니다.
  - 다른 주소는 버립니다.
- 제품 링크는 저장된 값을 쓰지 않고, 제품 식별자로 Fab 주소를 다시 만들어 씁니다.
- 직접 가져오기로는 설치 경로를 바꿀 수 없습니다.
- 붙여넣은 원문은 저장하지 않고, 입력 크기에 상한을 둡니다.

**확인한 것**
- 다음 자리에 스크립트를 넣었습니다.
  - 제목, 제작자, 카테고리, 태그, 내 태그, 모음집 이름, 설치 경로
  - 붙여넣은 내용, 주소의 `#` 뒷부분, 검색창
- 그다음 화면 곳곳을 열어 봤습니다.
  - 카드, 사이드바, 주황 목록, 직접 가져오기, 모음집 담기·관리, 설치됨 탭, 제거 확인 창
- 스크립트는 한 번도 실행되지 않았습니다.
- 이 확인은 화면 검사에 들어 있어, 화면을 고칠 때마다 다시 돌립니다.

### 3. 카탈로그 파일이 바뀌었을 때

**걱정한 것**
- 누군가 카탈로그 파일을 고쳐, 설치 경로를 다른 폴더나 네트워크 공유로 바꿔 두는 경우입니다.
- 그러면 제거가 엉뚱한 폴더를 지우거나, 폴더 열기가 다른 컴퓨터에 접속할 수 있습니다.
- 이 파일을 고칠 수 있다면 이미 이 PC에 쓰기 권한이 있는 셈입니다.
- 그래도 피해가 커지지 않게 막았습니다.

**막는 방법**
- 설치 경로는 이 PC의 로컬 드라이브 경로(`C:\...` 형태)만 받습니다.
- 다음 경로는 파일을 건드리기 전에 거절합니다.
  - 네트워크 공유(`\\서버\...`)
  - 장치 경로(`\\?\`, `\\.\`)
  - 연결된 네트워크 드라이브, SUBST 드라이브
- 경로 중간의 정션은 가리키는 곳이 이 PC의 로컬 드라이브일 때만 따라갑니다.
  - 네트워크 등을 가리키는 정션은 그 너머를 조회하기 전에 거절합니다.
  - 심볼릭 링크는 가리키는 곳을 읽지도 않고 거절합니다.
- 제거는 런처 보관 폴더(`VaultCache`) 바로 아래 폴더만 지웁니다.
  - 이 기준 폴더는 코드에 고정돼 있어, 카탈로그로 바꿀 수 없습니다.
  - 보관 폴더가 로컬 드라이브를 가리키는 정션이면, 그 정션이 가리키는 폴더를 보관 폴더로 봅니다.
- 다음 경우는 지우지 않습니다.
  - 런처의 `FabLibrary` 폴더
  - 다른 제품과 함께 쓰는 폴더
  - 카탈로그 파일이 든 폴더
  - 설치 폴더 자신이 링크나 정션인 경우
  - `manifest` 파일과 `data` 폴더가 없는 폴더
- 폴더 열기는 대상이 폴더일 때만 탐색기로 엽니다. 실행 파일 경로는 열지 않습니다.
- 화면에 보내기 전에 썸네일과 링크를 다시 검사합니다.

**확인한 것**
- 가짜 보관 폴더를 만들어 29가지 경우를 시험했습니다. 지우면 안 되는 경우는 모두 거절했습니다.
- 임시 폴더에 정션을 만들어 37가지 경우를 더 시험했습니다.
  - 보관 폴더를 정션으로 옮긴 경우, 보관 폴더 정션이 아무 폴더나 가리키는 경우
  - 설치 폴더 자신이 정션인 경우, 설치 폴더 안에 정션이 있는 경우
  - 네트워크 등을 가리키는 정션(가리키는 곳 6종 × 정션 위치 3곳)
  - 심볼릭 링크(흉내), 정션끼리 서로 가리키는 고리, 볼륨 이름(`\\?\Volume{…}`)으로 가리키는 정션
- 네트워크 경로로 파일에 접근한 횟수는 0이었습니다.
- 네트워크를 가리키는 정션 너머를 조회한 횟수도 0이었습니다.

### 4. 받은 배포판이나 함께 든 파이썬이 바뀌었을 때

**걱정한 것**
- 파이썬 포함 ZIP이나 그 안의 파이썬이 바뀌어, 다른 프로그램이 내 PC에서 실행되는 경우입니다.
- 뷰어 폴더에 다른 파일을 넣어, 뷰어 대신 그 파일이 실행되게 하는 경우도 생각했습니다.

**들어 있는 것**
- python.org가 내놓는 공식 Windows embeddable 배포판 3.14.10(64비트)을 그대로 넣습니다.
- 바꾼 파일은 `python314._pth` 하나입니다. 뷰어 폴더를 모듈 검색 경로에 더하는 한 줄을 붙였습니다.
- 그 밖에 뷰어 코드와 화면 파일, `open-viewer.bat`, 안내 문서와 그림, 라이선스 파일이 들어 있습니다.
- 테스트와 개발 도구는 넣지 않습니다.

**막는 방법**
- 빌드 스크립트(`tools/build_portable.py`)는 python.org에서 받은 파일의 SHA-256을 확인합니다.
  - 저장소에 적어 둔 값과 다르면 배포판을 만들지 않습니다.
- 배포판은 깃허브 Actions가 공개된 워크플로(`.github/workflows/release.yml`)로 만듭니다.
  - 올릴 때마다 만들고, 파이썬이 PATH에 없는 Windows 환경에서 실행해 봅니다.
  - `v`로 시작하는 태그일 때만, 그 시험을 통과한 파일을 Releases에 올립니다.
  - 만들고 시험하는 단계는 저장소를 읽기만 할 수 있습니다.
  - 릴리스에 파일을 올리는 마지막 작업만 쓰기 권한을 받습니다.
  - 워크플로가 쓰는 깃허브 공식 액션은 커밋 해시로 고정했습니다.
- 릴리스에는 ZIP과 함께 그 SHA-256 파일이 올라갑니다.
  - 이미 올린 파일과 내용이 다르면, 덮어쓰지 않고 멈춥니다.
- `open-viewer.bat`은 자기 폴더의 `python\python.exe`를 정해진 경로로 실행합니다.
- 함께 든 파이썬은 격리 모드로 돕니다.
  - `PYTHONPATH` 같은 환경 변수를 읽지 않습니다.
  - 표준 모듈은 함께 든 파이썬에서 먼저 찾습니다.

**확인한 것**
- 함께 든 `python.exe`, `pythonw.exe`, `python314.dll`의 Windows 디지털 서명은 유효했습니다.
  - 서명자는 Python Software Foundation이었습니다.
  - 이 PC에서 같은 스크립트로 만든 시험판으로 확인했습니다.
  - Codex는 `python.exe`를, Claude는 세 파일 모두를 확인했습니다.
- Codex는 시험판을 한글·공백이 든 경로에 풀고, `python`·`py`가 없는 환경에서 뷰어를 띄웠습니다.
  - 응답의 보안 헤더를 확인했고, 함께 든 파이썬으로 자동 테스트 전체도 통과했습니다.
- Claude는 시험판의 뷰어 폴더에 `json.py`를 넣어 봤습니다.
  - 함께 든 파이썬은 그 파일 대신 표준 모듈을 그대로 읽었습니다.
- 빌드의 안전장치(파이썬 해시가 다를 때, ZIP 속 위험한 이름과 링크)는 자동 테스트 4개로 확인합니다.
- Claude는 공개된 v0.2.0의 ZIP을 받아, SHA-256이 릴리스의 해시 파일과 같은 것을 확인했습니다.
- 그 릴리스는 깃허브 Actions의 Windows 실행 환경에서 파이썬 없이 실행하는 시험도 통과했습니다.

## 검토에서 찾아 고친 것

2026년 12월 공개 전 검토에서 찾은 문제입니다.

네 건 모두 위험도 '낮음'이며, 고친 뒤 같은 시험으로 다시 확인했습니다.

1. **네트워크 경로로 접속할 수 있었음**
   - 문제: 설치 경로가 네트워크 공유(`\\서버\폴더`)를 가리킬 수 있었습니다.
     - 카탈로그나 런처 파일에 그렇게 적힌 경우입니다.
     - 그러면 동기화나 폴더 열기 때, Windows가 그 서버에 로그인을 시도할 수 있었습니다.
     - 이때 Windows 계정의 인증 정보가 그 서버로 넘어갈 수 있습니다.
   - 위험도: 그 파일을 고칠 수 있어야 하는 조건이라 낮음으로 봤습니다.
   - 고친 것: 로컬 드라이브 경로만 받고, 나머지는 파일을 건드리기 전에 거절합니다.
   - 이 수정은 처음에 정션이 낀 경로를 모두 막았습니다.
     - 그래서 보관 폴더를 정션으로 옮긴 PC에서는, 설치된 에셋을 설치되지 않은 것으로 봤습니다.
     - 다시 고쳐, 지금은 로컬 드라이브를 가리키는 정션만 따라갑니다.
2. **Fab 요청이 다른 주소로 넘겨질 수 있었음**
   - 문제: Fab 서버가 다른 주소로 넘기면 그대로 따라갔습니다.
     - 그래서 제품 식별자가 Fab 밖으로 갈 수 있었습니다.
   - 고친 것: 리디렉션을 따르지 않습니다.
3. **썸네일 주소를 일부만 검사했음**
   - 문제: 런처 파일이나 Fab 응답에서 온 썸네일 주소는 검사하지 않았습니다.
     - 그래서 화면이 아무 서버의 이미지나 불러올 수 있었고, 그 서버는 내 IP를 볼 수 있었습니다.
   - 고친 것: 주소가 들어오는 모든 길과 화면으로 보낼 때, 두 이미지 주소만 남깁니다.
     - 브라우저 정책도 두 주소만 허용합니다.
4. **오류 문구에 사용자 이름이 든 경로가 실렸음**
   - 문제: 화면과 터미널의 오류에 `C:\Users\사용자이름\...` 같은 전체 경로가 나왔습니다.
     - 그 화면을 캡처해 공개 이슈에 올리면 사용자 이름이 드러날 수 있었습니다.
   - 고친 것: 화면의 오류에는 경로를 넣지 않습니다.
     - 터미널의 오류는 사용자 폴더 부분을 `%USERPROFILE%`로 가립니다.

**검토의 참고 항목 가운데 반영한 것**
- 브라우저 보안 정책(CSP)과 리퍼러 차단을 넣었습니다.
- 다른 웹 페이지의 읽기 요청도 거절합니다.
- 저장 도중 실패해도 원본이 남는지 보는 테스트를 넣었습니다.

**설계상 그대로 둔 것**
- 출처 정보가 없는 요청, 즉 브라우저가 아닌 이 PC의 프로그램이 보낸 요청은 받습니다.
- 다른 웹사이트도 뷰어의 포트 번호는 알아낼 수 있습니다.
  - 하지만 위의 검사 때문에 알아도 쓸 곳이 없습니다.
- 내 파이썬으로 실행할 때, `open-viewer.bat`은 받은 폴더 안의 파일을 먼저 찾습니다(아래 한계 참고).

## 확인하지 못한 것과 한계

- **외부 감사가 아닙니다.** AI 검토와 자동 시험이 놓친 문제가 있을 수 있습니다.
- **잠금이 없습니다.**
  - 로그인이나 비밀번호 같은 잠금이 없습니다.
  - 이 PC에서 실행 중인 다른 프로그램은 뷰어에 접속할 수 있습니다.
  - 접속하면 보유 목록을 읽거나 태그를 바꿀 수 있습니다.
  - 그런 프로그램은 카탈로그 파일도 직접 고칠 수 있어서 따로 막지 않았습니다.
  - 악성 프로그램이 이미 있는 PC는 이 도구로 지킬 수 없습니다.
- **제거는 실제 파일을 지웁니다.**
  - 확인과 삭제 사이에 폴더가 바뀌는 경우는 코드에서 막아 두었습니다.
  - 다만 그런 경합을 실제로 일으켜 시험하지는 못했습니다.
- **브라우저는 Edge에서만 시험했습니다.**
  - Chrome, Firefox에서는 공격용 페이지 시험을 하지 않았습니다.
- **실제 Fab 서버의 리디렉션이나 이상한 응답은 시험하지 않았습니다.**
  - 이 PC 안의 가짜 서버로만 시험했습니다.
- 공격 시험에서 폴더 열기는 기록만 했습니다. 실제로 탐색기를 띄우지는 않았습니다.
- 여러 사람이 쓰는 PC에서 런처 폴더(`C:\ProgramData\Epic`)의 권한은 확인하지 않았습니다.
- **일부 설치 위치는 설치되지 않은 것으로 봅니다.** 안전한 쪽으로 막은 결과입니다.
  - 이런 곳의 설치 폴더는 폴더 열기와 제거도 하지 않습니다.
  - 일부 암호화 디스크, RAM 디스크, 클라우드 가상 드라이브
    - Windows 장치 이름이 일반 디스크·CD와 다르기 때문입니다.
  - 경로에 심볼릭 링크가 낀 경우
    - 보관 폴더를 정션이 아닌 심볼릭 링크로 옮겼다면 여기에 해당합니다.
- **보관 폴더를 정션으로 옮긴 경우, 제거는 정션이 가리키는 폴더에서 일어납니다.**
  - 제거 확인 창에는 카탈로그에 저장된 경로(`…\VaultCache\폴더`)가 보입니다.
  - 실제로 지우는 위치(정션이 가리키는 곳)는 보이지 않습니다.
  - 보관 폴더 자리에 다른 폴더를 가리키는 정션이 있다고 합시다.
  - 그러면 그 폴더 바로 아래 폴더가 제거 대상이 될 수 있습니다.
  - 단, `manifest` 파일과 `data` 폴더를 가진 폴더만 해당합니다.
  - 그런 정션을 만들려면 런처 폴더에 쓰기 권한이 있어야 합니다.
  - 또 사용자가 그 항목의 제거를 확인해야 일어나는 일입니다.
- **정션은 임시 폴더 안에서만 시험했습니다.**
  - 만들어 본 정션은 두 가지뿐입니다.
    - 같은 드라이브(C:)를 가리키는 정션
    - 같은 드라이브를 볼륨 이름으로 가리키는 정션
  - Codex는 다른 물리 드라이브를 가리키는 실제 정션과 가상 볼륨에서는 실행해 보지 않았습니다.
  - Claude의 재검토도 마찬가지입니다.
- **심볼릭 링크는 실제로 만들어 시험하지 못했습니다.**
  - 이 PC 계정에는 심볼릭 링크를 만들 권한이 없습니다.
  - 그래서 정션을 심볼릭 링크처럼 보이게 꾸민 시험으로만 거절을 확인했습니다.
- 화면 정책은 인라인 스타일 속성은 허용합니다.
  - 썸네일이 없는 카드의 배경색에 쓰기 때문입니다. 스크립트는 허용하지 않습니다.
- **내 파이썬으로 실행할 때는 받은 폴더의 파일이 먼저 쓰입니다.**
  - `open-viewer.bat`이 받은 폴더에서 `python`을 먼저 찾습니다.
  - 파이썬도 그 폴더의 모듈을 먼저 읽습니다.
  - 받은 폴더에 `python.bat`이나 `.py` 파일 같은 다른 파일을 넣지 마세요.
  - 파이썬 포함 ZIP은 이와 다릅니다.
    - 함께 든 파이썬을 정해진 경로로 실행하고, 표준 모듈도 거기서 먼저 읽습니다.
  - 다만 `python` 폴더 안의 파일을 바꿀 수 있는 사람은 막지 못합니다.
- **함께 든 파이썬의 보안 수정은 새 릴리스로만 받습니다.**
  - 함께 든 파이썬은 저절로 업데이트되지 않습니다.
  - 파이썬에 보안 수정이 나오면 새 배포판을 만들어 올려야 하고, 사용자는 새로 받아야 합니다.
  - 3.14 계열의 공식 Windows 설치 파일은 2027년 10월(3.14.16)까지 나올 예정입니다([PEP 745](https://peps.python.org/pep-0745/)).
  - 그 뒤의 보안 수정은 소스로만 나오므로, 그때는 새 계열로 바꿔야 합니다.
- **`open-viewer.bat`과 뷰어 코드에는 디지털 서명이 없습니다.**
  - 받은 파일이 올린 것과 같은지는 릴리스의 SHA-256으로 확인합니다.
  - 서명을 확인한 것은 함께 든 `python.exe`, `pythonw.exe`, `python314.dll`입니다.
- 내려받은 ZIP에 Windows가 어떤 보안 경고를 띄우는지는 확인하지 못했습니다.
- 파이썬 포함 ZIP은 Windows 64비트(x64)용입니다. 32비트와 ARM64에서는 시험하지 않았습니다.
- **배포판으로 실제 런처가 있는 PC에서 동기화까지 해 본 사람은 아직 없습니다.**
  - 공개된 v0.2.0은 해시와 깃허브의 실행 시험까지만 확인했습니다.
- 배포판 빌드 스크립트와 릴리스 워크플로는 공격을 흉내 낸 검토를 하지 않았습니다.
- 공격 시험 스크립트와 화면 검사 도구는 공개 저장소에 올리지 않았습니다.
  - 공개 저장소에서 다시 돌려 볼 수 있는 것은 자동 테스트, 배포판 시험, CodeQL입니다.
- CodeQL 결과는 저장소 관리자만 볼 수 있어 이 문서에 적지 않았습니다.
- Python 3.10\~3.12에서는 돌려 보지 않았습니다.

## 문제를 알리는 방법

[SECURITY.md](../SECURITY.md)를 보세요. 보안 문제는 공개 Issue에 자세히 적지 말아 주세요.

## 기술 참고

### 요청 검사

`fab_library_viewer/server.py`가 모든 요청에 위에서부터 적용합니다.

| 검사 | 거절 조건 | 응답 |
|---|---|---|
| Host | `Host` 헤더가 하나가 아니거나 `127.0.0.1:<포트>`·`localhost:<포트>`가 아님 | 403 |
| GET의 출처 | `Sec-Fetch-Site: cross-site` | 403 |
| Origin | 있는데 하나가 아니거나 뷰어 자신이 아님(아래 참고) | 403 |
| POST 형식 | `Content-Type`이 `application/json` 하나가 아님 | 400 |
| POST 헤더 | 길이 헤더 중복, 전송 인코딩·압축 사용 | 400 |
| POST 크기 | 16 KiB 초과(직접 가져오기는 4 MiB) | 400 |
| Origin 없음 | 거절하지 않음(브라우저 밖의 로컬 프로그램) | — |
| CORS | 허용 헤더를 보내지 않음, `OPTIONS`는 지원하지 않음 | 501 |

- Origin이 뷰어 자신인지는 요청 종류에 따라 봅니다.
  - GET: 요청한 Host와 같은 주소인지
  - POST: 두 로컬 주소 중 하나인지

**입력 상한**
- 태그 100자, 모음집 이름 64자·최대 50개
- 요청 하나에 제품 ID 256개
- 저장하는 제품 정보 문자열 2,048자·목록 256개
- 연결 시간 제한 10초

**응답 뒤 연결 정리**
- 응답을 보낸 뒤에는 보내는 쪽을 먼저 닫습니다.
- 남은 요청 데이터는 최대 64 KiB, 0.25초까지 읽어 버린 뒤 연결을 닫습니다.
- 거절한 요청의 본문이 늦게 도착해도 응답이 사라지지 않게 하려는 것입니다.

### 응답 헤더

모든 응답(화면과 JSON)에 붙습니다.

| 헤더 | 값 | 목적 |
|---|---|---|
| `Content-Security-Policy` | 아래 정책 | 원래 있는 스크립트·스타일 블록만 허용, 이미지는 두 호스트만 |
| `X-Content-Type-Options` | `nosniff` | 응답을 다른 형식으로 해석하지 않게 |
| `Referrer-Policy` | `no-referrer` | 썸네일·링크 요청에 뷰어 주소를 보내지 않게 |
| `X-Frame-Options` | `DENY` | 다른 페이지 안에 끼워 넣기 금지 |
| `Cross-Origin-Resource-Policy` | `same-origin` | 다른 출처가 응답을 가져다 쓰지 못하게 |
| `Cache-Control` | `no-store` | 보유 목록을 캐시에 남기지 않게 |

화면의 정책:

```text
default-src 'none'; script-src 'sha256-…'; script-src-attr 'none'; style-src 'sha256-…';
style-src-attr 'unsafe-inline'; img-src https://media.fab.com https://cdn1.epicgames.com;
connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'
```

- `sha256-…` 값은 응답할 때마다 계산합니다.
  - 대상은 `web/index.html` 안의 속성 없는 `<script>`·`<style>` 블록입니다.
- 계산하기 전에 줄바꿈은 LF로 맞춥니다.
- 블록에 속성을 붙이면(`<script type="module">` 등) 해시가 계산되지 않아 그 블록은 막힙니다.
- JSON 응답에서는 스크립트와 스타일이 모두 `'none'`입니다.

### 제거가 거절하는 경우

| 경우 | 결과 코드 |
|---|---|
| 요청의 확인 경로가 저장된 경로와 다름 | `path_changed` |
| 로컬 드라이브 경로가 아님: 네트워크 공유, `\\?\`·`\\.\`, 연결된 네트워크 드라이브, SUBST | `unsafe_path` |
| 로컬 드라이브 경로가 아님: `CON` 같은 예약 이름, 끝이 점·공백, 대체 데이터 스트림 | `unsafe_path` |
| `VaultCache` 바로 아래가 아님(루트 자체, 두 단계 아래, `..`로 벗어남, 바깥 폴더) | `unsafe_path` |
| `FabLibrary` 폴더 | `unsafe_path` |
| 설치 폴더 자신이 링크·정션 | `unsafe_path` |
| 경로에 심볼릭 링크가 있음 | `unsafe_path` |
| 로컬 드라이브로 확인되지 않는 곳을 가리키는 정션이 있음(그 너머는 조회하지 않음) | `unsafe_path` |
| 정션이 32개를 넘거나 서로 가리키는 고리 | `unsafe_path` |
| `manifest` 파일과 `data` 폴더가 없음 | `unsafe_path` |
| 다른 제품이 같은 폴더나 그 안을 씀 | `unsafe_path` |
| 카탈로그 파일이 그 폴더 안에 있음 | `unsafe_path` |
| 설치 폴더 안의 링크·정션 | 링크만 지움, 대상은 남김 |

- `VaultCache` 자신이나 그 위 폴더가 로컬 드라이브를 가리키는 정션이면, 정션을 따라간 실제 위치로 위 조건을 봅니다.
- 지우는 동안에는 그 실제 위치의 상위 폴더들을 이름 바꾸기·삭제가 안 되게 잡아 둡니다.

### 파이썬 포함 ZIP

`tools/build_portable.py`가 만들고, `.github/workflows/release.yml`이 깃허브에서 돌립니다.

- **함께 든 파이썬**: python.org 공식 Windows embeddable 배포판 3.14.10(amd64)
  - 받는 파일: `python-3.14.10-embed-amd64.zip`
- **받은 파일 확인**: SHA-256이 `PYTHON_SHA256`(`90905e64…4159`)과 다르면 빌드를 멈춥니다.
- **바꾼 파일**: `python314._pth`에 `..` 한 줄을 더해, 뷰어 폴더를 모듈 경로에 넣습니다.
- **ZIP 풀기 검사**: 다음은 쓰기 전에 거절합니다.
  - 폴더 밖으로 나가는 경로, 절대 경로, 장치 이름, `:`가 든 이름, 끝이 점·공백인 이름
  - 링크, 대소문자만 다른 이름, 파일·폴더 충돌
  - 크기 상한: 받는 파일 32 MiB, 풀린 내용 128 MiB
- **빌드와 시험**: 올릴 때와 풀 리퀘스트 때 `windows-2025`에서 빌드합니다.
  - PATH를 System32로 줄여 `python`·`py`가 없는지 확인한 뒤 실행합니다.
  - 한글·공백 경로에 풀기, `ctypes`·`sqlite3`·`ssl` 확인, 뷰어 기동
  - `/`와 `/api/catalog`의 응답 200과 보안 헤더 확인, 자동 테스트 전체
- **올리기**: `v…` 태그일 때만 별도 작업이 합니다.
  - 초안 생성 → ZIP과 `.sha256` 업로드 → 공개
  - 이미 있는 파일은 바이트가 같은지만 확인합니다.
- **권한**: 빌드·시험 작업은 `contents: read`, 올리기 작업만 `contents: write`입니다.
- **액션 고정**: 공식 액션 네 개를 커밋 해시로 고정했습니다.
  - `actions/checkout`, `actions/setup-python`
  - `actions/upload-artifact`, `actions/download-artifact`

### 보호 장치와 확인한 것

자동 테스트는 `tests/`의 133개 전부입니다(`test_viewer.py` 124개, `test_portable_build.py` 5개, `test_ci_diagnostics.py` 4개).

- 올릴 때마다 GitHub의 Windows 환경에서 Python 3.9, 3.13, 3.14로 돌립니다.
- 배포판도 올릴 때마다 만들어, 파이썬이 없는 환경에서 실행해 봅니다.
- 깃허브 작업이 실패하면 `tools/ci_diagnostics.py`가 오류 끝부분을 오류 표시로 남깁니다.
  - 이때 홈 경로는 `%USERPROFILE%`로 가립니다.
  - 이름에 token·secret 등이 든 환경 변수의 값과 GitHub 토큰은 `[redacted]`로 가립니다.
- 아래 '그 밖의 확인'은 공개 저장소에 올리지 않은 작업용 도구로 했습니다.

- **Host·Origin 검사, DNS 리바인딩, 다른 출처 GET 거절**
  - 자동 테스트: `test_bad_hosts_and_cross_site_origins_are_rejected`, `test_get_rejects_foreign_origin_or_cross_site_but_allows_navigation`, `test_occupied_default_port_uses_fallback_for_browser_host_and_origin`
  - 그 밖의 확인: Edge에서 다른 주소의 공격용 페이지(다른 사이트, 같은 사이트의 다른 포트)
- **JSON 본문, 중복 헤더, CORS 없음, 크기 제한**
  - 자동 테스트: `test_missing_content_type_and_non_json_body_are_rejected`, `test_duplicate_security_headers_are_rejected`, `test_unsupported_method_returns_json_without_cors`, `test_request_size_and_tag_validation_leave_file_unchanged`
  - 그 밖의 확인: 위조 요청 시험
- **응답 헤더와 CSP**
  - 자동 테스트: `test_catalog_shape_and_safe_headers`, `test_html_policy_authorizes_exact_inline_blocks_only`
  - 그 밖의 확인: 화면 검사 전체를 실제 서버와 같은 정책으로 돌려 정책 위반 0건
- **화면 이스케이프**
  - 자동 테스트: 없음(`tests/`에는 화면 시험이 없음)
  - 그 밖의 확인: 화면 검사의 보안 항목, 공격 시험
- **썸네일 주소**
  - 자동 테스트: `test_thumbnail_filter_covers_launcher_cache_and_automatic_enrichment`, `test_fab_response_discards_invalid_public_thumbnail_urls`, `test_catalog_response_drops_invalid_thumbnails_from_raw_saved_document`
  - 그 밖의 확인: 주소 표기 16가지
- **리디렉션 따르지 않음**
  - 자동 테스트: `test_fab_opener_never_dispatches_a_redirect`
  - 그 밖의 확인: 301·302·303·307·308
- **로컬 경로만 받음**
  - 자동 테스트: `test_import_rejects_nonlocal_paths_before_probing_new_and_saved_values`, `test_installation_exists_rejects_mapped_drive_without_filesystem_probe`, `test_open_and_removal_reject_nonlocal_saved_paths_before_any_probe`, `test_removal_does_not_probe_an_unrelated_nonlocal_installation`
  - 그 밖의 확인: 네트워크 경로 접근 0회
- **정션: 로컬 드라이브를 가리킬 때만 따라감, 그 밖의 정션은 너머를 조회하기 전에 거절**
  - 자동 테스트: `test_import_keeps_installation_below_relocated_vaultcache`, `test_open_and_remove_installation_below_relocated_vaultcache`, `test_network_junction_target_is_rejected_before_any_descendant_probe`, `test_junction_volume_guid_is_accepted_only_from_link_metadata`
  - 그 밖의 확인: 임시 폴더 정션으로 37가지, 네트워크를 가리키는 정션 너머 조회 0회
- **제거 범위**
  - 자동 테스트: `test_uninstall_refuses_root_outside_nested_protected_and_bad_structure`, `test_uninstall_refuses_target_junction_and_removes_nested_junction_only`, `test_uninstall_refuses_a_shared_installation_directory`, `test_uninstall_requires_the_current_exact_confirm_path_and_product`, `test_uninstall_rejects_foreign_origin_host_and_missing_content_type`
  - 그 밖의 확인: 가짜 보관 폴더로 29가지, 정션 37가지 중 제거 경우
- **폴더 열기**
  - 자동 테스트: `test_open_folder_uses_saved_directory_and_ignores_request_path`, `test_open_folder_missing_path_or_file_never_launches_a_file`, `test_open_folder_rejects_foreign_origin_host_and_missing_content_type`
  - 그 밖의 확인: 위 29가지·37가지에 포함
- **오류 문구의 경로**
  - 자동 테스트: `test_http_errors_do_not_expose_catalog_paths_or_nested_failure_paths`, `test_terminal_error_masks_native_quoted_and_forward_slash_home_paths`
  - 그 밖의 확인: 깨진 카탈로그로 오류 응답 확인
- **직접 가져오기**
  - 자동 테스트: `test_manual_size_origin_content_type_and_dangerous_urls`, `test_manual_import_fills_fields_and_preserves_private_state`
  - 그 밖의 확인: Fab 요청을 막은 상태에서 썸네일·설치 경로 시험
- **런처 파일 읽기 전용, 원자적 저장**
  - 자동 테스트: `test_sqlite_connection_is_read_only`, `test_import_counts_uuid_join_and_read_only_source`, `test_atomic_save_keeps_original_and_cleans_staging_after_fsync_or_replace_errors`
  - 그 밖의 확인: —
- **배포판: 파이썬 해시 확인, ZIP 풀기 검사**
  - 자동 테스트: `test_mismatched_python_digest_never_creates_an_output_directory`, `test_zip_rejects_unsafe_names_and_links_before_writing_any_file`, `test_zip_rejects_case_aliases_and_file_directory_collisions`, `test_zip_copies_regular_nested_files_into_the_fresh_root`
  - 그 밖의 확인: 시험판의 서명 확인, `json.py` 끼워 넣기 시험
- **응답 뒤 연결 정리(최대 64 KiB, 0.25초)**
  - 자동 테스트: `test_socket_shutdown_sends_fin_before_bounded_discard`, `test_socket_shutdown_deadline_does_not_restart_when_bytes_arrive`
  - 그 밖의 확인: —
- **깃허브 실패 기록의 경로·비밀 값 가림**
  - 자동 테스트: `test_success_keeps_output_and_emits_no_error_annotations`, `test_unittest_failures_are_separate_and_redacted`, `test_non_test_failure_keeps_final_output_within_size_limit`, `test_many_unittest_failures_leave_room_for_runner_annotation`
  - 그 밖의 확인: —

**정적 분석(GitHub CodeQL)**
- `.github/workflows/codeql.yml`이 Python과 JavaScript를 분석하도록 설정돼 있습니다.
- 올릴 때, 풀 리퀘스트 때, 매주 한 번 돕니다.

# Fab Library Viewer

![tests](https://github.com/Soboro13/fab-library-viewer/actions/workflows/tests.yml/badge.svg)

에픽게임즈 런처에 쌓인 내 Fab 에셋을 엔진 버전·스타일·종류로 걸러 보고, 내 태그와 모음집으로 정리하는 로컬 뷰어입니다.

![14초 시연(반복). 왼쪽에 검색·엔진 버전·모음집·분류 구역, 오른쪽에 에셋 카드 2열이 있는 첫 화면에서 197개가 보인다. 내 프로젝트 엔진 버전을 UE 5.5로 고르면 156개로, 스타일 '판타지'를 고르면 56개로 줄어든다. 필터를 지우고 '캐릭터 후보' 모음집을 누르면 담긴 6개만 보이고, 마지막으로 설치됨 탭에서 이 PC에 설치된 12개와 경로·용량을 본다](docs/images/demo.gif)

에픽 런처의 Fab 라이브러리는 카테고리로만 걸러 볼 수 있습니다.

내 엔진 버전에서 쓸 수 있는지, 어떤 스타일인지는 제품을 하나씩 열어 봐야 알 수 있었습니다.

이 뷰어는 런처가 이 PC에 남긴 보유 목록을 Fab 공개 정보로 채워, 한 화면에서 여러 조건으로 거릅니다.

## 시작하기

필요한 것: Windows, 에픽게임즈 런처(Fab 에셋을 보유한 계정). 파이썬은 설치하지 않아도 됩니다.

1. [Releases](https://github.com/Soboro13/fab-library-viewer/releases/latest)에서 `…-windows.zip`으로 끝나는 파일을 받아 압축을 모두 풉니다.
2. 풀린 폴더에서 `open-viewer.bat`을 더블클릭합니다. 브라우저에 뷰어가 열립니다.
3. 오른쪽 위 **동기화**를 누릅니다. 받는 동안에도 목록을 쓸 수 있습니다.
4. 다 쓰면 함께 열린 검은 터미널 창을 닫습니다.

Python 3.9 이상이 있다면 소스를 받아 실행해도 됩니다([사용 안내](docs/guide.md#내-파이썬으로-실행하기)).

## 할 수 있는 일

- 엔진 버전, 스타일, 종류, 제작자 등으로 거르고 제목·제작자·태그·메모로 검색하기
- 카드 제목을 눌러 설명·미리보기·평점·라이선스를 보고 메모 남기기
- 카드에 내 태그를 붙이고 그 태그로 거르기
- 에셋을 모음집에 담아 두고 모음집별로 보기, 목록을 Markdown·CSV로 내보내기
- 설치됨 탭에서 설치 위치와 용량을 보고, 폴더를 열거나 제거하기
- 카드에서 Fab 제품 페이지나 런처의 라이브러리 화면 열기

<p align="center"><a href="docs/images/filters.jpg"><img src="docs/images/filters.jpg" width="32%" alt="엔진 버전 5.5와 스타일 '판타지'로 거른 화면"></a>
<a href="docs/images/collections.jpg"><img src="docs/images/collections.jpg" width="32%" alt="'캐릭터 후보' 모음집을 보면서 카드의 모음집 담기 목록을 연 화면"></a>
<a href="docs/images/installed.jpg"><img src="docs/images/installed.jpg" width="32%" alt="설치됨 탭. 설치 경로와 용량, 폴더 열기와 제거 버튼"></a></p>

## 알아 둘 점

- Epic Games와 관련 없는 비공식 도구입니다. Fab 쪽이 바뀌면 동기화가 멈출 수 있습니다.
- 제거는 설치 폴더의 파일을 실제로 지웁니다. 런처에서 다시 설치할 수 있습니다.
- 설치(내려받기)는 하지 못합니다. 대신 런처의 라이브러리 화면을 열어 줍니다.
- 뷰어를 두 개 띄우지 마세요. 이미 열려 있으면 브라우저 탭만 다시 여세요.
- 자세한 사용법은 [사용 안내](docs/guide.md)에, 점검한 것과 확인하지 못한 것은 [보안 안내](docs/security.md)에 있습니다.

## 써 보고 알려 주기

- 써 보는 순서는 [테스트해 주시는 분께](docs/guide.md#테스트해-주시는-분께)에 있습니다.
- [Issues](https://github.com/Soboro13/fab-library-viewer/issues)에서 **New issue**를 누르고 '써 본 후기·막힌 곳' 또는 '오류 신고' 양식을 골라 주세요.
- 이슈는 공개되니 오류 문구 속 사용자 이름은 지워 주세요.

## 만든 방법과 라이선스

- Soboro13이 문제를 정의하고 방향과 화면 구성을 정했으며, 직접 써 보며 확인했습니다.
- 조사, 구현, 테스트는 AI 에이전트 Claude와 Codex가 맡았습니다([만든 방법](docs/guide.md#만든-방법)).
- [MIT 라이선스](LICENSE)입니다. ZIP에 든 파이썬은 PSF 라이선스(`python\LICENSE.txt`)를 따릅니다.
- 스크린샷 속 썸네일은 각 제작자의 것입니다.
- Fab·Unreal Engine·Epic Games는 Epic Games, Inc.의 상표입니다.

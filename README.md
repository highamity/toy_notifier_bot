# 종로구 장난감도서관 대여 감시 봇 (QNAP TS-251, Docker)

종로구육아종합지원센터 장난감도서관의 장난감 대여 상태를 주기적으로 감시하여, **대여중인 장난감이 '대여가능'으로 변경되면 텔레그램으로 즉시 알림**을 보내주는 봇입니다.

- **원하는 물품 자유 추가**: 보행기뿐만 아니라 고유번호(예: `JR02269`) 또는 물품명(예: `아가보행기1`)으로 어떤 장난감이든 등록 가능
- **지점 정보 자동 식별**: 해당 장난감이 **명륜점, 창신점, 옥인점** 중 어느 지점 물품인지 자동 식별하여 표시
- **검색 결과 페이지네이션**: `/검색` 결과를 10건씩 보여주고 `◀ 이전` / `다음 ▶` 버튼으로 전체 결과를 넘겨볼 수 있음
- **제품 사진 + 상세 정보**: 검색 결과 물품명 옆 `📄 상세` 링크를 누르면 제품 사진과 분류·연령·수령방법·반납예정일을 바로 확인
- **즉시 검증 및 상태 안내**: 등록 시 지점, 제품명, 분류, 현재 상태(대여중/반납예정일/대여가능)를 즉시 조회하여 회신
- **주기 설정 가능**: `/주기 <분>` 명령어로 감시 주기(기본 2시간/120분)를 채팅방별로 실시간 변경
- **초경량 설계**: 무거운 브라우저 없이 가벼운 HTTP 통신으로 동작하여 TS-251 NAS(셀러론/저전력)에 최적화 (메모리 20~30MB 수준)

---

## 명령어 안내

명령어는 `/명령어` 또는 `!명령어` 형태 모두 지원합니다.

| 명령어 | 설명 | 예시 |
|--------|------|------|
| `/추가 <물품명 또는 고유번호>` | 감시할 장난감 등록 (물품명/현재상태 즉시 안내) | `/추가 아가보행기1` 또는 `/추가 JR02269` |
| `/검색 <물품명>` | 장난감도서관 물품 및 현재 대여 가능 여부 검색 | `/검색 보행기` |
| `/목록` | 현재 감시 중인 장난감 목록 및 최근 상태 확인 | `/목록` |
| `/상태` | 등록된 모든 장난감의 실시간 상태 즉시 조회 | `/상태` |
| `/주기 <분>` | 감시 주기 변경 (기본값: 120분 - 2시간) | `/주기 120` 또는 `/주기 60` |
| `/삭제 [고유번호]` | 감시 목록에서 장난감 삭제 (인자 없이 실행 시 선택 버튼 표시) | `/삭제 JR02269` 또는 `/삭제` |
| `/도움말` | 사용법 및 도움말 표시 | `/도움말` |

하단 고정 키보드(`!상태`, `!주기`, `!삭제`, `!도움말`)가 제공되어 모바일에서도 한 줄 터치로 간편하게 상태 조회 및 삭제를 실행할 수 있습니다. `!삭제` 버튼을 누르면 등록된 장난감 목록이 인라인 버튼으로 표시되어 터치 한 번으로 삭제할 수 있습니다.

`/검색` 결과는 10건씩 표시되며 `◀ 이전` / `다음 ▶` 버튼으로 페이지를 넘길 수 있습니다. 각 결과의 물품명 옆에 있는 **`📄 상세` 링크**를 누르면 **제품 사진과 상세 정보**(분류·연령·수령방법·반납예정일)가 봇과의 1:1 채팅으로 전송됩니다. (그룹방에서 링크를 눌러도 상세 정보는 봇과의 개인 채팅으로 도착합니다.) 검색 결과는 10분간 유효하며, 만료된 뒤 링크를 누르면 `/검색`을 다시 실행하라는 안내가 표시됩니다.

---

## 장난감 고유번호 확인 방법

1. [종로구육아종합지원센터 장난감 검색 페이지](https://www.jnccic.or.kr/main/main.php?categoryid=04&menuid=01&groupid=02) 접속
2. 지점 선택(예: 명륜점) 및 장난감 검색
3. 원하는 장난감의 상세보기를 누르거나 클릭했을 때 URL 또는 링크에 표시되는 코드(예: `JR02269`)가 고유번호입니다.
   - 예: 명륜점 아가보행기1 ➔ `JR02269`

---

## 텔레그램 봇 생성 (BotFather)

1. 텔레그램에서 [@BotFather](https://t.me/BotFather) 검색 후 대화 시작
2. `/newbot` 입력하여 새 봇 생성 (이름 및 username 설정)
3. 발급된 **API Token** 복사
4. 그룹방에서 `!추가`, `!목록` 등 일반 텍스트 명령어도 받으려면:
   - BotFather에서 `/setprivacy` ➔ 생성한 봇 선택 ➔ `Disable` 설정

---

## QNAP TS-251 NAS에서 실행 (Docker)

기존 `gifticon_archive_bot`, `telegram_notice_bot`과 동일한 방식으로 배포합니다.

```bash
cd toy_notifier_bot

# 1. 이미지 빌드
docker build -t toy-notifier-bot .

# 2. 컨테이너 실행
docker run -d --name toy-notifier-bot \
  --restart unless-stopped \
  -e TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN_HERE" \
  -e CHECK_INTERVAL_MINUTES=120 \
  -v /share/Container/toy_bot_data:/data \
  toy-notifier-bot
```

### 컨테이너 업데이트 시

```bash
cd toy_notifier_bot
docker build -t toy-notifier-bot .
docker stop toy-notifier-bot
docker rm toy-notifier-bot
docker run -d --name toy-notifier-bot \
  --restart unless-stopped \
  -e TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN_HERE" \
  -e CHECK_INTERVAL_MINUTES=120 \
  -v /share/Container/toy_bot_data:/data \
  toy-notifier-bot
```

---

## 로컬 테스트 방법 (Windows)

```bash
cd toy_notifier_bot
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env

# .env 파일에 TELEGRAM_BOT_TOKEN 입력 후 실행
python bot.py
```

---

## 파일 구성

- `bot.py` : 텔레그램 봇 핸들러 및 백그라운드 상태 감시 워커
- `crawler.py` : 종로구 장난감도서관 실시간 상태 조회 및 파서
- `storage.py` : 감시 대상 물품 및 설정 SQLite 저장소
- `requirements.txt` : 파이썬 패키지 의존성
- `Dockerfile` : QNAP 배포용 경량 Docker 이미지
- `.env.example` : 환경 변수 예시

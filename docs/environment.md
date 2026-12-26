# ตัวแปรสภาพแวดล้อม (`.env`)

เอกสารนี้อธิบายตัวแปรทุกตัวใน [`.env.example`](../.env.example) ว่าตั้งไว้ทำอะไร ค่าเริ่มต้นคืออะไร และควรระวังอะไร

## ก่อนเริ่ม

- ตัวแปรทั้งหมดขึ้นต้นด้วย `CLAW_` ตัวแปรซ้อนใช้ `__` คั่น เช่น `CLAW_LLM__MODEL` คือ `llm.model`
  ข้อยกเว้นคือกลุ่ม **เสียงพูดเป็นข้อความ** ที่ใช้ชื่อ `QROQ_*` (ไม่มี `CLAW_`)
- **ติดตั้งด้วย `./install.sh` ไม่ต้องแก้ไฟล์นี้เอง** ตัวติดตั้งสร้าง `.env` ให้ (secret key สุ่ม, URL ของ Postgres, โหมดล็อกอินด้วยรหัสผ่าน)
  และ **จะไม่เขียนทับ `.env` ที่มีอยู่แล้ว** ตอนรัน `claw update` ยกเว้นบรรทัด `CLAW_SANDBOX__NETWORK` (ดู [Sandbox network](#sandbox-network-none-เป็นค่าเริ่มต้น))
- ตัวแปรที่เป็นบรรทัดขึ้นต้นด้วย `#` คือตัวเลือก: ถ้าไม่เปิดใช้ ระบบใช้ค่าเริ่มต้นในโค้ด
  ปล่อยไว้แบบนั้นจะทำให้ติดตั้งตามค่าเริ่มต้นใหม่ได้เมื่ออัปเดต ไม่ถูกตรึงไว้กับค่าเก่า
- ค่าที่ผู้ดูแลตั้งใน Control Plane (LLM providers, guardrails, OAuth apps ฯลฯ) มีผลเหนือค่าเหล่านี้ตอนแชต
- แก้ `.env` แล้วต้อง **restart** (`./scripts/claw restart`) ถึงจะมีผล
- เครื่องมือ `web_fetch` เปิดได้เฉพาะเว็บสาธารณะ และต่ออินเทอร์เน็ตโดยตรง **ไม่ใช้ `HTTP_PROXY`/`HTTPS_PROXY`**
  เพราะเมื่อผ่าน proxy ระบบจะตรวจไม่ได้ว่าปลายทางเป็นที่อยู่ภายในหรือไม่ เครื่องที่ออกเน็ตได้ทาง proxy เท่านั้นจะใช้เครื่องมือนี้ไม่ได้

### ตัวแปรที่ต้องตั้งเพื่อให้ใช้งานได้

| ตัวแปร | เหตุผล |
|---|---|
| `CLAW_SECRET_KEY` | ใช้ลงนามโทเคนล็อกอินและเข้ารหัสความลับในฐานข้อมูล |
| `CLAW_LLM__MODEL` และ `CLAW_LLM__API_KEY` | โมเดลเริ่มต้น (หรือตั้งผู้ให้บริการเองใน Control Plane แทน) |
| `CLAW_DATABASE_URL` | ต้องชี้ไปที่ Postgres ที่รันอยู่จริง |

ที่เหลือเป็นตัวเลือก

### ค่าที่ `.env.example` ต่างจากค่าเริ่มต้นในโค้ด

| ตัวแปร | ใน `.env.example` | ค่าเริ่มต้นในโค้ด |
|---|---|---|
| `CLAW_DATABASE_URL` | พอร์ต `5442` (docker compose map 5442→5432 เพื่อไม่ชน Postgres อื่นในเครื่อง) | พอร์ต `5432` |
| `CLAW_SANDBOX__TIMEOUT_SECONDS` | `120` | `90` |

---

## 1. ฐานข้อมูลและความปลอดภัยหลัก

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_DATABASE_URL` | `postgresql+asyncpg://claw:claw@localhost:5442/claw` | ที่อยู่ฐานข้อมูล ต้องตรงกับที่ Postgres รันอยู่จริง หากใช้ Postgres บนดิสก์ภายนอกต้องเปิดดิสก์ก่อน |
| `CLAW_AUTO_MIGRATE` | `true` | รัน Alembic migration อัตโนมัติตอนเริ่มระบบ แนะนำให้เปิดใน production |
| `CLAW_SECRET_KEY` | `change-me-32-bytes-random` | กุญแจหลักของระบบ **ต้องเปลี่ยนเป็นค่าสุ่มยาวๆ** ถ้าเปลี่ยนค่านี้ภายหลัง ผู้ใช้ทุกคนจะถูกบังคับล็อกอินใหม่ และความลับที่เข้ารหัสไว้ในฐานข้อมูล (API key ของ provider, connector) จะถอดรหัสไม่ได้ ควรสำรองค่านี้ไว้ |
| `CLAW_DEV_TOKEN` | `dev-token` | โทเคนคงที่สำหรับสคริปต์/ทดสอบ ใช้ได้เฉพาะเมื่อ `CLAW_AUTH_MODE=dev` |
| `CLAW_AUTH_MODE` | `dev` | `dev` ยอมรับ `CLAW_DEV_TOKEN` + อีเมล เป็นการยืนยันตัวตนด้วย (สะดวกตอนพัฒนา) ส่วน `password` ต้องล็อกอินเอาโทเคน JWT เท่านั้น **ตัวติดตั้งตั้งเป็น `password`** |
| `CLAW_OPEN_REGISTRATION` | `true` | เปิดให้ใครก็ได้สมัครเอง ตั้ง `false` เมื่อต้องการให้เฉพาะผู้ดูแลสร้างบัญชี |

> **ความเสี่ยง:** ในโหมด `dev` ใครรู้ `CLAW_DEV_TOKEN` จะระบุอีเมลของผู้ใช้คนใดก็ได้ (รวมถึงผู้ดูแล) แล้วเข้าระบบในฐานะคนนั้น
> เครื่องที่เปิดให้ผู้อื่นเข้าถึงต้องใช้ `CLAW_AUTH_MODE=password` และเปลี่ยน `CLAW_SECRET_KEY` เสมอ ในโหมด `password` บัญชีแรกที่สมัครจะเป็นผู้ดูแล

---

## 2. การล็อกอินด้วยบัญชีภายนอก (OIDC) และ URL สาธารณะ

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_PUBLIC_BASE_URL` | `http://localhost:8700` | URL สาธารณะของ API นี้ ใช้สร้าง redirect URI ของ OIDC เมื่ออยู่หลัง proxy/โดเมนจริง ให้ใส่ URL `https://…` จริง |
| `CLAW_WEB_BASE_URL` | `http://localhost:5173` | URL ของเว็บแอปที่จะพากลับมาหลังล็อกอิน และที่ใช้ในลิงก์ในอีเมล (เปิดใช้งานบัญชี, ตั้งรหัสผ่านใหม่) ถ้าตั้งแค่ `PUBLIC_BASE_URL` ระบบจะใช้ค่านั้นแทนให้ เพื่อไม่ให้อีเมลมีลิงก์ `localhost` |
| `CLAW_OIDC_GOOGLE_CLIENT_ID` / `_CLIENT_SECRET` | ว่าง | สร้าง OAuth client ที่ Google แล้วเพิ่ม redirect URI `<PUBLIC_BASE_URL>/api/auth/oidc/google/callback` เปิดใช้เมื่อตั้งครบทั้งคู่ |
| `CLAW_OIDC_MICROSOFT_CLIENT_ID` / `_CLIENT_SECRET` | ว่าง | Microsoft Entra ID redirect URI `<PUBLIC_BASE_URL>/api/auth/oidc/microsoft/callback` เปิดใช้เมื่อตั้งครบทั้งคู่ |
| `CLAW_OIDC_MICROSOFT_TENANT` | `common` | tenant ของ Microsoft `common` รับทุกองค์กร หรือใส่ tenant ID เพื่อจำกัด |
| `CLAW_TELEGRAM_BOT_TOKEN` | ว่าง | โทเคนบอท Telegram ช่อง Telegram จะเริ่มทำงานก็ต่อเมื่อตั้งค่านี้ |

---

## 3. โมเดล AI เริ่มต้น (LLM)

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_LLM__MODEL` | `anthropic/claude-sonnet-4-5` | โมเดลเริ่มต้น รองรับทุกโมเดลที่ LiteLLM รองรับ รูปแบบ `ผู้ให้บริการ/ชื่อโมเดล` |
| `CLAW_LLM__API_KEY` | ว่าง | API key ของผู้ให้บริการ ถ้าข้ามไป ให้ตั้ง provider ใน Control Plane → LLM Providers แทน |
| `CLAW_LLM__API_BASE` | ว่าง | endpoint ที่กำหนดเอง เช่น gateway ภายในหรือ OpenRouter ปล่อยว่างเพื่อใช้ค่าของผู้ให้บริการ |
| `CLAW_LLM__MAX_TOKENS` | `32768` (ปิดคอมเมนต์อยู่) | ขีดจำกัดความยาวคำตอบต่อการเรียกโมเดลหนึ่งครั้ง โมเดลแบบ reasoning ใช้โควตานี้กับการคิดที่ซ่อนอยู่ก่อนเขียนคำตอบ การตั้งต่ำเกินไปทำให้ตอบว่างเปล่า ขีดจำกัดของตัวโมเดลเองยังมีผลก่อนถ้าต่ำกว่า |
| `CLAW_LLM__MAX_RECOVERY_OUTPUT_TOKENS` | `65536` (ปิดคอมเมนต์อยู่) | เพดานที่ระบบจะเพิ่มโควตาข้างต้นเป็นสองเท่าเมื่อคำตอบถูกตัดกลางคัน (ลองใหม่ได้สูงสุด 2 ครั้ง) ใช้เฉพาะหลังจากถูกตัดจริง |
| `CLAW_LLM__MAX_TURN_SECONDS` | `600` (ปิดคอมเมนต์อยู่) | เวลาสูงสุดต่อหนึ่งตาของแชต ตรวจระหว่างขั้นตอน `0` = ไม่จำกัด กันโมเดลที่วนซ้ำขั้นตอนเดิมไม่ให้ทำงานนานเป็นสิบนาที |
| `CLAW_LLM__MAX_PARALLEL_READS` | `3` (ปิดคอมเมนต์อยู่) | จำนวน tool แบบอ่านอย่างเดียว (เปิดหน้าเว็บ อ่านไฟล์ ค้นคลังความรู้ และ tool ของ connector ที่ประกาศว่าอ่านอย่างเดียว) ที่รันพร้อมกันได้ต่อหนึ่งคำตอบของโมเดล ตั้งได้ 1-8 โดย `1` = รันทีละตัว การค้นเว็บแบบไม่มี API key ยังรันทีละครั้งเสมอ เพราะบริการค้นหาจำกัดการใช้งาน |
| `CLAW_LLM__AUTO_CONTINUE_TURNS` | `true` (ปิดคอมเมนต์อยู่) | เมื่อแชตบนเว็บหมดเวลาหรือครบจำนวนขั้นตอนแต่งานยังคืบหน้า ระบบจะทำต่อเป็นงานเบื้องหลังภายใต้งบของ Control Plane → Background job policy `false` = หยุดแล้วให้ผู้ใช้สั่งต่อเอง |
| `CLAW_LLM__MAX_CONNECTOR_TOOL_CHARS` | `40000` (ปิดคอมเมนต์อยู่) | รายละเอียด tool ของ connector ถูกส่งซ้ำทุกครั้งที่เรียกโมเดล ถ้ารวมกันเกินค่านี้ (จำนวนตัวอักษร) connector ที่ใหญ่ที่สุดจะแสดงแค่ชื่อ tool แล้วให้โมเดลโหลดเฉพาะที่ต้องใช้ `0` = ส่งทั้งหมดเสมอ |

---

## 4. Browser automation

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_BROWSER__ENABLED` | `false` | เปิดเบราว์เซอร์ฝั่ง server ให้เอเจนต์ใช้ ต้องติดตั้งก่อน: `uv pip install playwright && playwright install chromium` |
| `CLAW_BROWSER__HEADLESS` | `true` | รันแบบไม่แสดงหน้าต่าง |

เบราว์เซอร์ของผู้ใช้เอง (extension บน Chrome) ตั้งด้วย `CLAW_BROWSER__CLIENT_EXTENSION_ENABLED=true`
(ไม่อยู่ใน `.env.example`)

---

## 5. Sandbox สำหรับรันคำสั่ง

คำสั่ง shell ของเอเจนต์รันใน Docker container ชั่วคราว (`docker run --rm`) ที่เมานต์ workspace ของผู้ใช้ไว้ที่ `/workspace`
สร้าง image ก่อนใช้งานครั้งแรก:

```bash
docker build -f docker/sandbox.Dockerfile -t claw-sandbox:latest .
```

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_SANDBOX__ENABLED` | `true` | `false` = รันคำสั่งเป็น process ธรรมดาบนเครื่อง **ไม่มีการแยกตัว** ใช้เฉพาะตอนพัฒนา |
| `CLAW_SANDBOX__IMAGE` | `claw-sandbox:latest` | image ที่มีเครื่องมือเอกสาร (reportlab, python-docx, python-pptx, openpyxl, pandas, zip/unzip) |
| `CLAW_SANDBOX__CPU_LIMIT` | `1.0` | จำนวน CPU ต่อคำสั่ง |
| `CLAW_SANDBOX__MEMORY_LIMIT` | `1g` | หน่วยความจำต่อคำสั่ง |
| `CLAW_SANDBOX__NETWORK` | `none` | `none` (ค่าเริ่มต้น) = ไม่มีอินเทอร์เน็ต และเข้าถึงบริการบนเครื่อง host ไม่ได้ ใช้ได้เฉพาะสิ่งที่ติดตั้งไว้ใน image `bridge` = มีอินเทอร์เน็ตและเข้าถึงพอร์ตบน host ได้ (pip install เพิ่มได้ ทุกคำสั่งมี audit log) |
| `CLAW_SANDBOX__TIMEOUT_SECONDS` | `120` | เวลาสูงสุดต่อหนึ่งคำสั่ง เกินแล้วถูกฆ่า (ค่าเริ่มต้นในโค้ดคือ 90) |

> คำสั่งที่ค้นทั้งระบบไฟล์ เช่น `find /` หรือ `grep -r … /` ถูกปฏิเสธโดยอัตโนมัติ และให้ค้นใน `/workspace` แทน

#### Sandbox network: `none` เป็นค่าเริ่มต้น

ตั้งแต่ patch นี้ sandbox ไม่มีเครือข่าย ทั้งค่าเริ่มต้นในโค้ด (`claw/config.py`, `sbot/config.py`), `.env.example`,
`.env` ที่ `install.sh` สร้างใหม่ และ `docker-compose.prod.yml` เป็น `none` ทั้งหมด
แพ็กเกจที่ agent เคย `pip install`/`apt install` ตอนรัน (matplotlib, tesseract + ภาษาไทย, ffmpeg ฯลฯ) ถูกติดตั้งไว้ใน
`docker/sandbox.Dockerfile` แล้ว

เครื่องที่อัปเดตจากเวอร์ชันเก่า `.env` มักเขียน `CLAW_SANDBOX__NETWORK=bridge` ไว้ชัด ๆ ซึ่งชนะค่าเริ่มต้น จึงมีตัวย้ายค่าให้อัตโนมัติ
(`python -m claw.sandbox.network_migration`):

- `claw update` เรียกหลัง `uv sync` และ `scripts/claw-serve.sh` เรียกทุกครั้งก่อนสตาร์ต (`--quiet`)
  ต้องมีที่ serve ด้วย เพราะ `claw update` รอบแรกที่ดึง patch นี้ยังรัน `scripts/claw` ตัวเก่าอยู่
  `install.sh` ก็เรียกเมื่อเจอ `.env` เดิม
- เปลี่ยนทุกบรรทัด `CLAW_SANDBOX__NETWORK=` ที่ยังไม่เป็น `none` ให้เป็น `none` ถ้าไม่มีบรรทัดนี้ก็เพิ่มให้
  สำรองไฟล์เดิมเป็น `.env.bak-YYYYmmdd-HHMMSS-sandbox-network` (สิทธิ์ไฟล์เดิม เช่น 600) แล้วพิมพ์แจ้ง 1 บรรทัด
  รันซ้ำได้ ถ้าเป็น `none` อยู่แล้วจะไม่ทำอะไร
- **ไม่ต้องการให้ย้าย:** ต่อท้ายบรรทัดด้วย `# claw:keep-network` เช่น `CLAW_SANDBOX__NETWORK=bridge  # claw:keep-network`
- ตรวจก่อนโดยไม่เขียนไฟล์: `uv run python -m claw.sandbox.network_migration .env --check`

`none` ต้องใช้ image ที่ build ใหม่ `claw update` จะ build `claw-sandbox:latest` ใหม่เมื่อ `docker/sandbox.Dockerfile` เปลี่ยน
หรือเมื่อ image ที่มีอยู่ขาดความสามารถ offline ข้อใดข้อหนึ่ง และตอนสตาร์ต แอปจะตรวจ image ในเบื้องหลัง
ถ้าไม่ครบจะ log คำเตือน `Sandbox self-check (network=none): …` พร้อมคำสั่ง build (แอปยังทำงานต่อ ไม่ล้ม)

รายการความสามารถ offline อยู่ที่เดียวคือ `claw/sandbox/capabilities.py` ได้แก่ เอกสาร (PDF/Word/Excel/PowerPoint),
Poppler (`pdftoppm`/`pdftotext`), OCR ด้วย tesseract + `pytesseract` (ไทย/อังกฤษ), RapidOCR พร้อม model ใน image
(อ่านอังกฤษ/จีน ไม่รองรับไทย), OpenCV headless, SVG → PNG (CairoSVG, `rsvg-convert`), ฟอนต์ไทย TLWG, pythainlp
และ uharfbuzz รวมถึง ffmpeg การตรวจแยกบอกว่าขาด Python package, executable, model/data หรือโฟลเดอร์ที่เขียนไม่ได้
และรันภายใต้ network=none กับ hardening เดียวกับคำสั่งจริง ตรวจเองได้ด้วย

```bash
uv run python -m claw.sandbox.capabilities claw-sandbox:latest
CLAW_SANDBOX_TEST_IMAGE=claw-sandbox:latest uv run pytest tests/test_sandbox_offline_image.py   # ทดสอบงานจริงใน image
```

เมื่อ network เป็น `none` คำอธิบาย `exec` และ system prompt จะบอก agent ว่าไม่มี internet และให้ใช้แพ็กเกจที่ติดตั้งไว้
คำสั่งที่ต้องใช้เครือข่าย (`pip`/`apt-get`/`npm install`, `playwright install`, `git clone` จาก URL) ถูกปฏิเสธก่อนรันพร้อมคำแนะนำ
(`pip install --no-index` จากไฟล์ในเครื่องและ `git clone` จาก path ในเครื่องยังทำได้)
Playwright/Chromium ไม่ได้อยู่ใน sandbox image: การใช้เบราว์เซอร์ทำผ่าน browser tool ฝั่ง host
ส่วน HTML → ภาพใน sandbox ใช้ weasyprint (HTML → PDF) แล้ว `pdftoppm` หรือ PyMuPDF (PDF → PNG)

**ย้อนกลับ:** คัดลอกไฟล์ `.env.bak-…-sandbox-network` กลับเป็น `.env` หรือแก้เป็น
`CLAW_SANDBOX__NETWORK=bridge  # claw:keep-network` แล้ว `./scripts/claw restart`
(ต้องมี marker ไม่อย่างนั้นสตาร์ตครั้งถัดไปจะเปลี่ยนกลับเป็น `none`)

Docker Compose (`docker-compose.prod.yml`) ไม่ผ่านตัวย้ายค่านี้: ถ้า `.env` ของ compose ตั้ง `bridge` ไว้ ต้องแก้เอง
และ build image ใหม่ด้วย `docker build -f docker/sandbox.Dockerfile -t claw-sandbox:latest .`

#### Sandbox image สำเร็จรูปจาก Harbor (`CLAW_SANDBOX__REGISTRY`)

image ของ sandbox ใหญ่ (ราว 2.5 GB) การ build เองตอน `claw update` จึงใช้เวลานาน
CI (`.github/workflows/sandbox-image.yml`) build `docker/sandbox.Dockerfile` ครั้งเดียว ทดสอบ image ตัวนั้นแบบ offline
แล้วเผยแพร่ที่ `registry.softnix.co.th/privateclaw/claw-sandbox:df-<hash>`
`<hash>` คือ 12 ตัวแรกของ sha256 ของไฟล์ Dockerfile (Dockerfile ไม่ได้ COPY อะไรจาก repo จึงเป็นตัวกำหนดเนื้อหา image ทั้งหมด)
โค้ดแต่ละ commit จึงรู้เองว่าต้องใช้ image ตัวไหน และถ้า Dockerfile ไม่เปลี่ยนก็ไม่มีอะไรต้องดึงใหม่

| ค่า | ความหมาย |
|---|---|
| `CLAW_SANDBOX__REGISTRY=` (ว่าง, ค่าเริ่มต้น) | build เองในเครื่องเหมือนเดิม |
| `CLAW_SANDBOX__REGISTRY=registry.softnix.co.th/privateclaw` | `claw update` และ `install.sh` ดึง image ที่ตรงกับ Dockerfile ก่อน ถ้าดึงไม่ได้จึง build เอง |

ลำดับที่ `python -m claw.sandbox.image_source pull` ทำ: `docker pull` → ตรวจ image ที่ดึงมาด้วยตัวตรวจความพร้อม
(ภายใต้ network=none และ hardening เดียวกับคำสั่งจริง) → ผ่านแล้วจึง `docker tag` เป็นชื่อที่บริการใช้ (`CLAW_SANDBOX__IMAGE`)
image ที่ดึงมาแต่ไม่ผ่านการตรวจจะไม่ถูกนำไปแทนตัวเดิม ตัวบริการเองไม่ดึง image เลย (`--pull=never`)
exit code: 0 สำเร็จ, 5 ไม่ได้ตั้ง registry, 6 ดึงไม่ได้, 7 image ที่ดึงมาไม่พร้อม ทุกกรณีที่ไม่ใช่ 0 จะ build เองแทน

**ตั้งค่าครั้งแรก**
1. ผู้ดูแล Harbor สร้าง robot ใน project `privateclaw` สองตัว: ตัว push (Pull + Push) สำหรับ GitHub Actions
   และตัว pull (Pull อย่างเดียว) สำหรับเครื่องที่รันบริการ อย่าใช้บัญชี admin ของ Harbor
2. ใน Harbor (Policy → Tag Immutability) สร้างกฎ**ข้อเดียว**: repositories matching `claw-sandbox`, tags **excluding** `*-beta`
   ผลคือ `df-<hash>` แก้ไม่ได้ แต่ `df-<hash>-beta` เขียนทับได้เมื่อ CI รันซ้ำ อย่าเพิ่มกฎ `matching df-*` แยกอีกข้อ
   เพราะ Harbor ใช้กฎแต่ละข้อแยกกัน (ตรงข้อใดข้อหนึ่งก็ล็อก) กฎนั้นจะล็อก `-beta` ไปด้วย
   เปิด "Automatically scan images on push" แต่ยังไม่ต้องเปิด "Prevent vulnerable images from running"
   (ถ้าเปิด เครื่องจะดึงไม่ได้และกลับไป build เอง)
3. ตั้ง secrets ใน GitHub Environment `CICD`: `HARBOR_URL` (`registry.softnix.co.th` ไม่มี `https://`),
   `HARBOR_USERNAME`, `HARBOR_PASSWORD` (ของ robot ตัว push)
4. รัน workflow "Sandbox image" (Actions → Run workflow) หรือ push การแก้ Dockerfile เข้า `main`
   ต้องเห็นครบ 3 job: `build` → `test` → `promote`
5. บนเครื่องที่รันบริการ login ด้วย robot ตัว pull **ด้วย user เดียวกับที่รัน `claw update`**
   ใช้ชื่อเต็มตามที่ Harbor แสดงตอนสร้าง robot และใส่ใน single quote เพราะมี `$` เช่น
   `docker login registry.softnix.co.th -u 'robot$privateclaw+claw-sandbox-pull' --password-stdin`
6. ใส่ `CLAW_SANDBOX__REGISTRY=registry.softnix.co.th/privateclaw` ใน `.env` ที่บริการใช้ แล้ว `claw update`
   ตรวจด้วย `uv run python -m claw.sandbox.image_source tag` (ชื่อ tag ที่ต้องมีใน Harbor) และ
   `uv run python -m claw.sandbox.capabilities` (ต้องได้ exit 0)

image ใน CI ทำทั้ง `linux/amd64` และ `linux/arm64` แต่ทดสอบใน CI เฉพาะ amd64 ส่วน arm64 ถูกตรวจตอนดึงลงเครื่อง
(ตัวตรวจความพร้อม) ก่อนนำไปใช้ เครื่องที่ไม่มีอินเทอร์เน็ตหรือไม่มีสิทธิ์ Harbor ยัง build เองได้ตามเดิม
หรือรับไฟล์จาก `docker save` แล้ว `docker load` + `docker tag` เอง

ข้อควรรู้
- workflow เผยแพร่ได้เฉพาะจาก `main` ควรตั้ง Deployment branches ของ environment `CICD` ให้เป็น `main` เท่านั้นด้วย
  เพื่อไม่ให้ branch อื่นได้ secret ของ robot ตัว push
- ถ้า `claw update` รันระหว่างที่ CI ยัง build Dockerfile ใหม่ไม่เสร็จ เครื่องจะ build เองและใช้ตัวนั้นต่อไป
  (ตัวตรวจผ่าน จึงไม่ดึงซ้ำ) เมื่อ CI เสร็จแล้วสั่ง `uv run --no-sync python -m claw.sandbox.image_source pull` เพื่อเปลี่ยนเป็นตัวที่ผ่านเทสต์
- ต้องการ build เองแม้ตั้ง registry ไว้: เว้นค่า `CLAW_SANDBOX__REGISTRY` ให้ว่างชั่วคราว
- `install.sh --sandbox-registry ...` บนเครื่องที่มี `.env` อยู่แล้ว จะเพิ่มบรรทัดนี้ให้ถ้ายังไม่มี และไม่แก้ค่าที่มีอยู่

### Spreadsheet tool (GridCraft, `CLAW_SPREADSHEET_ENABLED`)

Agent สร้าง/แก้/อ่านไฟล์ `.xlsx` ด้วย tool `spreadsheet` ก่อน (ตัวเลขและสูตรคำนวณโดย engine ไม่ใช่โมเดล)
ถ้าปิดหรือยังไม่ได้ติดตั้ง จะใช้ Python (openpyxl/pandas) ใน sandbox แทน มีผลเฉพาะโหมด claw (sbot ไม่มี tool นี้)

**ติดตั้งและเปิดให้อัตโนมัติ ไม่ต้องรันอะไรเพิ่ม** ทั้ง `claw update` และ `install.sh`
- ดาวน์โหลด GridCraft ตาม version ที่ pin ไว้ (ตรวจ SHA-256) ลง `~/.softnix/claw/vendor/gridcraft/<version>`
  ถ้ามีอยู่แล้วและตรงกับ pin จะไม่ดาวน์โหลดซ้ำ
- ถ้า `.env` ยังไม่มี `CLAW_SPREADSHEET_ENABLED` (หรือเป็นบรรทัดว่าง/comment) จะเพิ่ม `CLAW_SPREADSHEET_ENABLED=true` ให้
  แล้ว `claw update` restart บริการต่อจากนั้น จึงใช้ได้ทันทีหลัง update รอบเดียว
- ค่าที่ตั้งไว้แล้วไม่ถูกเขียนทับ

**ปิดหรือข้าม**
| ต้องการ | ทำ |
|---|---|
| ไม่ใช้ tool นี้บนเครื่องนี้ | ใส่ `CLAW_SPREADSHEET_ENABLED=false` ใน `.env` (`claw update` จะไม่ดาวน์โหลดและไม่แตะ) |
| ติดตั้งใหม่แต่ไม่เอา | `./install.sh --no-spreadsheet` (เขียน `false` ลง `.env` ที่สร้างใหม่) |

- ต้องออก `github.com` ได้ตอน update (ตัวดาวน์โหลดมี timeout ไม่ค้าง) ส่วนตอนใช้งาน tool รันใน sandbox ที่ `network=none` ตามปกติ
- ดาวน์โหลดไม่สำเร็จ `claw update` ไม่ล้ม แต่แสดงคำเตือน และไม่เปิด tool (Agent ใช้ openpyxl) เครื่องที่ออกอินเทอร์เน็ตไม่ได้
  ควรตั้ง `false` เพื่อไม่ให้เห็นคำเตือนทุกครั้ง หรือคัดลอกโฟลเดอร์ vendor มาเอง
- ตรวจ: `~/.softnix/claw/vendor/gridcraft/0.14.2/linux-*/gridcraft-cli version` ต้องได้ `gridcraft-cli 0.14.2`
  และ `grep CLAW_SPREADSHEET_ENABLED .env` ต้องได้ `true`

### Project containers (โหมด Sbot)

ปิดอยู่เป็นค่าเริ่มต้น เปิดเมื่อต้องการให้ผู้ใช้รันโปรเจกต์ที่พัฒนาต่อเนื่องในคอนเทนเนอร์ของตัวเอง
สร้าง image ด้วย `docker build -f docker/developer.Dockerfile -t sbot-developer:latest .`

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_SANDBOX__PROJECTS_ENABLED` | `false` | เปิดฟีเจอร์ project containers |
| `CLAW_SANDBOX__PROJECT_DOCKER_ENABLED` | `false` | ให้แต่ละโปรเจกต์มี Docker daemon ของตัวเอง (ใช้ compose ได้) โดยรันคอนเทนเนอร์แบบ `--privileged` ซึ่งเป็นสิทธิ์สูง เปิดเฉพาะเมื่อจำเป็นและเชื่อถือผู้ใช้ |
| `CLAW_SANDBOX__PROJECT_INGRESS_DOMAIN` | ว่าง (ปิดคอมเมนต์) | โดเมนสำหรับเปิดแอปของโปรเจกต์สู่สาธารณะ แบบ wildcard subdomain ต่อผู้ใช้/โปรเจกต์ เช่น `apps.example.com` ต้องตั้ง wildcard DNS + TLS ก่อน แล้วเปิดสวิตช์ใน Control Plane → Project containers |
| `CLAW_SANDBOX__PROJECT_INGRESS_SCHEME` | `https` | `http` หรือ `https` |
| `CLAW_SANDBOX__PROJECT_INGRESS_PORT` | `8000` | พอร์ตคงที่ในคอนเทนเนอร์ที่ proxy ส่งต่อไป ต้องอยู่ในรายการพอร์ตของโปรเจกต์ |
| `CLAW_SANDBOX__PROJECT_NETWORK` | `sbot-project-ingress` | คำนำหน้าชื่อ Docker bridge แยกต่อโปรเจกต์ (ไม่ใช้เครือข่ายร่วม จึงแยกผู้ใช้ออกจากกัน) |
| `CLAW_SANDBOX__PROJECT_NETWORK_POOL` | `10.240.0.0/12` | ช่วง IP ส่วนตัวที่ใช้แบ่งเครือข่ายโปรเจกต์ **ต้องไม่ซ้อนกับเครือข่ายของเครื่องหรือ VPN** |
| `CLAW_SANDBOX__PROJECT_NETWORK_PREFIX` | `28` | ขนาด subnet ต่อโปรเจกต์ (ค่า 24–30) เล็กเพื่อไม่กินช่วง IP ที่ Docker ใช้ |
| `CLAW_SANDBOX__PROJECT_NETWORK_LIMIT` | `4096` | จำนวนเครือข่ายโปรเจกต์สูงสุด |
| `CLAW_SANDBOX__PROJECT_PROXY_CONTAINER` | ว่าง | ตั้งเฉพาะเมื่อคอนเทนเนอร์ของแอปมีชื่อ/hostname เอง ว่าง = ตรวจจับอัตโนมัติ |
| `CLAW_SANDBOX__PROJECT_INGRESS_WS_MAX_BYTES` | `1048576` | ขนาดข้อความ WebSocket สูงสุดที่ proxy ยอมรับ (ไบต์) |
| `CLAW_SANDBOX__PROJECT_INGRESS_MAX_CONNECTIONS` | `256` | จำนวนการเชื่อมต่อพร้อมกันทั้งระบบ |
| `CLAW_SANDBOX__PROJECT_INGRESS_MAX_CONNECTIONS_PER_PROJECT` | `32` | จำนวนการเชื่อมต่อพร้อมกันต่อโปรเจกต์ |

---

## 6. เสียงพูด

### เสียงเป็นข้อความ (ไมค์ในช่องพิมพ์)

ตัวแปรกลุ่มนี้ **ไม่มี `CLAW_`** ปุ่มไมค์จะปรากฏเมื่อตั้ง `QROQ_KEY`
(ชื่อ `QROQ` สะกดแบบนี้ตามที่โค้ดอ่านจริง)

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `QROQ_KEY` | ว่าง | API key (Groq Whisper หรือบริการที่ใช้รูปแบบ OpenAI `/audio/transcriptions`) |
| `QROQ_URL` | `https://api.groq.com/openai/v1` | endpoint ของบริการ |
| `QROQ_MODEL` | `whisper-large-v3` | โมเดลถอดเสียง |

### ข้อความเป็นเสียง (ปุ่มอ่านออกเสียง)

ตั้งแยกจาก LLM providers ใน Control Plane โดยสิ้นเชิง ใช้ได้กับ endpoint `/audio/speech` ที่เข้ากันกับ OpenAI
ถ้าไม่ตั้ง `CLAW_TTS__API_KEY` ปุ่มจะถูกซ่อน และ `/api/tts` ตอบ 503

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_TTS__API_BASE` | `https://api.openai.com/v1` | endpoint เช่น OpenRouter ใช้ `https://openrouter.ai/api/v1` |
| `CLAW_TTS__API_KEY` | ว่าง | สวิตช์เปิด/ปิดฟีเจอร์เพียงตัวเดียว |
| `CLAW_TTS__MODEL` | `tts-1` | โมเดลเสียง เช่น `openai/gpt-4o-mini-tts-2025-12-15` เมื่อใช้ OpenRouter |
| `CLAW_TTS__VOICE` | `alloy` | ชื่อเสียงพูด |

---

## 7. Log

แอปเขียน log แบบหมุนไฟล์ที่ `logs/claw.log` ด้วยสิทธิ์ `0600` (เฉพาะเจ้าของ)
ส่วน log ของตัวคุมบริการ (`claw.log` หรือ `journalctl` บน systemd) เก็บสิ่งที่พังก่อนระบบ log ถูกตั้งค่า

| ตัวแปร | ค่าเริ่มต้น | ความหมาย |
|---|---|---|
| `CLAW_LOG__LEVEL` | `INFO` | ระดับ log |
| `CLAW_LOG__FILE` | `logs/claw.log` | ไฟล์ log (ว่าง = ไม่เขียนไฟล์) |
| `CLAW_LOG__ROTATION` | `20 MB` | หมุนไฟล์เมื่อถึงขนาดนี้ หรือระบุช่วงเวลา เช่น `1 day` |
| `CLAW_LOG__RETENTION` | `14 days` | เก็บไฟล์เก่าไว้นานเท่านี้ ไฟล์ที่หมุนแล้วถูกบีบอัด |
| `CLAW_LOG__DIAGNOSE` | `false` | **ใช้เฉพาะดีบัก** เพิ่มค่าของทุกตัวแปรในทุกเฟรมของ traceback ซึ่งหมายถึง prompt, ข้อความ และ `CLAW_DATABASE_URL` (รวมรหัสผ่าน) จะลงไฟล์ log อย่าเปิดบนเครื่องที่ใช้ร่วมกันหรือ production |

---

## 8. ที่เก็บข้อมูลถาวร

ค่าเริ่มต้นเป็นพาธสัมพัทธ์ (`./workspaces`, `./knowledge`) เหมาะกับการพัฒนาในเครื่อง
ตัวติดตั้งและ Docker production ตั้งเป็นพาธเต็มให้

| ตัวแปร | ค่าเริ่มต้น | ความหมาย |
|---|---|---|
| `CLAW_WORKSPACES_ROOT` | `workspaces` | โฟลเดอร์ workspace ต่อผู้ใช้ (ไฟล์แนบและไฟล์ที่เอเจนต์สร้าง ซึ่งสะสมต่อไปเรื่อยๆ ควรวางบนดิสก์ที่มีที่ว่างพอ) |
| `CLAW_KNOWLEDGE_ROOT` | `knowledge` | ชุดไฟล์ฐานความรู้ (OKF bundles) หนึ่งโฟลเดอร์ต่อฐานความรู้ |
| `CLAW_BRANDING_ROOT` | `branding` | โลโก้ที่ผู้ดูแลอัปโหลด (สร้างอัตโนมัติ) |
| `CLAW_WORKSPACE__ENFORCE` | `false` | `false` คือ**สังเกตการณ์เท่านั้น** โควตาไม่บล็อกการเขียน (แค่บันทึก log ว่าจะบล็อกใคร) และงานเบื้องหลังไม่ย้ายหรือลบไฟล์ (แค่บันทึก log ว่าจะย้ายไฟล์ใดลงถังขยะและจะล้างถังขยะกี่รายการ) การอัปเดตระบบที่มีข้อมูลอยู่แล้วจึงไม่ย้ายไฟล์หรือบล็อกผู้ใช้เอง ตรวจ log แล้วค่อยตั้ง `true` หรือกด "Enforce limits" ที่ Control Plane `install.sh` เขียน `true` ให้การติดตั้งใหม่ |
| `CLAW_WORKSPACE__QUOTA_MB` | `2048` | ขนาดรวมสูงสุดของ workspace ต่อผู้ใช้ (MB, `0` = ไม่จำกัด) ตรวจก่อนเขียนไฟล์ (อัปโหลด, `write_file`, สร้างภาพ, ดาวน์โหลดจาก connector, คำสั่ง shell) คำสั่งเดียวอาจเกินโควตาไปได้ หลังจากนั้นจะเขียนเพิ่มไม่ได้จนกว่าจะมีที่ว่าง (คำสั่งลบ/ดูไฟล์ยังรันได้) ค่านี้เป็นค่าเริ่มต้น แก้สดได้ที่ Control Plane → Preferences → Workspace storage |
| `CLAW_WORKSPACE__QUOTA_FILES` | `50000` | จำนวนไฟล์สูงสุดต่อผู้ใช้ (`0` = ไม่จำกัด) แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__AI_RETENTION_DAYS` | `30` | อายุของไฟล์ที่เอเจนต์สร้าง (โซน AI ดูตารางด้านล่าง) นับจากเวลาแก้ไขล่าสุด เกินแล้วย้ายลงถังขยะ `0` = ไม่ย้าย แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__TMP_RETENTION_DAYS` | `7` | อายุของไฟล์ใน `.tmp/` เกินแล้วย้ายลงถังขยะ `0` = ไม่ย้าย แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__UPLOADS_RETENTION_DAYS` | `7` | อายุของไฟล์แนบใน `uploads/` (ยกเว้น `generated-*`) เกินแล้วย้ายลงถังขยะ `0` = ไม่ย้าย แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__TRASH_RETENTION_DAYS` | `30` | จำนวนวันที่ไฟล์อยู่ในถังขยะและกู้คืนได้ ก่อนถูกลบถาวรอัตโนมัติ (อย่างน้อย `1`) แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__TRASH_CAP_MB` | `1024` | ขนาดถังขยะสูงสุดต่อผู้ใช้ (MB) เกินแล้วลบถาวรรายการที่เก่าที่สุดก่อน `0` = ไม่จำกัด แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__PERMANENT_DELETE_ENABLED` | `true` | ให้ผู้ใช้ลบไฟล์ในถังขยะของตัวเองแบบถาวรได้ทันที แก้สดได้เช่นกัน |
| `CLAW_WORKSPACE__CLEANUP_ENABLED` | `true` | เปิด/ปิดงานเบื้องหลังที่ย้ายไฟล์หมดอายุและล้างถังขยะ แก้สดได้ที่ Control Plane |
| `CLAW_WORKSPACE__CLEANUP_INTERVAL_MINUTES` | `60` | ระยะห่างระหว่างรอบ (ตั้งได้เฉพาะใน `.env`) |
| `CLAW_WORKSPACE__SNAPSHOT_MAX_FILES` | `20000` | จำนวนไฟล์สูงสุดที่เอเจนต์ตรวจหาไฟล์ใหม่หลังรันคำสั่ง เกินแล้วข้ามการตรวจรอบนั้น ไฟล์ยังอยู่ แต่จะไม่ขึ้นเป็นปุ่มดาวน์โหลดอัตโนมัติ (ตั้งได้เฉพาะใน `.env`) |
| `CLAW_CONNECTORS__MAX_DOWNLOAD_BYTES` | `104857600` (100 MB) | ขนาดไฟล์สูงสุดที่เครื่องมือ `save_connector_file` จะคัดลอกจาก MCP connector (เช่น วิดีโอที่เรนเดอร์เสร็จ) มาไว้ใน workspace ของผู้ใช้ |

### พื้นที่ของผู้ใช้ ไฟล์ไหนถูกย้ายหรือลบเมื่อไหร่

ระบบดูแลไฟล์เองโดยผู้ใช้ไม่ต้องจัดการ ไฟล์ทุกไฟล์ใน workspace อยู่ในโซนหนึ่ง และโซนกำหนดอายุของไฟล์
อายุนับจากเวลาแก้ไขล่าสุด ไฟล์ที่เอเจนต์ยังแก้อยู่จึงไม่หมดอายุ

| โซน | ไฟล์ | อายุ (ค่าเริ่มต้น) |
|---|---|---|
| AI | ทุกอย่างที่เอเจนต์สร้าง เช่น ไฟล์ที่รากของ workspace, `outputs/`, `downloads/`, `browser/` และภาพที่สร้างจากระบบ (`uploads/generated-*`) | 30 วัน |
| ไฟล์แนบ | ไฟล์ที่ผู้ใช้แนบใน `uploads/` | 7 วัน |
| ชั่วคราว | `.tmp/` | 7 วัน |
| ระบบ | โฟลเดอร์ซ่อนอื่น (เช่น `.claw_skills/`), `skills/`, `blueprints/` | ไม่หมดอายุ |

- **ไฟล์หมดอายุถูกย้ายลงถังขยะ ไม่ถูกลบทันที** ผู้ใช้กู้คืนได้ที่หน้า Files ภายใน 30 วัน หลังจากนั้นระบบลบถาวรเอง
- **พื้นที่ดิสก์ต่อผู้ใช้มีขอบเขต** ไม่เกินโควตา workspace บวกเพดานถังขยะ (ค่าเริ่มต้น 2048 + 1024 MB) ถังขยะเต็มเมื่อไหร่ รายการที่เก่าที่สุดถูกลบถาวรก่อน
- **การกู้คืนเริ่มนับอายุใหม่** ไฟล์ที่กู้คืนได้เวลาแก้ไขเป็นตอนกู้คืน จึงไม่ถูกย้ายกลับลงถังขยะในรอบถัดไป เนื้อหาและสิทธิ์ของไฟล์คงเดิม
- **ลบแชตแล้วไฟล์ยังอยู่** ไฟล์ไม่ผูกกับแชต การลบแชตลบเฉพาะประวัติข้อความ ไฟล์ของแชตนั้นเดินตามอายุของโซนตามปกติ แชตที่อ้างถึงไฟล์ที่อยู่ในถังขยะแล้วจะแสดงให้กู้คืนได้
- **งานที่ยังรันอยู่ปกป้องไฟล์** ถ้าผู้ใช้มีงาน job หรือ mission ที่ยังไม่จบ ระบบข้ามโซน AI ของผู้ใช้คนนั้นในรอบนั้น ไฟล์ที่รอส่งไปยังเครื่องของผู้ใช้ (local delivery) ก็ไม่ถูกย้าย
- **โหมด Sbot ระวังกว่า** workspace ของ Sbot เป็นโฟลเดอร์โปรเจกต์ จึงมีแค่ `.tmp/` และไฟล์แนบใน `uploads/` ที่หมดอายุ ที่เหลือเป็นโซนระบบทั้งหมด
- **ระบบที่อัปเดตมาจะอยู่ในโหมดสังเกตการณ์ก่อน** ถ้า `.env` ไม่มี `CLAW_WORKSPACE__ENFORCE=true` โควตาจะไม่บล็อกใครและงานเบื้องหลังจะไม่ย้ายหรือลบอะไร แค่บันทึกใน log ว่า "จะ" ทำอะไร (ดูบรรทัด `Workspace cleanup would trash …`) ตรวจแล้วค่อยเปิด `Enforce limits` ที่ Control Plane → Preferences → Workspace storage การติดตั้งใหม่ด้วย `install.sh` บังคับใช้ตั้งแต่แรก
- **ภาพที่สร้างจากระบบมีเพดานของตัวเอง** ผู้ใช้หนึ่งคนเก็บ `uploads/generated-*` ได้ 200 ไฟล์ล่าสุด (`CLAW_IMAGE__MAX_STORED_PER_USER`) ภาพที่เกินถูกลบถาวรทันทีหลังสร้างภาพใหม่ ไม่ผ่านถังขยะ และใช้ทั้งในโหมดสังเกตการณ์
- **ลบบัญชีผู้ใช้แล้ว workspace และถังขยะของผู้ใช้คนนั้นถูกลบด้วย**
- **การติดตั้งแพ็กเกจ/`git clone`** เอเจนต์ถูกห้ามลงใน `/workspace` ต้องทำใน `/tmp` ของ container ซึ่งหายไปเมื่อคำสั่งจบ (ใน Sbot mode ไม่ใช้ข้อห้ามนี้ เพราะ workspace เป็นโฟลเดอร์โปรเจกต์)
- ถังขยะเก็บไว้นอก workspace ที่ `<CLAW_WORKSPACES_ROOT>/_file_lifecycle/` ระบบบันทึก `workspace_lifecycle` ใน audit log หนึ่งครั้งต่อผู้ใช้ต่อรอบที่มีการย้ายหรือลบ

---

## 9. Docker production เท่านั้น (`docker-compose.prod.yml`)

| ตัวแปร | ความหมาย |
|---|---|
| `CLAW_DATA_DIR` | พาธเต็มบนโฮสต์ที่เก็บข้อมูลถาวร ถูกเมานต์ที่ **พาธเดียวกัน** ในคอนเทนเนอร์ เพื่อให้ Docker daemon ของโฮสต์เมานต์ workspace เข้า sandbox ได้ถูกที่ (Docker-outside-of-Docker) สร้างก่อนใช้: `mkdir -p /srv/claw/data/workspaces /srv/claw/data/knowledge` |
| `POSTGRES_PASSWORD` | รหัสผ่าน Postgres ต้องตั้ง ไม่เช่นนั้น compose ไม่ยอมเริ่ม |

---

## 10. โหมด Sbot

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_SBOT_ENABLED` | `true` | เปิดโหมด Sbot ในแอปเดียวกัน ใช้ล็อกอิน, providers, นโยบาย และ connectors ร่วมกัน |
| `CLAW_SBOT_WORKSPACES_ROOT` | ว่าง (ปิดคอมเมนต์) | workspace ของ Sbot ค่าเริ่มต้นคือโฟลเดอร์พี่น้องของ `CLAW_WORKSPACES_ROOT` ห้ามเป็นโฟลเดอร์ลูก |
| `CLAW_BLUEPRINTS_ROOT` | `blueprints` | ที่เก็บ blueprint |

---

## 11. Semantic guardrails

ตรวจข้อความขาเข้า/ขาออกด้วยบริการภายนอกเพิ่มจากกฎ regex ปิดอยู่เป็นค่าเริ่มต้น เลือกใช้ได้ครั้งละหนึ่งผู้ให้บริการ
กฎและการตอบสนอง (monitor / warn / confirm / block) ตั้งใน Control Plane ส่วน key เก็บฝั่ง server เท่านั้น
รายละเอียด: [semantic-guardrails.md](semantic-guardrails.md)

| ตัวแปร | ค่าใน `.env.example` | ความหมาย |
|---|---|---|
| `CLAW_SEMANTIC_GUARDRAILS__PROVIDER` | `off` | `off`, `jev` หรือ `laya` |
| `CLAW_SEMANTIC_GUARDRAILS__JEV__API_KEY` | ว่าง | key ของ JEV |
| `CLAW_SEMANTIC_GUARDRAILS__JEV__ENDPOINT` | `https://api.typesafe.ai/v1/systemone` | ต้องเป็น HTTPS ไม่มี username/password, query หรือ fragment |
| `CLAW_SEMANTIC_GUARDRAILS__JEV__MODEL` | `jev-1.13.0` | ชื่อโมเดล |
| `CLAW_SEMANTIC_GUARDRAILS__LAYA__API_KEY` | ว่าง | key ของ Laya |
| `CLAW_SEMANTIC_GUARDRAILS__LAYA__ENDPOINT` | `https://genai.softnix.ai/laya/v1/decide` | เงื่อนไขเดียวกับ JEV |
| `CLAW_SEMANTIC_GUARDRAILS__LAYA__MODEL` | `iapp/openthai-systemone` | ชื่อโมเดล |
| `CLAW_SEMANTIC_GUARDRAILS__TIMEOUT_SECONDS` | `5` | เวลารอต่อคำขอ (0–30 วินาที) เกินแล้วปล่อยข้อความผ่าน (fail-open) เพื่อไม่ให้ผู้ใช้ติดค้าง |
| `CLAW_SEMANTIC_GUARDRAILS__AUTO_FALLBACK` | `true` | ถ้าผู้ให้บริการที่เลือกล้มเหลว (5xx, 429, auth, timeout) และอีกรายมี key อยู่ จะสลับไปใช้อีกรายอัตโนมัติ ตัวที่ล้มเหลวถูกข้ามไป 60 วินาที ตั้ง `false` เพื่อปิด |

ตัวแปรเพิ่มเติมที่ไม่อยู่ใน `.env.example`: `CLAW_SEMANTIC_GUARDRAILS__MAX_CHARS` (ความยาวข้อความสูงสุดที่ส่งตรวจ ค่าเริ่มต้น `8000`)
`CLAW_SEMANTIC_GUARDRAILS__MAX_CONCURRENT` (จำนวนคำขอตรวจพร้อมกัน ค่าเริ่มต้น `4`)
และ `CLAW_SEMANTIC_GUARDRAILS__ROUTING_MAX_CONCURRENT` (จำนวนคำขอเลือกโมเดลของ Auto พร้อมกัน ค่าเริ่มต้น `4` แยกจากช่องตรวจข้อความ เพื่อให้ข้อความ Auto จำนวนมากไม่แย่งช่องของการตรวจ input)

---

## ตัวแปรอื่นที่ตัวติดตั้งตั้งให้ แต่ไม่อยู่ใน `.env.example`

| ตัวแปร | ความหมาย |
|---|---|
| `CLAW_HOST` | ที่อยู่ที่แอปรับการเชื่อมต่อ (`0.0.0.0` = ทุกเครือข่าย) |
| `CLAW_PORT` | พอร์ตของแอป (ค่าเริ่มต้น `8700`) |

รายการตัวแปรทั้งหมดและค่าเริ่มต้นที่แท้จริงอยู่ใน [`claw/config.py`](../claw/config.py) (และ `sbot/config.py` สำหรับ sandbox/โปรเจกต์)
ทุกฟิลด์มีคอมเมนต์อธิบายอยู่ข้างๆ

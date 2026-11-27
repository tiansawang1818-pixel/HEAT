# HEAT runtime บน Hostless ภายใน shared pool

แพ็กสำหรับบัญชีที่มี Redis 0.2 vCPU / 256 MiB และ PostgreSQL ภายนอกบน Aiven ใช้ `infra/docker/hostless.Dockerfile` กับ Hostless file `infra/hostless/hostless.yaml` ให้แอปหนึ่งตัวมี CPU 0.3 / RAM 768 และหนึ่ง replica รวมกับ Redis เป็น CPU 0.5 / RAM 1024 ตาม entitlement ที่เคยตรวจ ต้องให้หน้า Review ยืนยันยอดรวม $0 และไม่เพิ่ม volume/card/credit ก่อนสร้างจริง ไม่มีการรับรองค่าใช้จ่ายจากไฟล์นี้เพียงอย่างเดียว

## โปรเซสและ persistence

`scripts/hostless_runtime.py` เริ่ม migrations ก่อน แล้วดูแล Next.js, FastAPI และ Celery worker ตัวเดียว (ฝัง Beat ด้วย `-B` และรับทั้งคิว `celery` และ `control`) รวม 3 โปรเซสใน container เดียว เดิมมี dispatcher แยกซึ่งกินแรมส่วนตัวราว 180 MB เพื่อรันงาน dispatch นาทีละครั้ง หลัง Hostless หยุดบริการเพราะแรมเต็ม (14 พ.ย. 12:59 UTC) จึงรวมเข้ากับ ingestion; tick ที่รอหลังงานยาวจะหมดอายุในคิว (`expires`) ไม่กองสะสม พอร์ตภายนอกเป็น Next.js ตาม `PORT` ที่ provider กำหนด (Hostless ส่ง 8000 ในการเปิดจริงครั้งแรก); API ฟังเฉพาะ loopback 18000 ใช้ generic proxy ที่ build ด้วย `API_INTERNAL_URL=http://127.0.0.1:18000` งาน admin ยังคงผ่าน App Router ที่ตรวจสิทธิ์ก่อน หาก provider กำหนดพอร์ตเว็บชนกับพอร์ต API ส่วนตัว ตัวเริ่มระบบปฏิเสธก่อนเปิดโปรเซส

FastAPI รันผ่าน gunicorn worker เดียว ที่ถูกรีไซเคิลทุก 250±50 requests เพื่อคุมแรม (worker โตราว 0.5 MB ต่อ request; ที่ 400 ร่วมกับงาน ingestion เคยชนเพดาน 768 MiB) ไม่ใช้ `--preload` เพราะ master จะถือสำเนาแอปเพิ่มราว 130 MB worker ที่ถูกรีไซเคิลจะข้ามรอบ `create_all`/`ensure_sources`/`seed_demo_data` เมื่อมีไฟล์ `API_BOOTSTRAP_MARKER` (`/tmp/heatshift/api-bootstrapped`) แล้ว เพราะรอบนั้นวิ่งไปฐานข้อมูลระยะไกลหลายรอบ ระหว่างนั้นไม่มี worker รับคำขอ ทำให้ proxy ตัดที่ราว 30 วินาที

นอกจากนับ request แล้ว worker ยังเช็กแรมตัวเองหลังทุก request ถ้าเกิน `API_RECYCLE_RSS_MB` (250 MB) จะส่ง SIGTERM ให้ตัวเองครั้งเดียว ให้ gunicorn เปลี่ยน worker แบบนุ่มนวล เพราะคำขอแผนที่และพื้นที่ไม่กี่ครั้งดันแรมขึ้นครั้งละ 30–50 MB จนเคยถึง 423 MB และทำให้คอนเทนเนอร์รีสตาร์ตซ้ำ (เพดานเดิม 280 MB ยังชนขีดจำกัดสองครั้งใน 13 พ.ย. 2026  โดยยังไม่รู้สาเหตุแน่ชัด จึงลดเหลือ 250 MB เพื่อเผื่อที่ว่างเพิ่มราว 30 MB)

ตัว supervisor (`scripts/hostless_runtime.py`) อ่าน anon memory ของ cgroup ทุก 2 วินาที ถ้าเกิน 88% ของเพดานจะส่ง SIGTERM ให้ API worker (ไม่เกินครั้งละ 30 วินาที) และพิมพ์ event `runtime.memory_relief` เพราะถ้าเคอร์เนล OOM kill โปรเซสใดโปรเซสหนึ่ง supervisor จะปิดทุกโปรเซสและ Hostless รีสตาร์ตทั้งคอนเทนเนอร์ (เว็บหายไปราว 1 นาทีเป็นหน้า 404) ส่วนการเปลี่ยน API worker ใช้เวลาไม่กี่วินาทีและ socket ยังเปิดอยู่

ถ้าแรมพุ่งเร็วกว่ารอบตรวจ 2 วินาที เคอร์เนลจะ OOM kill โปรเซสที่ใหญ่ที่สุด ซึ่งหลัง API worker เพิ่ง recycle อาจเป็นโปรเซสหลักของ Celery เดิม supervisor จะปิดทุกโปรเซสเมื่อโปรเซสระดับบนตัวใดตาย ทำให้ Hostless รีสตาร์ตทั้งคอนเทนเนอร์ (หน้า 404 ราว 1–2 นาที) ตอนนี้ supervisor สตาร์ตเฉพาะโปรเซสนั้นใหม่และพิมพ์ `runtime.child_restarted` ถ้าโปรเซสเดียวกันตายเกิน 3 ครั้งใน 10 นาทีจึงออกเพื่อให้โฮสต์รีสตาร์ต นอกจากนี้ API worker และ prefork child ของ ingestion ตั้ง `oom_score_adj` เป็น 1000 (`app/core/oom.py`) แต่ Hostless ตั้งทุกโปรเซสไว้ที่ 989 อยู่แล้ว ผลจึงน้อย `/api/system/runtime` รายงานค่านี้ใน `child_oom_score_adj` และแรมส่วนตัวของแต่ละโปรเซสใน `component_anon_bytes`

worker ใช้คลาส `app.core.gunicorn_worker.ApiWorker` ที่จำกัดการปิดแบบนุ่มนวลไว้ 3 วินาที (`--graceful-timeout 10` เป็นเพดานสำรอง) เพราะ gunicorn จะเริ่ม worker ใหม่หลังตัวเก่าปิดเสร็จ และช่อง `/api/events/stream` (SSE) ของเบราว์เซอร์ไม่เคยปิดเอง ทำให้ทุกการรีไซเคิลเคยค้าง 30 วินาที คำขอช่วงนั้นได้ 500 ที่ proxy

เมื่อโปรเซสใดหยุดแม้ exit code 0 ตัวดูแลหยุดกลุ่มที่เหลือและคืน nonzero เพื่อให้ platform restart ทั้งแอป ส่ง SIGTERM และรอ bounded grace ก่อน SIGKILL การทดสอบ child restart ไม่แทนการพิสูจน์ข้อมูลคิวครบหลัง abrupt crash

ข้อมูล/ประวัติ/สถานะงานอยู่ใน PostGIS และ Redis ภายนอก ไม่เปิด PostgreSQL/Redis ใน app filesystem ไม่ต้องมี paid volume Beat schedule, cache และ CA file อยู่ใน scratch `/tmp/heatshift` ซึ่งสร้างใหม่ได้หลัง restart; cursor และ distributed locks อยู่ใน backends ตามเดิม

## Runtime secrets

ตั้งผ่าน private runtime environment ของ Hostless ไม่ใส่ค่าจริงใน Git/build args/รายงาน:

- `DATABASE_URL`: logical database สำหรับ HEAT บน Aiven ใช้ role ที่จำกัดสิทธิ์ให้เหมาะสม
- `DATABASE_CA_PEM_BASE64`: base64 ของ project CA bundle ที่ดาวน์โหลดจาก service จริง ตัวเริ่มระบบ parse CA ก่อนใช้ แล้วบังคับ `sslmode=verify-full` พร้อม hostname verification ไม่เชื่อค่า `sslmode=require/disable` ใน URI
- `REDIS_URL`: `rediss://` ของ Hostless สำหรับ broker/results; ไม่รับ query overrides
- `AUTH_REDIS_URL`: `rediss://` สำหรับ session DB 2
- `AUTH_SESSION_SECRET`: secret สุ่มส่วนตัวอย่างน้อย 32 ตัวอักษร
- `APP_ORIGIN` และ `CORS_ORIGINS`: HTTPS URL จริงหลัง platform จัดสรร domain
- OIDC issuer/client/audience/JWKS/roles และ Earth Engine credentials เมื่อมีสิทธิ์จริง ห้ามสร้าง placeholder แล้วอ้างว่าใช้งานได้

ตัวเริ่มระบบบังคับ production/OIDC, ปิด demo/fixture ingestion, ล้าง legacy admin keys และจำกัด pool 2 / overflow 0 / timeout 10 ต่อ process หาก OIDC ยังไม่ครบ admin operations ยังคงปฏิเสธ และ production/data readiness ยัง blocked ตามจริง ไม่แก้ readiness ให้ผ่านเพื่อเปิด container

Health check ของ platform ใช้ `/api/health/live` ซึ่ง Next.js ตอบเองโดยไม่ proxy ไป API (เดิม proxy ไป API แล้ว probe หมดเวลาระหว่าง API worker รีไซเคิลหรือ CPU ไม่ว่าง จน Hostless kill คอนเทนเนอร์ที่ยังทำงานปกติ exit 137 วันที่ 18 พ.ย.) และไม่รอ DB เนื่องจาก [Hostless ให้เวลาแต่ละ probe 1 วินาที](https://docs.hostless.cloud/app/healthcheck) ส่วน `/api/health` ยังตรวจ DB, `/api/health/ready` ยังคืน 503 เมื่อ DB ใช้ไม่ได้ และ `/api/system/readiness`, data-readiness และ release audit ยังคงตรวจ configuration/ข้อมูล/SSO ห้ามใช้ platform Running แทนหลักฐานว่าข้อมูลจริงครบแล้ว

ตัวเริ่มระบบบันทึก phase ของ configuration/migrations/processes พร้อมระยะเวลาของ migrations และชื่อชนิดข้อผิดพลาดเท่านั้น ไม่บันทึก exception message, URI หรือ secrets เพื่อแยกปัญหาก่อน API เริ่มฟังพอร์ตได้

`GET /api/system/runtime` รายงาน cgroup CPU/RAM limits, memory ปัจจุบัน, OOM counters และสถานะโปรเซส โดยไม่เผย PID, env หรือ secrets เป็นการสังเกต ณ เวลาตรวจ ไม่ใช่ peak load หรือการรับรองบิลทั้งบัญชี

SSE ทำ synchronous database reads ผ่าน thread pool และคืน connection ก่อนส่ง frame เพื่อไม่ให้การรอ pool ขัดขวาง event loop/การปิดคำขออื่น Status APIs ใช้ window queries รวมแหล่งข้อมูล แทนการอ่าน 3 ครั้งต่อแหล่งข้อมูล ซึ่งลด round trips ระหว่าง Hostless กับ Aiven โดยไม่ cache วันที่สังเกตการณ์หรือข้าม validation

## ตรวจโดยไม่รันเซิร์ฟเวอร์ในเครื่องผู้ใช้

Unit tests ตรวจ TLS/CA, configuration ที่ไม่ปลอดภัย, process exit/shutdown และการไม่รายงานตัวเลขศูนย์แทนข้อมูลที่อ่านไม่ได้ การทดสอบ process ใช้ Python subprocess สั้น ๆ ไม่เปิด web/API/worker ในเครื่อง

`scripts/verify_hostless_runtime_ci.py` ปฏิเสธการรันนอก GitHub CI สร้าง image ใน CI ใช้ backends ชั่วคราวที่ปิด provider ทุกแหล่งแล้ว บังคับ CPU 0.3 / RAM 768 MiB / no swap / read-only root และ inject `PORT=8000` ตามพฤติกรรม Hostless จริง ตรวจหน้าเว็บ API admin gates SSE cgroup และ kill/restart โปรเซสจริง ตรวจ source checks เป็นศูนย์ก่อนจบ รายงาน artifact `heatshift-hostless-runtime-ci.json`

การตรวจเพิ่มคำขอเริ่มต้นพร้อมกัน 8 รายการขณะที่ SSE เปิดอยู่ภายใต้ cap เดียวกัน ใช้ HTTP เฉพาะ loopback ใน CI และ private Compose backends ที่จำกัดด้วย CI guards ไม่ใช้แทน TLS/ใบรับรอง/latency ของ Aiven–Hostless จริง หลังเปิดจริงต้องตรวจ certificate, source schedules/publication, bounded workload และ usage/quote จาก provider อีกครั้ง รวมถึงคิวและ backup/recovery ก่อน production release

log ของ Hostless เก็บไว้เฉพาะคอนเทนเนอร์ปัจจุบัน supervisor จึงเก็บเหตุการณ์ (`runtime.boot`, `runtime.started`, `runtime.child_exited`, `runtime.child_restarted`, `runtime.memory_relief`, `runtime.stopped` พร้อมชื่อ signal) 50 รายการล่าสุดไว้ใน Redis ที่คีย์ `heatshift:runtime:events` และ `/api/system/runtime` แสดงใน `recent_events` หลังเว็บดับจึงบอกได้ว่าโฮสต์สั่งหยุด (มี `SIGTERM`) หรือโปรเซสล้มเอง ส่วนแคชของ dashboard และ `/api/map/features` เก็บใน Redis ตาม generation ของข้อมูล API worker ที่เพิ่งรีไซเคิลจึงไม่ต้องคำนวณใหม่

แรมส่วนตัวของ Celery worker (โปรเซสหลักและ Beat) โตช้า ๆ จาก 264 MB (18 พ.ย.) เป็น 326 MB (27 พ.ย.) ทั้งที่ prefork child ถูกเปลี่ยนเมื่อเกิน 150 MB อยู่แล้ว supervisor จึงวัดแรมทั้ง tree ของ ingestion ทุก 60 วินาที ถ้าเกิน 340 MB จะส่ง SIGTERM ให้ worker ปิดแบบ warm shutdown (งานที่รันอยู่ทำต่อจนจบ งานที่ยังไม่ ack จะถูกส่งซ้ำ) แล้วเริ่มตัวใหม่ พร้อมบันทึก `runtime.ingestion_recycle` เว็บและ API ไม่สะดุด

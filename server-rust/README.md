# server-rust — ТЗ и ориентир для PR (бэкенд на Rust + очередь воркеров)

Эта папка зарезервирована под реализацию бэкенда на **Rust** взамен `server-python/` (референсная реализация на FastAPI).
Фронтенд (`../web/`) и агент-вычислитель (`../worker/worker.py`) уже готовы и должны работать с Rust-сервером без переписывания (или с минимальными согласованными правками в рамках PR).

---

## 1. Что нужно сделать в PR

1. Инициализировать Rust-проект в `server-rust/` (`Cargo.toml`, `src/`, `Dockerfile`, при необходимости SQL-миграции).
2. Реализовать весь HTTP API и отдачу статики из `../web/` (см. контракт ниже и эталон в `../server-python/app.py`).
3. Спроектировать и реализовать **надёжную очередь задач для воркеров** (подробнее в разделе 2).
4. Добавить `Dockerfile` (сборка с контекстом корня репо: `COPY web/ ./web/`) и сервис / профиль в корневом `docker-compose.yml` (или инструкции по переключению с `server-python` на `server-rust`).
5. Добавить интеграционный self-test (аналог `../server-python/selftest.py`), проверяющий весь цикл: регистрация -> апрув -> загрузка bag -> очередь -> claim/upload/finish воркером -> экспорт ORB-SLAM3 -> cancel/retry.

---

## 2. Очередь задач для воркеров — что важно учесть

В текущей Python-версии очередь сделана через `SELECT ... FOR UPDATE SKIP LOCKED` в PostgreSQL, но есть известные ограничения, которые стоит улучшить в Rust-реализации:

1. **Атомарное распределение без гонок**:
   - Несколько воркеров (`worker1`, `worker2`, ...) одновременно вызывают `POST /api/worker/claim`.
   - Если очередь на PostgreSQL — обязательно `FOR UPDATE SKIP LOCKED` (или Redis/NATS/внутренняя очередь, но тогда с гарантированной синхронизацией статусов в Postgres и восстановлением при рестарте сервера).
2. **Конфликт таймаутов (lease vs долгий расчёт)**:
   - Сейчас `server-python` считает задачу зависшей через `WORKER_TIMEOUT_MIN = 30` минут от `started_at`, хотя в `worker/worker.py` `CALIB_TIMEOUT_SEC = 3600` (60 минут). Если Kalibr считает 40 минут, другой воркер перехватит живую задачу!
   - **Что сделать:** добавить механизм **heartbeat / продления lease** (например, `POST /api/worker/tasks/{id}/heartbeat` или обновление `lease_until`) либо в том же PR доработать `worker/worker.py` с фоновым heartbeat, сохраняя совместимость со статусами в БД.
3. **Защита от запоздалых результатов (`cancel` и `retry`)**:
   - Отмена (`POST /api/calibrations/{id}/cancel`) переводит задачу в `canceled`, при этом контейнер Kalibr физически процесс не убивает.
   - При последующем `PUT /api/worker/tasks/{id}/file` сервер **обязан** проверить статус и вернуть `{"ok": false}` без записи файла, а `finish` для `canceled` должен игнорировать результат.
   - `retry` (`POST /api/calibrations/{id}/retry`) создаёт **новую запись** `calibrations` с новым `id`, чтобы доживающий старый воркер не перезаписал результат новой попытки.
4. **Приоритеты / справедливое планирование / ограничение очереди (по желанию, если просто)**:
   - Можно добавить индекс/сортировку по приоритету или корректный FIFO по `id`, а также отображение активных воркеров (`last_seen`) — но только если не ломает текущий UI в `../web/`.
5. **Graceful shutdown и стриминг больших файлов**:
   - `.bag` файлы могут весить до `MAX_UPLOAD_MB` (2048 МБ), файлы результатов — до 300 МБ.
   - В `axum` по умолчанию `DefaultBodyLimit` равен **2 МБ** — обязательно снять/увеличить лимит на роутах загрузки (`POST /api/datasets`, `POST /api/datasets/from_photos`, `PUT /api/worker/tasks/{id}/file`) и писать поток чанками на диск через `.part` с атомарным `rename`, не держа файл целиком в RAM!

---

## 3. Что ещё учесть при переносе с Python на Rust

### А. Главная сложность: `POST /api/datasets/from_photos` (сборка ROS1 `.bag`)
- В `server-python/app.py` используется `rosbags` (`Stores.ROS1_NOETIC`), которая пакует JPEG-кадры (с учётом `EXIF`-ориентации и натуральной сортировки имён `photo1, photo2, ..., photo10`) в `sensor_msgs/CompressedImage` на топик `/cam0/image_raw` в формате `#ROSBAG V2.0\n`.
- В Rust готового популярного крейта уровня `rosbags` с надёжной записью ROS1 bag v2.0 может не быть. Возможные решения:
  - Реализовать минимальный writer формата ROS1 bag v2.0 (header record, chunk/connection/message data records, index data records) и **обязательно** проверить сгенерированный `.bag` реальным `kalibr_calibrate_cameras` / `rosbag info` в контейнере `kalibr:latest`.
  - Либо вынести сборку фото → bag в отдельный лёгкий sidecar/CLI на базе `rosbags`, если бинарный формат ROS1 bag покажется избыточным для MVP.

### Б. Совместимость с фронтендом (`../web/`)
Фронтенд ожидает точные форматы ответов:
- **Ошибки**: JSON вида `{"detail": "Текст ошибки"}`! В `../web/app.js` строка 55 читает именно `data.detail`.
- **Авторизация**:
  - Cookie `session` (`HttpOnly; SameSite=Lax; Path=/; Max-Age=604800`).
  - Первый пользователь автоматически становится `role = "admin"`, `status = "active"`; все последующие — `role = "user"`, `status = "pending"`. Делать эту проверку атомарно в транзакции/блокировке БД, чтобы не было гонки при одновременной регистрации двух первых пользователей.
  - Для паролей: в `server-python` используется `pbkdf2$200000$<salt_hex>$<digest_hex>`. Если выбираете Argon2, учтите совместимость при переходе на существующей БД.
  - Проверку `X-Worker-Token` и HMAC-подписи cookie делать в constant-time.
- **Даты**: ISO-8601 UTC с суффиксом `Z` (например `2026-10-21T10:00:00Z`).
- **Валидация входа**:
  - `login`: `^[a-z0-9._-]{3,32}$` (приводится к lowercase + trim).
  - `password`: длина >= 6.
  - `.bag`: проверка магического префикса `#ROSBAG V2.0\n`.
  - `camera_model`: `pinhole-radtan` | `pinhole-equidistant`.
  - `target_type`: `checkerboard` | `circlegrid` | `aprilgrid`; `cols`, `rows` в `[2, 30]`, `size_m` в `[0.001, 1.0]`.
- **Статика**:
  - `GET /` -> `web/index.html`
  - `GET /static/*` -> файлы из `web/`

### В. Схема БД (PostgreSQL)
Текущие таблицы описаны в `../server-python/models.py`:
- `users`: `id`, `login` (unique), `password_hash`, `role` (`admin`|`user`), `status` (`pending`|`active`|`blocked`), `created_at`
- `devices`: `id`, `user_id` (FK), `name`, `serial`, `description`, `created_at`
- `datasets`: `id`, `user_id` (FK), `device_id` (FK), `filename`, `path`, `size` (BIGINT), `comment`, `created_at`
- `calibrations`: `id`, `dataset_id` (FK), `user_id` (FK), `camera_model`, `target_type`, `target_cols`, `target_rows`, `size_m` (float/double), `status` (`queued`|`running`|`done`|`error`|`canceled`), `worker`, `error`, `created_at`, `started_at`, `finished_at`

> Внимание по `DATABASE_URL`: в `docker-compose.yml` для SQLAlchemy используется схема `postgresql+psycopg://...`. Для Rust (`sqlx` / `tokio-postgres`) нужна стандартная схема `postgresql://...` (или `postgres://...`). Не забудьте учесть это при обновлении `docker-compose.yml`.

### Г. Контракт HTTP API

**Публичные / пользовательские:**
- `POST /api/register` — `{login, password}` -> user JSON (если `active`, ставит cookie `session`)
- `POST /api/login` — `{login, password}` -> user JSON + cookie `session` (403 если `pending`/`blocked`)
- `POST /api/logout` -> удаляет cookie `session`, `{"ok": true}`
- `GET /api/me` -> текущий активный пользователь (401 если нет сессии или не `active`)
- `GET /api/devices` -> список всех устройств
- `POST /api/devices` -> `{name, serial?, description?}`
- `GET /api/datasets` -> список датасетов (DESC по `id`)
- `POST /api/datasets` -> multipart: `file` (.bag), `device_id`, `comment?`
- `POST /api/datasets/from_photos` -> multipart: `files[]` (3..200 шт., до 20 МБ каждый), `device_id`, `fps` (0.5..60), `comment?`
- `DELETE /api/datasets/{id}` -> автор или `admin`; удаляет файл датасета и папки результатов всех связанных калибровок
- `GET /api/calibrations` -> до 300 последних калибровок (DESC по `id`); если есть `result.yaml`, подтягивает `intrinsics` и `distortion` из `cam0`
- `POST /api/calibrations` -> `{dataset_id, camera_model, target_type, cols, rows, size_m}`
- `POST /api/calibrations/{id}/cancel` -> автор или `admin`
- `POST /api/calibrations/{id}/retry` -> автор или `admin`, создаёт новую запись `queued`
- `GET /api/calibrations/{id}/result.yaml` -> скачивание YAML
- `GET /api/calibrations/{id}/report.pdf` -> скачивание PDF
- `GET /api/calibrations/{id}/log.txt` -> скачивание лога
- `GET /api/calibrations/{id}/export/orbslam3` -> конвертация `result.yaml` (`pinhole` + `radtan`) в `%YAML:1.0` для ORB-SLAM3

**Админские (`role == "admin"`):**
- `GET /api/users`
- `POST /api/users/{id}/status` -> `{status: "pending"|"active"|"blocked"}` (нельзя менять свой статус)
- `DELETE /api/users/{id}` -> нельзя удалить себя или пользователя с датасетами

**Воркерные (заголовок `X-Worker-Token: <WORKER_TOKEN>`):**
- `POST /api/worker/claim` -> `{"name": "worker1"}` -> `{"task": {...}}` или `{"task": null}`
- `GET /api/worker/tasks/{id}/bag` -> файл датасета (`application/octet-stream`)
- `PUT /api/worker/tasks/{id}/file?kind=yaml|pdf|log` -> raw stream, сохранить в `{DATA_DIR}/results/{id}/{result.yaml|report.pdf|log.txt}`
- `POST /api/worker/tasks/{id}/finish` -> `{"status": "done"|"error", "error": "..."}`

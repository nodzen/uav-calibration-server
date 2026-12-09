# Сервер калибровки БПЛА

Веб-портал и бэкенд для калибровки камер БПЛА через **Kalibr** (ROS1 bag, очередь задач для вычислителей, выдача `camchain.yaml`, PDF-отчёта, логов и экспорта в ORB-SLAM3).

## Структура репозитория

- `web/` — фронтенд на Vue 3 (SPA без сборки, статика). Общий для Python и Rust бэкендов.
- `server-python/` — текущая рабочая реализация сервера на Python (FastAPI + SQLAlchemy + `rosbags`).
- `server-rust/` — директория для переписывания бэкенда на Rust (внутри `README.md` с контрактом API, требованиями к очереди воркеров и списком того, что нужно учесть в PR).
- `worker/` — `worker.py`, агент-вычислитель, который запускается внутри контейнера `kalibr:latest` (ROS1 Noetic + Kalibr) и опрашивает сервер по HTTP.
- `docker-compose.yml` — запуск PostgreSQL, сервера и двух воркеров (`worker1`, `worker2`).

> Образ `kalibr:latest` (~6 ГБ) и тестовые/презентационные файлы в репозиторий не включаются. Локально образ загружается командой `docker load -i kalibr.tar`.

## Быстрый старт (текущая версия на Python)

```bash
# Предварительно должен быть загружен образ kalibr:latest
docker compose up --build -d
```

После запуска сайт доступен на `http://localhost:8000`.
Первый зарегистрированный пользователь сразу становится администратором (`role=admin`, `status=active`), остальные аккаунты подтверждаются администратором во вкладке «Пользователи».

Локальная проверка API без Docker и Kalibr:

```bash
cd server-python
pip install -r requirements.txt
python3 selftest.py
```

## Архитектура очереди и воркеров

1. Пользователь загружает ROS1 `.bag` (или набор фото — сервер собирает из них `sensor_msgs/CompressedImage` bag) и создаёт задачу калибровки (`status = queued`).
2. Воркеры (`worker/worker.py`) опрашивают `POST /api/worker/claim` с заголовком `X-Worker-Token`.
3. Сервер атомарно переводит одну задачу из `queued` в `running` (`FOR UPDATE SKIP LOCKED` в PostgreSQL) и отдаёт метаданные + `bag_url`.
4. Воркер скачивает `.bag`, определяет топик (`sensor_msgs/Image` или `sensor_msgs/CompressedImage`), запускает `kalibr_calibrate_cameras`, загружает `log.txt`, `result.yaml`, `report.pdf` через `PUT /api/worker/tasks/{id}/file` и закрывает задачу через `POST /api/worker/tasks/{id}/finish`.
5. Задачи в `running` дольше `WORKER_TIMEOUT_MIN` (по умолчанию 30 минут) возвращаются обратно в `queued`.

## Переменные окружения

**Сервер:**
- `DATABASE_URL` — строка подключения к БД (по умолчанию в `server-python` используется локальный SQLite, в `docker-compose.yml` — PostgreSQL)
- `DATA_DIR` — каталог для `datasets/` и `results/`
- `SECRET` — секрет подписи сессионных cookie (обязательно сменить в продакшене)
- `WORKER_TOKEN` — общий токен авторизации воркеров (`X-Worker-Token`)
- `MAX_UPLOAD_MB` — лимит загрузки датасета в МБ (по умолчанию `2048`)
- `WORKER_TIMEOUT_MIN` — таймаут зависшей задачи в минутах (по умолчанию `30`)
- `WEB_DIR` — путь к статике `web/`

**Воркер (`worker/worker.py`):**
- `SERVER_URL` — адрес сервера (по умолчанию `http://server:8000`)
- `WORKER_TOKEN` — должен совпадать с `WORKER_TOKEN` сервера
- `WORKER_NAME` — имя воркера для логов и UI
- `POLL_SECONDS` — интервал опроса очереди (по умолчанию `5`)
- `CALIB_TIMEOUT_SEC` — таймаут выполнения Kalibr (по умолчанию `3600`)

## Как контрибьютить `server-rust`

См. подробную спецификацию, контракт API и нюансы очереди в [server-rust/README.md](server-rust/README.md).
PR открывать с реализацией внутри `server-rust/` без поломки контракта `web/` и `worker/worker.py`.

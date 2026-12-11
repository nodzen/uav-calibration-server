import io
import os
import re
import shutil
import time
from tempfile import NamedTemporaryFile
from zipfile import ZipFile
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import yaml
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from rosbags.rosbag1 import Writer
from rosbags.typesys import Stores, get_typestore
from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from auth import hash_password, make_session, read_session, verify_password
from config import DATA_DIR, MAX_UPLOAD_MB, SESSION_DAYS, WORKER_TIMEOUT_MIN, WORKER_TOKEN
from models import Base, Calibration, Dataset, Device, User, engine, get_db, utcnow

WEB_DIR = Path(os.environ.get("WEB_DIR") or (Path(__file__).resolve().parent.parent / "web")).resolve()
DATASETS_DIR = DATA_DIR / "datasets"
RESULTS_DIR = DATA_DIR / "results"
for folder in (DATASETS_DIR, RESULTS_DIR):
    folder.mkdir(parents=True, exist_ok=True)

for _ in range(60):
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            if "captured_on" not in {column["name"] for column in inspect(conn).get_columns("datasets")}:
                conn.execute(text("ALTER TABLE datasets ADD COLUMN captured_on DATE"))
        break
    except Exception:
        time.sleep(1)
else:
    raise RuntimeError("Не удалось подготовить базу данных")

CAMERA_MODELS = {"pinhole-radtan", "pinhole-equidistant"}
TARGET_TYPES = {"checkerboard", "circlegrid", "aprilgrid"}
RESULT_FILES = {"yaml": "result.yaml", "pdf": "report.pdf", "log": "log.txt"}
LOGIN_RE = re.compile(r"^[a-z0-9._-]{3,32}$")
TYPESTORE = get_typestore(Stores.ROS1_NOETIC)
PHOTO_MAX_MB = 20

app = FastAPI(title="Сервер калибровки БПЛА")


def iso(dt):
    return dt.isoformat() + "Z" if dt else None


def dataset_json(d: Dataset):
    return {
        "id": d.id,
        "filename": d.filename,
        "captured_on": d.captured_on.isoformat() if d.captured_on else None,
        "size": d.size,
        "comment": d.comment,
        "device_id": d.device_id,
        "device": d.device.name if d.device else "",
        "owner": d.user.login if d.user else "",
        "created_at": iso(d.created_at),
    }


def cal_json(c: Calibration):
    folder = RESULTS_DIR / str(c.id)
    intrinsics = None
    distortion = None
    yaml_path = folder / "result.yaml"
    if yaml_path.exists():
        try:
            cam = (yaml.safe_load(yaml_path.read_text()) or {}).get("cam0") or {}
            intrinsics = cam.get("intrinsics")
            distortion = cam.get("distortion_coeffs")
        except Exception:
            pass
    return {
        "id": c.id,
        "dataset_id": c.dataset_id,
        "device_id": c.dataset.device_id if c.dataset else None,
        "dataset": c.dataset.filename if c.dataset else "",
        "device": c.dataset.device.name if c.dataset and c.dataset.device else "",
        "owner": c.user.login if c.user else "",
        "camera_model": c.camera_model,
        "target_type": c.target_type,
        "cols": c.target_cols,
        "rows": c.target_rows,
        "size_m": c.size_m,
        "status": c.status,
        "worker": c.worker,
        "error": c.error,
        "created_at": iso(c.created_at),
        "finished_at": iso(c.finished_at),
        "has_yaml": (folder / "result.yaml").exists(),
        "has_pdf": (folder / "report.pdf").exists(),
        "has_log": (folder / "log.txt").exists(),
        "intrinsics": intrinsics,
        "distortion": distortion,
    }


def result_path(calibration_id: int, kind: str) -> Path:
    return RESULTS_DIR / str(calibration_id) / RESULT_FILES[kind]


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = read_session(request.cookies.get("session"))
    user = db.get(User, user_id) if user_id else None
    if not user:
        raise HTTPException(401, "Требуется вход")
    if user.status != "active":
        raise HTTPException(401, "Аккаунт не активирован")
    return user


def worker_auth(x_worker_token: str = Header("")):
    if x_worker_token != WORKER_TOKEN:
        raise HTTPException(401, "Неверный токен вычислителя")


# ---------- авторизация ----------

def public_user(u: User):
    return {"id": u.id, "login": u.login, "role": u.role, "status": u.status}


@app.post("/api/register")
def register(body: dict, response: Response, db: Session = Depends(get_db)):
    login_name = (body.get("login") or "").strip().lower()
    password = body.get("password") or ""
    if not LOGIN_RE.match(login_name):
        raise HTTPException(400, "Логин: 3–32 символа, латиница, цифры, точка, дефис или подчёркивание")
    if len(password) < 6:
        raise HTTPException(400, "Пароль должен быть не короче 6 символов")
    if db.scalar(select(User).where(User.login == login_name)):
        raise HTTPException(400, "Такой логин уже занят")
    first_user = db.scalar(select(func.count()).select_from(User)) == 0
    user = User(
        login=login_name,
        password_hash=hash_password(password),
        role="admin" if first_user else "user",
        status="active" if first_user else "pending",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    if user.status == "active":
        set_session(response, user.id)
    return public_user(user)


@app.post("/api/login")
def login(body: dict, response: Response, db: Session = Depends(get_db)):
    login_name = (body.get("login") or "").strip().lower()
    password = body.get("password") or ""
    user = db.scalar(select(User).where(User.login == login_name))
    if not user or not verify_password(password, user.password_hash):
        raise HTTPException(401, "Неверный логин или пароль")
    if user.status == "pending":
        raise HTTPException(403, "Аккаунт ожидает подтверждения администратором")
    if user.status == "blocked":
        raise HTTPException(403, "Аккаунт заблокирован")
    set_session(response, user.id)
    return public_user(user)


def set_session(response: Response, user_id: int):
    response.set_cookie(
        "session",
        make_session(user_id),
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
    )


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie("session")
    return {"ok": True}


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    return public_user(user)


# ---------- устройства ----------

@app.get("/api/devices")
def list_devices(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Device).order_by(Device.id)).all()
    return [
        {
            "id": d.id,
            "name": d.name,
            "serial": d.serial,
            "description": d.description,
            "owner": d.user.login if d.user else "",
            "created_at": iso(d.created_at),
        }
        for d in rows
    ]


@app.post("/api/devices")
def create_device(body: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Укажите название устройства")
    device = Device(
        user_id=user.id,
        name=name[:200],
        serial=(body.get("serial") or "")[:200],
        description=(body.get("description") or "")[:2000],
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return {"id": device.id, "name": device.name, "serial": device.serial}


# ---------- датасеты ----------

@app.get("/api/datasets")
def list_datasets(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Dataset).order_by(Dataset.id.desc())).all()
    return [dataset_json(d) for d in rows]


@app.post("/api/datasets")
async def upload_dataset(
    file: UploadFile = File(...),
    device_id: int = Form(...),
    comment: str = Form(""),
    captured_on: date | None = Form(None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(400, "Устройство не найдено")
    dataset = Dataset(
        user_id=user.id,
        device_id=device.id,
        filename=(file.filename or "dataset.bag")[:255],
        comment=comment[:2000],
        captured_on=captured_on,
    )
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    path = DATASETS_DIR / "{}.bag".format(dataset.id)
    limit = MAX_UPLOAD_MB * 1024 * 1024
    size = 0
    try:
        first = await file.read(1024 * 1024)
        if not first.startswith(b"#ROSBAG V2.0\n"):
            raise HTTPException(400, "Файл не является ROS1 bag")
        with path.open("wb") as out:
            chunk = first
            while chunk:
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, "Файл больше {} МБ".format(MAX_UPLOAD_MB))
                out.write(chunk)
                chunk = await file.read(1024 * 1024)
        if size == 0:
            raise HTTPException(400, "Пустой файл")
    except HTTPException:
        path.unlink(missing_ok=True)
        db.delete(dataset)
        db.commit()
        raise
    except Exception:
        path.unlink(missing_ok=True)
        db.delete(dataset)
        db.commit()
        raise

    dataset.path = str(path)
    dataset.size = size
    db.commit()
    db.refresh(dataset)
    return dataset_json(dataset)


def natural_key(name: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


@app.post("/api/datasets/from_photos")
async def dataset_from_photos(
    files: list[UploadFile] = File(...),
    device_id: int = Form(...),
    fps: float = Form(10.0),
    comment: str = Form(""),
    captured_on: date | None = Form(None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(400, "Устройство не найдено")
    if not 3 <= len(files) <= 200:
        raise HTTPException(400, "Нужно от 3 до 200 фото")
    if not 0.5 <= fps <= 60:
        raise HTTPException(400, "FPS должен быть от 0.5 до 60")

    ordered = sorted(files, key=lambda f: natural_key(f.filename or ""))
    dataset = Dataset(
        user_id=user.id,
        device_id=device.id,
        filename="photos.bag",
        comment=comment[:2000],
        captured_on=captured_on,
    )
    db.add(dataset)
    db.commit()
    db.refresh(dataset)
    dataset.filename = "photos-{}-{}.bag".format(utcnow().strftime("%Y%m%d-%H%M%S"), dataset.id)

    path = DATASETS_DIR / "{}.bag".format(dataset.id)
    total = 0
    try:
        with Writer(str(path)) as writer:
            connection = writer.add_connection(
                "/cam0/image_raw", "sensor_msgs/msg/CompressedImage", typestore=TYPESTORE
            )
            for index, photo in enumerate(ordered):
                raw = await photo.read(PHOTO_MAX_MB * 1024 * 1024 + 1)
                if len(raw) > PHOTO_MAX_MB * 1024 * 1024:
                    raise HTTPException(400, "Фото {} больше {} МБ".format(photo.filename, PHOTO_MAX_MB))
                total += len(raw)
                if total > MAX_UPLOAD_MB * 1024 * 1024:
                    raise HTTPException(413, "Суммарный размер больше {} МБ".format(MAX_UPLOAD_MB))
                try:
                    image = Image.open(io.BytesIO(raw))
                    image = ImageOps.exif_transpose(image)
                    if image.mode not in ("RGB", "L"):
                        image = image.convert("RGB")
                    buffer = io.BytesIO()
                    image.save(buffer, format="JPEG", quality=95)
                    data = buffer.getvalue()
                except Exception:
                    raise HTTPException(400, "Файл {} не является изображением".format(photo.filename))

                timestamp_ns = 1_000_000_000_000 + int(index * 1_000_000_000 / fps)
                seconds, nanos = divmod(timestamp_ns, 1_000_000_000)
                message = TYPESTORE.types["sensor_msgs/msg/CompressedImage"](
                    header=TYPESTORE.types["std_msgs/msg/Header"](
                        seq=index,
                        stamp=TYPESTORE.types["builtin_interfaces/msg/Time"](sec=seconds, nanosec=nanos),
                        frame_id="cam0",
                    ),
                    format="jpeg",
                    data=np.frombuffer(data, dtype=np.uint8),
                )
                writer.write(
                    connection,
                    timestamp_ns,
                    TYPESTORE.serialize_ros1(message, "sensor_msgs/msg/CompressedImage"),
                )
    except HTTPException:
        path.unlink(missing_ok=True)
        db.delete(dataset)
        db.commit()
        raise
    except Exception as exc:
        path.unlink(missing_ok=True)
        db.delete(dataset)
        db.commit()
        raise HTTPException(400, "Не удалось собрать bag: {}".format(exc))

    dataset.path = str(path)
    dataset.size = path.stat().st_size
    db.commit()
    db.refresh(dataset)
    result = dataset_json(dataset)
    result["frames"] = len(ordered)
    return result


@app.delete("/api/datasets/{dataset_id}")
def delete_dataset(dataset_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    dataset = db.get(Dataset, dataset_id)
    if not dataset:
        raise HTTPException(404, "Датасет не найден")
    if dataset.user_id != user.id and user.role != "admin":
        raise HTTPException(403, "Нет прав")
    for calibration in list(dataset.calibrations):
        shutil.rmtree(RESULTS_DIR / str(calibration.id), ignore_errors=True)
    Path(dataset.path).unlink(missing_ok=True)
    db.delete(dataset)
    db.commit()
    return {"ok": True}


# ---------- калибровки ----------

@app.get("/api/calibrations")
def list_calibrations(device_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    query = select(Calibration).order_by(Calibration.id.desc())
    if device_id is None:
        query = query.limit(300)
    else:
        query = query.join(Calibration.dataset).where(Dataset.device_id == device_id)
    return [cal_json(c) for c in db.scalars(query)]


@app.post("/api/calibrations/export")
def export_calibrations(
    ids: list[int] = Form(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not 1 <= len(ids) <= 100:
        raise HTTPException(400, "Выберите от 1 до 100 калибровок")
    ids = set(ids)
    rows = db.scalars(select(Calibration).where(Calibration.id.in_(ids), Calibration.status == "done")).all()
    if len(rows) != len(ids):
        raise HTTPException(404, "Одна из выбранных калибровок недоступна")

    with NamedTemporaryFile(suffix=".zip", delete=False) as temp:
        archive_path = Path(temp.name)
    try:
        with ZipFile(archive_path, "w") as archive:
            for row in rows:
                yaml_path = result_path(row.id, "yaml")
                archive.write(yaml_path, f"{row.id}/{yaml_path.name}")
                pdf_path = result_path(row.id, "pdf")
                if pdf_path.is_file():
                    archive.write(pdf_path, f"{row.id}/{pdf_path.name}")
    except FileNotFoundError:
        archive_path.unlink(missing_ok=True)
        raise HTTPException(404, "Один из результатов недоступен")
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise
    return FileResponse(
        archive_path,
        filename="calibrations.zip",
        media_type="application/zip",
        background=BackgroundTask(archive_path.unlink, missing_ok=True),
    )


@app.post("/api/calibrations")
def create_calibration(body: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        dataset_id = int(body.get("dataset_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Не указан датасет")
    dataset = db.get(Dataset, dataset_id)
    if not dataset:
        raise HTTPException(404, "Датасет не найден")
    model = body.get("camera_model")
    target = body.get("target_type")
    if model not in CAMERA_MODELS:
        raise HTTPException(400, "Неизвестная модель камеры")
    if target not in TARGET_TYPES:
        raise HTTPException(400, "Неизвестный тип шаблона")
    try:
        cols = int(body.get("cols"))
        rows = int(body.get("rows"))
        size_m = float(body.get("size_m"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Проверьте параметры шаблона")
    if not (2 <= cols <= 30 and 2 <= rows <= 30 and 0.001 <= size_m <= 1.0):
        raise HTTPException(400, "Проверьте параметры шаблона")

    calibration = Calibration(
        dataset_id=dataset.id,
        user_id=user.id,
        camera_model=model,
        target_type=target,
        target_cols=cols,
        target_rows=rows,
        size_m=size_m,
        status="queued",
    )
    db.add(calibration)
    db.commit()
    db.refresh(calibration)
    return cal_json(calibration)


@app.post("/api/calibrations/{calibration_id}/cancel")
def cancel_calibration(calibration_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    calibration = db.get(Calibration, calibration_id)
    if not calibration:
        raise HTTPException(404, "Калибровка не найдена")
    if calibration.user_id != user.id and user.role != "admin":
        raise HTTPException(403, "Нет прав")
    if calibration.status not in ("queued", "running"):
        raise HTTPException(400, "Задача уже завершена")
    calibration.status = "canceled"
    calibration.finished_at = utcnow()
    db.commit()
    return cal_json(calibration)


@app.post("/api/calibrations/{calibration_id}/retry")
def retry_calibration(calibration_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    calibration = db.get(Calibration, calibration_id)
    if not calibration:
        raise HTTPException(404, "Калибровка не найдена")
    if calibration.user_id != user.id and user.role != "admin":
        raise HTTPException(403, "Нет прав")
    if calibration.status not in ("done", "error", "canceled"):
        raise HTTPException(400, "Задача ещё выполняется")
    # новая запись, чтобы результат всё ещё работающего старого вычислителя не попал в неё
    retry = Calibration(
        dataset_id=calibration.dataset_id,
        user_id=calibration.user_id,
        camera_model=calibration.camera_model,
        target_type=calibration.target_type,
        target_cols=calibration.target_cols,
        target_rows=calibration.target_rows,
        size_m=calibration.size_m,
        status="queued",
    )
    db.add(retry)
    db.commit()
    db.refresh(retry)
    return cal_json(retry)


def send_result(calibration_id: int, kind: str, filename: str, media_type: str):
    path = result_path(calibration_id, kind)
    if not path.exists():
        raise HTTPException(404, "Результат ещё не готов")
    return FileResponse(path, filename=filename, media_type=media_type)


@app.get("/api/calibrations/{calibration_id}/result.yaml")
def download_yaml(calibration_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    calibration = db.get(Calibration, calibration_id)
    if not calibration:
        raise HTTPException(404, "Калибровка не найдена")
    stem = Path(calibration.dataset.filename).stem if calibration.dataset else "camchain"
    return send_result(calibration_id, "yaml", stem + "-camchain.yaml", "application/x-yaml")


@app.get("/api/calibrations/{calibration_id}/report.pdf")
def download_pdf(calibration_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    calibration = db.get(Calibration, calibration_id)
    if not calibration:
        raise HTTPException(404, "Калибровка не найдена")
    path = result_path(calibration_id, "pdf")
    if not path.exists():
        raise HTTPException(404, "Результат ещё не готов")
    return FileResponse(
        path,
        media_type="application/pdf",
        headers={"Content-Disposition": "inline"},
    )


@app.get("/api/calibrations/{calibration_id}/log.txt")
def download_log(calibration_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return send_result(calibration_id, "log", "kalibr.log", "text/plain")


@app.get("/api/calibrations/{calibration_id}/export/orbslam3")
def export_orbslam3(calibration_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    path = result_path(calibration_id, "yaml")
    if not path.exists():
        raise HTTPException(404, "Результат ещё не готов")
    data = yaml.safe_load(path.read_text()) or {}
    cam = data.get("cam0") or {}
    if cam.get("camera_model") != "pinhole" or cam.get("distortion_model") != "radtan":
        raise HTTPException(400, "Экспорт ORB-SLAM3 поддержан только для pinhole-radtan")
    fx, fy, cx, cy = cam["intrinsics"]
    k1, k2, p1, p2 = (list(cam["distortion_coeffs"]) + [0, 0, 0, 0])[:4]
    width, height = cam.get("resolution", [0, 0])
    text = (
        "%YAML:1.0\n\n"
        'File.version: "1.0"\n'
        'Camera.type: "PinHole"\n\n'
        "Camera1.fx: {fx}\nCamera1.fy: {fy}\nCamera1.cx: {cx}\nCamera1.cy: {cy}\n"
        "Camera1.k1: {k1}\nCamera1.k2: {k2}\nCamera1.p1: {p1}\nCamera1.p2: {p2}\nCamera1.k3: 0.0\n\n"
        "Camera.width: {w}\nCamera.height: {h}\nCamera.fps: 30.0\nCamera.bf: 40.0\n"
        "ThDepth: 40.0\n"
    ).format(fx=fx, fy=fy, cx=cx, cy=cy, k1=k1, k2=k2, p1=p1, p2=p2, w=width, h=height)
    return Response(
        text,
        media_type="text/plain",
        headers={"Content-Disposition": 'attachment; filename="orbslam3.yaml"'},
    )


# ---------- вычислители ----------

worker_header = Depends(worker_auth)


@app.post("/api/worker/claim")
def worker_claim(body: dict, _: None = worker_header, db: Session = Depends(get_db)):
    cutoff = utcnow() - timedelta(minutes=WORKER_TIMEOUT_MIN)
    db.execute(
        update(Calibration)
        .where(Calibration.status == "running", Calibration.started_at < cutoff)
        .values(status="queued", worker="", error="Вычислитель не ответил вовремя")
    )
    db.commit()

    calibration = db.scalars(
        select(Calibration)
        .where(Calibration.status == "queued")
        .order_by(Calibration.id)
        .with_for_update(skip_locked=True)
    ).first()
    if not calibration:
        return {"task": None}

    calibration.status = "running"
    calibration.started_at = utcnow()
    calibration.worker = (body.get("name") or "worker")[:100]
    calibration.error = ""
    db.commit()
    db.refresh(calibration)

    return {
        "task": {
            "id": calibration.id,
            "bag_url": "/api/worker/tasks/{}/bag".format(calibration.id),
            "camera_model": calibration.camera_model,
            "target": {
                "type": calibration.target_type,
                "cols": calibration.target_cols,
                "rows": calibration.target_rows,
                "size_m": calibration.size_m,
            },
        }
    }


@app.get("/api/worker/tasks/{calibration_id}/bag")
def worker_bag(calibration_id: int, _: None = worker_header, db: Session = Depends(get_db)):
    calibration = db.get(Calibration, calibration_id)
    if not calibration or not calibration.dataset:
        raise HTTPException(404, "Датасет не найден")
    path = Path(calibration.dataset.path)
    if not path.exists():
        raise HTTPException(404, "Файл датасета не найден")
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@app.put("/api/worker/tasks/{calibration_id}/file")
async def worker_put_file(
    calibration_id: int,
    request: Request,
    kind: str,
    _: None = worker_header,
    db: Session = Depends(get_db),
):
    if kind not in RESULT_FILES:
        raise HTTPException(400, "Неизвестный тип файла")
    calibration = db.get(Calibration, calibration_id)
    if not calibration:
        raise HTTPException(404, "Калибровка не найдена")
    if calibration.status == "canceled":
        return {"ok": False}

    folder = RESULTS_DIR / str(calibration_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / RESULT_FILES[kind]
    part = path.with_suffix(path.suffix + ".part")
    size = 0
    try:
        with part.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > 300 * 1024 * 1024:
                    raise HTTPException(413, "Файл результата слишком большой")
                out.write(chunk)
        part.replace(path)
    except HTTPException:
        part.unlink(missing_ok=True)
        raise
    return {"ok": True}


@app.post("/api/worker/tasks/{calibration_id}/finish")
def worker_finish(calibration_id: int, body: dict, _: None = worker_header, db: Session = Depends(get_db)):
    calibration = db.get(Calibration, calibration_id)
    if not calibration:
        raise HTTPException(404, "Калибровка не найдена")
    if calibration.status == "canceled":
        return {"ok": True}

    if body.get("status") == "done":
        if not result_path(calibration_id, "yaml").exists():
            calibration.status = "error"
            calibration.error = "Kalibr не вернул camchain YAML"
        else:
            calibration.status = "done"
            calibration.error = ""
    else:
        calibration.status = "error"
        calibration.error = (body.get("error") or "Ошибка расчёта")[:4000]
    calibration.finished_at = utcnow()
    db.commit()
    return {"ok": True}


# ---------- администратор ----------

@app.get("/api/users")
def list_users(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role != "admin":
        raise HTTPException(403, "Нет прав")
    rows = db.scalars(select(User).order_by(User.id)).all()
    return [public_user(u) | {"created_at": iso(u.created_at)} for u in rows]


@app.post("/api/users/{user_id}/status")
def set_user_status(user_id: int, body: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role != "admin":
        raise HTTPException(403, "Нет прав")
    if user_id == user.id:
        raise HTTPException(400, "Нельзя менять свой статус")
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "Пользователь не найден")
    status = body.get("status")
    if status not in ("pending", "active", "blocked"):
        raise HTTPException(400, "Неизвестный статус")
    target.status = status
    db.commit()
    return public_user(target)


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role != "admin":
        raise HTTPException(403, "Нет прав")
    if user_id == user.id:
        raise HTTPException(400, "Нельзя удалить себя")
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "Пользователь не найден")
    if db.scalar(select(func.count()).select_from(Dataset).where(Dataset.user_id == user_id)):
        raise HTTPException(400, "У пользователя есть датасеты")
    db.delete(target)
    db.commit()
    return {"ok": True}


# ---------- сайт ----------

@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

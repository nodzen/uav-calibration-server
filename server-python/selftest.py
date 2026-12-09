"""Минимальная проверка API без Kalibr: регистрация, загрузка, очередь, результат, экспорт."""
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="kalibr-selftest-")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = os.path.join(TMP, "data")

from fastapi.testclient import TestClient  # noqa: E402

import app as app_module  # noqa: E402

TOKEN = os.environ.get("WORKER_TOKEN", "dev-worker-token")
WORKER = {"X-Worker-Token": TOKEN}

with TestClient(app_module.app) as admin, TestClient(app_module.app) as user:
    registered = admin.post("/api/register", json={"login": "admin", "password": "secret1"})
    assert registered.status_code == 200, registered.text
    assert registered.json()["role"] == "admin" and registered.json()["status"] == "active"
    assert admin.get("/api/me").json()["login"] == "admin"

    pending = user.post("/api/register", json={"login": "vasya", "password": "secret2"})
    assert pending.status_code == 200 and pending.json()["status"] == "pending"
    user_id = pending.json()["id"]
    assert user.get("/api/me").status_code == 401
    assert user.post("/api/login", json={"login": "vasya", "password": "secret2"}).status_code == 403
    assert admin.post("/api/users/{}/status".format(user_id), json={"status": "active"}).status_code == 200
    assert user.post("/api/login", json={"login": "vasya", "password": "secret2"}).status_code == 200
    assert user.get("/api/me").json()["login"] == "vasya"
    admin.post("/api/users/{}/status".format(user_id), json={"status": "blocked"})
    assert user.get("/api/me").status_code == 401

    client = admin

    device = client.post("/api/devices", json={"name": "cam0"}).json()
    upload = client.post(
        "/api/datasets",
        data={"device_id": device["id"], "comment": "test"},
        files={"file": ("test.bag", b"#ROSBAG V2.0\n" + b"x" * 100)},
    )
    assert upload.status_code == 200, upload.text
    dataset = upload.json()

    bad = client.post(
        "/api/datasets",
        data={"device_id": device["id"]},
        files={"file": ("bad.bag", b"not a bag")},
    )
    assert bad.status_code == 400

    created = client.post(
        "/api/calibrations",
        json={
            "dataset_id": dataset["id"],
            "camera_model": "pinhole-radtan",
            "target_type": "checkerboard",
            "cols": 8,
            "rows": 6,
            "size_m": 0.03,
        },
    )
    assert created.status_code == 200, created.text
    calibration = created.json()

    task = client.post("/api/worker/claim", json={"name": "w1"}, headers=WORKER).json()["task"]
    assert task and task["id"] == calibration["id"]

    camchain = (
        "cam0:\n"
        "  camera_model: pinhole\n"
        "  distortion_model: radtan\n"
        "  intrinsics: [500.0, 500.0, 320.0, 240.0]\n"
        "  distortion_coeffs: [0.1, 0.0, 0.0, 0.0]\n"
        "  resolution: [640, 480]\n"
        "  rostopic: /cam0/image_raw\n"
    )
    url = "/api/worker/tasks/{}/file?kind=yaml".format(calibration["id"])
    assert client.put(url, data=camchain.encode(), headers=WORKER).status_code == 200
    assert client.post(
        "/api/worker/tasks/{}/finish".format(calibration["id"]),
        json={"status": "done"},
        headers=WORKER,
    ).status_code == 200

    result = client.get("/api/calibrations").json()[0]
    assert result["status"] == "done", result
    assert result["has_yaml"]

    assert client.get("/api/calibrations/{}/result.yaml".format(calibration["id"])).status_code == 200
    orb = client.get("/api/calibrations/{}/export/orbslam3".format(calibration["id"]))
    assert orb.status_code == 200 and "Camera1.fx: 500.0" in orb.text, orb.text

    retry = client.post("/api/calibrations/{}/retry".format(calibration["id"]))
    assert retry.status_code == 200 and retry.json()["id"] != calibration["id"]
    assert retry.json()["status"] == "queued"

    assert client.get("/api/datasets").json()[0]["filename"] == "test.bag"

    import io
    from PIL import Image

    def jpeg(color):
        buffer = io.BytesIO()
        Image.new("RGB", (64, 48), color).save(buffer, format="JPEG")
        return buffer.getvalue()

    photos = client.post(
        "/api/datasets/from_photos",
        data={"device_id": device["id"], "fps": 5, "comment": "photos"},
        files=[
            ("files", ("photo1.jpg", jpeg("white"), "image/jpeg")),
            ("files", ("photo2.jpg", jpeg("gray"), "image/jpeg")),
            ("files", ("photo3.jpg", jpeg("black"), "image/jpeg")),
        ],
    )
    assert photos.status_code == 200, photos.text
    photo_dataset = photos.json()
    assert photo_dataset["frames"] == 3 and photo_dataset["size"] > 0
    assert client.get("/api/datasets").json()[0]["filename"].startswith("photos-")

print("SELFTEST OK")

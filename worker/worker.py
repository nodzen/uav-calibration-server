#!/usr/bin/env python3
"""Вычислитель: берёт задачу с сервера, запускает Kalibr, отдаёт YAML/PDF/лог."""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml

BASE = os.environ.get("SERVER_URL", "http://server:8000").rstrip("/")
TOKEN = os.environ.get("WORKER_TOKEN", "dev-worker-token")
NAME = os.environ.get("WORKER_NAME", "worker")
POLL = int(os.environ.get("POLL_SECONDS", "5"))
TIMEOUT = int(os.environ.get("CALIB_TIMEOUT_SEC", "3600"))


def log(*args):
    print("[{}]".format(NAME), *args, flush=True)


def request(method, path, data=None, content_type=None, timeout=120):
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("X-Worker-Token", TOKEN)
    if content_type:
        req.add_header("Content-Type", content_type)
    return urllib.request.urlopen(req, timeout=timeout)


def post_json(path, payload):
    with request("POST", path, json.dumps(payload).encode(), "application/json") as resp:
        return json.loads(resp.read() or b"{}")


def claim():
    while True:
        try:
            return post_json("/api/worker/claim", {"name": NAME}).get("task")
        except Exception as exc:
            log("claim failed:", exc)
            time.sleep(POLL)


def download(path, destination):
    with request("GET", path, timeout=600) as resp, open(destination, "wb") as out:
        shutil.copyfileobj(resp, out, 1024 * 1024)


def upload_file(task_id, kind, path):
    with open(path, "rb") as src:
        data = src.read()
    with request("PUT", "/api/worker/tasks/{}/file?kind={}".format(task_id, kind), data, "application/octet-stream", 600) as resp:
        resp.read()


def detect_topic(bag_path):
    code = (
        "import rosbag,sys;"
        "b=rosbag.Bag(sys.argv[1]);"
        "t=b.get_type_and_topic_info().topics;"
        "p=[(n,i.message_count) for n,i in t.items() "
        "if i.msg_type in ('sensor_msgs/Image','sensor_msgs/CompressedImage')];"
        "print(max(p,key=lambda x:x[1])[0] if p else '')"
    )
    result = subprocess.run([sys.executable, "-c", code, bag_path], capture_output=True, text=True, timeout=600)
    return result.stdout.strip()


def target_yaml(target):
    kind = target["type"]
    if kind == "checkerboard":
        config = {
            "target_type": "checkerboard",
            "targetCols": target["cols"],
            "targetRows": target["rows"],
            "rowSpacingMeters": target["size_m"],
            "colSpacingMeters": target["size_m"],
        }
    elif kind == "aprilgrid":
        config = {
            "target_type": "aprilgrid",
            "tagRows": target["rows"],
            "tagCols": target["cols"],
            "tagSize": target["size_m"],
            "tagSpacing": 0.3,
        }
    else:
        config = {
            "target_type": "circlegrid",
            "targetCols": target["cols"],
            "targetRows": target["rows"],
            "spacingMeters": target["size_m"],
            "asymmetricGrid": False,
        }
    return yaml.safe_dump(config)


def process(task):
    task_id = task["id"]
    workdir = tempfile.mkdtemp(prefix="calib-{}-".format(task_id))
    try:
        bag = os.path.join(workdir, "data.bag")
        download(task["bag_url"], bag)

        topic = detect_topic(bag)
        if not topic:
            raise RuntimeError("в bag нет топиков sensor_msgs/Image или sensor_msgs/CompressedImage")
        log("task {}: topic {}, model {}".format(task_id, topic, task["camera_model"]))

        target = os.path.join(workdir, "target.yaml")
        with open(target, "w") as out:
            out.write(target_yaml(task["target"]))

        env = dict(os.environ)
        env.pop("KALIBR_MANUAL_FOCAL_LENGTH_INIT", None)
        env["MPLBACKEND"] = "Agg"
        command = [
            "kalibr_calibrate_cameras",
            "--models", task["camera_model"],
            "--target", target,
            "--bag", bag,
            "--topics", topic,
            "--dont-show-report",
        ]
        proc = subprocess.run(command, cwd=workdir, env=env, capture_output=True, text=True, timeout=TIMEOUT)
        output = (proc.stdout or "") + (proc.stderr or "")

        log_path = os.path.join(workdir, "log.txt")
        with open(log_path, "w") as out:
            out.write(output[-2_000_000:])
        upload_file(task_id, "log", log_path)

        if proc.returncode != 0:
            raise RuntimeError("Kalibr завершился с кодом {}. {}".format(proc.returncode, output.strip()[-800:]))

        yamls = glob.glob(os.path.join(workdir, "*-camchain.yaml"))
        pdfs = glob.glob(os.path.join(workdir, "*report*.pdf"))
        if not yamls:
            raise RuntimeError("Kalibr не создал camchain YAML")
        upload_file(task_id, "yaml", yamls[0])
        if pdfs:
            upload_file(task_id, "pdf", pdfs[0])

        post_json("/api/worker/tasks/{}/finish".format(task_id), {"status": "done"})
        log("task {}: done".format(task_id))
    except Exception as exc:
        log("task {} failed: {}".format(task_id, exc))
        try:
            post_json("/api/worker/tasks/{}/finish".format(task_id), {"status": "error", "error": str(exc)[:4000]})
        except Exception as send_error:
            log("cannot report failure:", send_error)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main():
    log("worker", NAME, "->", BASE)
    while True:
        task = claim()
        if not task:
            time.sleep(POLL)
            continue
        process(task)


if __name__ == "__main__":
    main()

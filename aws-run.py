#!/usr/bin/env python3
"""AWS EC2 폴백 워커(2026-11-12). GHA 워커가 전부 못 쓰거나 오래 바쁠 때 로컬 aws-render.mjs가 인스턴스를 만들고 이 스크립트를 돌린다.

GitHub Actions 워크플로(remotion.yml·remotion-job.yml·py-job.yml)의 준비 단계를 Ubuntu 24.04에서 그대로 재현하고,
같은 러너 스크립트(remotion-render.cjs·remotion-job.cjs·py-job-run.py)를 part마다 차례로 실행한다.
입력·출력은 GHA와 같은 암호문(crypt.cjs, RENDER_KEY)이고, S3 presigned URL로만 오간다(인스턴스에 AWS 권한 없음).

manifest = {workflow, inputs:{remotion, blender, whisper, apt}, log_url,
            parts:[{part:{index,...}, input_url, out_url, status_url}]}
part마다 out/*.enc를 tar로 묶어 out_url에 PUT, {"exit": 코드}를 status_url에 PUT. 끝나면 로그를 올리고 인스턴스를 끈다(종료 동작 = terminate).
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

M = json.load(open(sys.argv[1], encoding="utf-8"))
W = os.path.dirname(os.path.abspath(__file__))  # worker/ 파일이 풀린 곳(= GITHUB_WORKSPACE)
T = "/opt/t"
NODE_VERSION = "22.21.0"
os.makedirs(T, exist_ok=True)
ENV = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "HOME": "/root", "PATH": f"/opt/node/bin:/opt/venv/bin:/opt/ffmpeg/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def sh(cmd, retries=3, timeout=900):
    for k in range(1, retries + 1):
        r = subprocess.run(["bash", "-c", cmd], env=ENV, timeout=timeout)
        if r.returncode == 0:
            return
        log(f"retry {k}: {cmd[:120]}")
        time.sleep(10)
    raise RuntimeError(f"failed: {cmd[:200]}")


def get(url, dest):
    for k in range(5):
        try:
            with urllib.request.urlopen(url, timeout=600) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f, 8 << 20)
            return
        except Exception as e:  # noqa: BLE001
            log(f"download retry {k + 1}: {e}")
            time.sleep(10 * (k + 1))
    raise RuntimeError("download failed")


def put(url, src=None, data=None):
    for k in range(5):
        try:
            if src is not None:
                with open(src, "rb") as f:
                    req = urllib.request.Request(url, data=f, method="PUT", headers={"Content-Length": str(os.path.getsize(src))})
                    urllib.request.urlopen(req, timeout=1800).read()
            else:
                urllib.request.urlopen(urllib.request.Request(url, data=data, method="PUT"), timeout=120).read()
            return
        except Exception as e:  # noqa: BLE001
            log(f"upload retry {k + 1}: {e}")
            time.sleep(10 * (k + 1))
    raise RuntimeError("upload failed")


def bootstrap(workflow, inputs):
    sh("apt-get -o Acquire::Retries=5 update -qq")
    sh("apt-get install -y -qq --no-install-recommends ca-certificates curl xz-utils tar >/dev/null")
    sh(f"mkdir -p /opt/node && curl -fsSL --retry 5 https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-linux-x64.tar.xz | tar -xJ -C /opt/node --strip-components=1")
    if workflow in ("remotion.yml", "remotion-job.yml"):
        # GHA ubuntu-24.04 러너에 미리 깔린 크롬 헤드리스 의존성을 직접 깐다.
        sh("apt-get install -y -qq --no-install-recommends fonts-noto-color-emoji fonts-noto-cjk libnss3 libdbus-1-3 libatk1.0-0t64 "
           "libatk-bridge2.0-0t64 libgbm1 libasound2t64 libxrandr2 libxkbcommon0 libxfixes3 libxcomposite1 libxdamage1 libpango-1.0-0 "
           "libcairo2 libcups2t64 libdrm2 libxshmfence1 >/dev/null")
        v = inputs["remotion"]
        sh(f"mkdir -p /opt/r && cd /opt/r && ([ -f package.json ] || npm init -y >/dev/null) && "
           f"npm i --no-audit --no-fund '@remotion/renderer@{v}' 'remotion@{v}' >/dev/null && "
           "node -e \"require('@remotion/renderer').ensureBrowser().then(()=>console.log('browser ok'))\"")
        for f in ("remotion-render.cjs", "remotion-job.cjs", "crypt.cjs"):
            shutil.copy(os.path.join(W, f), "/opt/r/")
        return
    # py-job.yml
    sh("apt-get install -y -qq --no-install-recommends python3-venv python3-pip >/dev/null")
    if inputs.get("apt"):
        sh("apt-get install -y -qq --no-install-recommends ffmpeg fluidsynth fluid-soundfont-gm fonts-noto-cjk >/dev/null")
    elif not shutil.which("ffmpeg", path=ENV["PATH"]):
        sh("mkdir -p /opt/ffmpeg && curl -fsSL --retry 5 --max-time 300 https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
           "ffmpeg-master-latest-linux64-gpl.tar.xz | tar -xJ -C /opt/ffmpeg --strip-components=1")
    sh("python3 -m venv /opt/venv && /opt/venv/bin/pip install -q --upgrade pip && "
       f"/opt/venv/bin/pip install -q -r {W}/py-requirements.txt", timeout=1800)
    if inputs.get("whisper"):
        sh(f"/opt/venv/bin/pip install -q -r {W}/py-requirements-whisper.txt", timeout=1800)
    if inputs.get("blender"):
        bv = inputs["blender"]
        major = ".".join(bv.split(".")[:2])
        sh("apt-get install -y -qq --no-install-recommends libegl1 libgl1 libgl1-mesa-dri libegl-mesa0 libxi6 libxxf86vm1 libxfixes3 "
           "libxrender1 libxkbcommon0 libsm6 libice6 xvfb bc >/dev/null")
        sh(f"mkdir -p /opt/blender && curl -fsSL --retry 5 https://download.blender.org/release/Blender{major}/blender-{bv}-linux-x64.tar.xz "
           "| tar -xJ -C /opt/blender --strip-components=1", timeout=1800)
        ENV["BLENDER"] = "/opt/blender/blender"


def run_part(workflow, entry, cache):
    part = entry["part"]
    idx = part["index"]
    job_dir, out_dir = os.path.join(T, "job"), os.path.join(T, "out")
    shutil.rmtree(job_dir, ignore_errors=True)
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(job_dir)
    os.makedirs(out_dir)
    # 같은 입력을 여러 part가 쓰면 한 번만 받는다. part마다 작업 폴더는 새로 푼다(py-job이 폴더를 바꿀 수 있다).
    plain = cache.get(entry["input_url"].split("?")[0])
    if not plain:
        enc = os.path.join(T, f"in-{idx}.enc")
        plain = os.path.join(T, f"in-{idx}.tar")
        get(entry["input_url"], enc)
        subprocess.run(["node", os.path.join(W, "crypt.cjs"), "dec", enc, plain], env=ENV, check=True)
        os.remove(enc)
        cache[entry["input_url"].split("?")[0]] = plain
    with tarfile.open(plain) as tf:
        tf.extractall(job_dir, filter="fully_trusted")
    env = {**ENV, "PART": json.dumps(part), "RUNNER_TEMP": T, "GITHUB_WORKSPACE": W, "JOB_DIR": job_dir, "OUT_DIR": out_dir}
    t0 = time.time()
    if workflow == "py-job.yml":
        code = subprocess.call(["/opt/venv/bin/python", os.path.join(W, "py-job-run.py")], env=env, cwd=W)
    else:
        script = "remotion-render.cjs" if workflow == "remotion.yml" else "remotion-job.cjs"
        code = subprocess.call(["node", script], env=env, cwd="/opt/r")
    log(f"part {idx} exit {code} in {time.time() - t0:.0f}s")
    out_tar = os.path.join(T, f"out-{idx}.tar")
    with tarfile.open(out_tar, "w") as tf:
        for f in sorted(glob.glob(os.path.join(out_dir, "*.enc"))):
            tf.add(f, arcname=os.path.basename(f))
    put(entry["out_url"], src=out_tar)
    os.remove(out_tar)
    put(entry["status_url"], data=json.dumps({"exit": code, "seconds": round(time.time() - t0)}).encode())


def main():
    workflow = M["workflow"]
    t0 = time.time()
    try:
        bootstrap(workflow, M.get("inputs", {}))
        log(f"bootstrap done in {time.time() - t0:.0f}s")
    except Exception as e:  # noqa: BLE001
        log(f"BOOTSTRAP FAILED: {e}")
        for entry in M["parts"]:
            put(entry["status_url"], data=json.dumps({"exit": 97, "error": f"bootstrap: {e}"}).encode())
        return
    cache = {}
    for entry in M["parts"]:
        try:
            run_part(workflow, entry, cache)
        except Exception as e:  # noqa: BLE001
            log(f"PART {entry['part']['index']} FAILED: {e}")
            try:
                put(entry["status_url"], data=json.dumps({"exit": 98, "error": str(e)[:500]}).encode())
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    main()

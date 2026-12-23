"""
NoteCanvas OMR 자동 변환 서버 (로컬 및 클라우드 Docker 겸용)
============================================================
필수 설치 항목:
  1) Python 3.9+
  2) pip install fastapi uvicorn python-multipart
  3) Audiveris (무료 오픈소스 OMR 프로그램) 설치 후
     - Windows 기본 경로: C:\\Program Files\\Audiveris\\Audiveris.exe
     - macOS 기본 경로:   /Applications/Audiveris.app/Contents/MacOS/Audiveris
     - Linux:             audiveris (PATH 등록 시 자동 인식)

실행 방법:
  - 로컬 실행: uvicorn omr_server:app --reload --port 8000
  - 클라우드 실행: python omr_server.py (PORT 환경변수 자동 사용, 기본 7860)
"""

import os
import shutil
import subprocess
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

app = FastAPI(title="NoteCanvas OMR Server", version="1.1.0")

# 진행률 추적용 인메모리 작업 저장소
JOBS = {}

# 브라우저(로컬 HTML 파일 포함)에서 요청할 수 있도록 CORS 허용
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def find_audiveris_executable() -> Optional[str]:
    """시스템에서 Audiveris 실행 파일 경로를 자동으로 탐색합니다."""
    env_path = os.environ.get("AUDIVERIS_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    in_path = shutil.which("audiveris") or shutil.which("Audiveris")
    if in_path:
        return in_path

    # Windows 사용자별 설치 경로 및 최신 Audiveris 5.x 경로 추가 탐색
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        r"C:\Program Files\Audiveris\Audiveris.exe",
        r"C:\Program Files\Audiveris\bin\Audiveris.bat",
        r"C:\Program Files (x86)\Audiveris\Audiveris.exe",
        str(Path(local_app) / "Programs" / "Audiveris" / "Audiveris.exe") if local_app else "",
        str(Path(local_app) / "Audiveris" / "Audiveris.exe") if local_app else "",
        "/Applications/Audiveris.app/Contents/MacOS/Audiveris",
        "/usr/local/bin/audiveris",
        "/usr/bin/audiveris",
    ]
    for path in candidates:
        if path and Path(path).exists():
            return path
    return None


def extract_xml_from_mxl(mxl_path: Path) -> Optional[bytes]:
    """압축된 .mxl(MusicXML) 파일에서 실제 .xml 본문 데이터를 추출합니다."""
    try:
        with zipfile.ZipFile(mxl_path, "r") as zf:
            xml_names = [
                name
                for name in zf.namelist()
                if name.lower().endswith(".xml")
                and not name.upper().startswith("META-INF")
            ]
            if not xml_names:
                return None
            return zf.read(xml_names[0])
    except Exception:
        return None


@app.get("/health")
def health_check():
    """서버 상태 및 Audiveris 설치 여부를 반환합니다."""
    exe = find_audiveris_executable()
    return {
        "status": "ok",
        "audiveris_found": exe is not None,
        "audiveris_path": exe,
    }


@app.get("/job-status/{job_id}")
def get_job_status(job_id: str):
    """변환 작업의 현재 진행률(%)과 단계 메시지를 반환합니다."""
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")
    return {
        "job_id": job_id,
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "error": job.get("error"),
    }


@app.get("/job-result/{job_id}")
def get_job_result(job_id: str):
    """완료된 변환 작업의 MusicXML 결과를 반환합니다."""
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")
    if job["status"] == "error":
        raise HTTPException(status_code=422, detail=job.get("error") or "변환 실패")
    if job["status"] != "done" or not job.get("xml_bytes"):
        raise HTTPException(status_code=202, detail="아직 변환 중입니다.")

    xml_bytes = job["xml_bytes"]
    encoded_name = quote(f"{job['stem']}.xml")
    # 메모리 정리
    JOBS.pop(job_id, None)
    return Response(
        content=xml_bytes,
        media_type="application/xml",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        },
    )


def _run_audiveris_job(job_id: str, audiveris_exe: str, pdf_bytes: bytes, filename: str):
    """백그라운드 스레드에서 Audiveris를 실행하며 실시간 진행률을 업데이트합니다."""
    job = JOBS[job_id]
    try:
        with tempfile.TemporaryDirectory(prefix="notecanvas_omr_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_pdf = tmp_path / "input.pdf"
            out_dir = tmp_path / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            input_pdf.write_bytes(pdf_bytes)

            job["progress"] = 10
            job["stage"] = "PDF 파일 준비 완료 · Audiveris 실행 중..."

            cmd = [
                audiveris_exe,
                "-batch",
                "-transcribe",
                "-export",
                "-output",
                str(out_dir),
                "--",
                str(input_pdf),
            ]

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            log_lines = []
            stage_map = [
                ("LOAD", 18, "악보 페이지 불러오는 중..."),
                ("BINARY", 28, "흑백/노이즈 보정 중..."),
                ("SCALE", 36, "오선지 간격 분석 중..."),
                ("GRID", 46, "오선지 및 마디선 인식 중..."),
                ("HEADERS", 54, "음자리표/박자표 인식 중..."),
                ("STEM", 62, "음표 기둥 인식 중..."),
                ("REDUCTION", 70, "기호 정리 중..."),
                ("SYMBOLS", 78, "음표/쉼표/임시표 인식 중..."),
                ("RHYTHM", 86, "박자 및 리듬 계산 중..."),
                ("PAGE", 90, "페이지 구조 최종 정리 중..."),
                ("EXPORT", 94, "MusicXML 파일 생성 중..."),
            ]

            if proc.stdout:
                for raw_line in iter(proc.stdout.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    log_lines.append(line)
                    upper = line.upper()
                    for key, pct, label in stage_map:
                        if key in upper and pct > job["progress"]:
                            job["progress"] = pct
                            job["stage"] = label
                            break

            proc.wait(timeout=180)

            xml_files = list(out_dir.rglob("*.xml"))
            mxl_files = list(out_dir.rglob("*.mxl"))
            xml_bytes: Optional[bytes] = None
            if xml_files:
                xml_bytes = xml_files[0].read_bytes()
            elif mxl_files:
                xml_bytes = extract_xml_from_mxl(mxl_files[0])

            if not xml_bytes:
                tail = "\n".join(log_lines[-8:])
                job["status"] = "error"
                job["error"] = f"악보 인식 결과를 생성하지 못했습니다. {tail[-350:]}"
                return

            job["progress"] = 100
            job["stage"] = "변환 완료!"
            job["xml_bytes"] = xml_bytes
            job["stem"] = Path(filename).stem
            job["status"] = "done"
    except subprocess.TimeoutExpired:
        job["status"] = "error"
        job["error"] = "PDF 변환 시간이 초과되었습니다(3분). 페이지 수가 적은 악보로 시도해 주세요."
    except Exception as exc:
        job["status"] = "error"
        job["error"] = f"Audiveris 실행 중 오류가 발생했습니다: {exc}"


@app.post("/convert-pdf-start")
async def start_convert_pdf(file: UploadFile = File(...)):
    """PDF 변환 작업을 비동기로 시작하고 진행률 조회용 job_id를 반환합니다."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="PDF 파일만 변환할 수 있습니다.")

    audiveris_exe = find_audiveris_executable()
    if not audiveris_exe:
        raise HTTPException(
            status_code=503,
            detail="Audiveris 실행 파일을 찾을 수 없습니다.",
        )

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="빈 PDF 파일입니다.")

    job_id = str(uuid.uuid4())
    JOBS[job_id] = {
        "status": "running",
        "progress": 5,
        "stage": "변환 작업 대기열 등록 완료...",
        "error": None,
        "xml_bytes": None,
        "stem": Path(file.filename).stem,
    }

    t = threading.Thread(
        target=_run_audiveris_job,
        args=(job_id, audiveris_exe, pdf_bytes, file.filename),
        daemon=True,
    )
    t.start()
    return {"job_id": job_id}


@app.post("/convert-pdf")
async def convert_pdf_to_musicxml(file: UploadFile = File(...)):
    """
    업로드된 PDF 악보를 Audiveris CLI로 변환해 MusicXML(.xml)로 반환합니다.
    """
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="PDF 파일만 변환할 수 있습니다.")

    audiveris_exe = find_audiveris_executable()
    if not audiveris_exe:
        raise HTTPException(
            status_code=503,
            detail=(
                "Audiveris 실행 파일을 찾을 수 없습니다. "
                "Audiveris를 설치하거나 AUDIVERIS_PATH 환경변수를 설정해 주세요."
            ),
        )

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="빈 PDF 파일입니다.")

    with tempfile.TemporaryDirectory(prefix="notecanvas_omr_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        input_pdf = tmp_path / "input.pdf"
        out_dir = tmp_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        input_pdf.write_bytes(pdf_bytes)

        cmd = [
            audiveris_exe,
            "-batch",
            "-transcribe",
            "-export",
            "-output",
            str(out_dir),
            "--",
            str(input_pdf),
        ]

        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=180,
            )
            stdout_text = (proc.stdout or b"").decode("utf-8", errors="replace")
            stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            raise HTTPException(
                status_code=504,
                detail="PDF 변환 시간이 초과되었습니다(3분). 페이지 수가 적은 악보로 시도해 주세요.",
            )
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Audiveris 실행 중 오류가 발생했습니다: {exc}",
            )

        xml_files = list(out_dir.rglob("*.xml"))
        mxl_files = list(out_dir.rglob("*.mxl"))

        xml_bytes: Optional[bytes] = None
        if xml_files:
            xml_bytes = xml_files[0].read_bytes()
        elif mxl_files:
            xml_bytes = extract_xml_from_mxl(mxl_files[0])

        if not xml_bytes:
            stderr_tail = (stderr_text or stdout_text or "")[-400:]
            raise HTTPException(
                status_code=422,
                detail=f"악보 인식 결과를 생성하지 못했습니다. {stderr_tail}",
            )

        safe_stem = Path(file.filename).stem
        encoded_name = quote(f"{safe_stem}.xml")
        return Response(
            content=xml_bytes,
            media_type="application/xml",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
            },
        )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 7860))
    uvicorn.run("omr_server:app", host="0.0.0.0", port=port)

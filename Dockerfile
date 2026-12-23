# Java(Audiveris 실행용) + Python 환경 기반 이미지
FROM python:3.11-slim

WORKDIR /app

# 필수 시스템 패키지 및 OpenJDK 설치
RUN apt-get update && apt-get install -y --no-install-recommends \
    openjdk-17-jre-headless \
    wget \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Audiveris 최신 릴리스 설치 (환경에 맞게 경로 심볼릭 링크 연결)
# 참고: 실제 배포 시 GitHub Releases의 .deb 파일 URL로 교체하거나 audiveris 패키지를 설치하세요.
ENV AUDIVERIS_PATH=/usr/local/bin/audiveris

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY omr_server.py .

# Render/Koyeb의 동적 PORT 환경변수 자동 사용 (기본 7860)
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "uvicorn omr_server:app --host 0.0.0.0 --port ${PORT}"]

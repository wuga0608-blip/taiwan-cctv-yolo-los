FROM python:3.15.2-slim

ARG BUILD_SHA=unknown
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 CCTV_DATA_DIR=/data CCTV_MODEL_PATH=/app/yolo11n.pt \
    CCTV_REQUIRE_CLOUD_AUTH=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \
    YOLO_CONFIG_DIR=/tmp/ultralytics

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl libgl1 libglib2.0-0 python3-tk tk tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN printf '%s\n' "$BUILD_SHA" > /app/build-sha
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
      torch==2.15.0+cpu torchvision==0.29.2+cpu \
    && python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt

ARG YOLO_MODEL_SHA256=0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1
RUN curl --fail --location --retry 3 -o /app/yolo11n.pt \
      https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt \
    && echo "$YOLO_MODEL_SHA256  /app/yolo11n.pt" | sha256sum -c - \
    && mkdir /data && chown 10001:10001 /data

COPY web_app.py taiwan_cctv_yolo_system.py traffic_los.py cctv_catalog.py public_city_catalog.json town_boundaries_1140318.json.gz ./
COPY web/ web/
USER 10001:10001
EXPOSE 8080
CMD ["python", "web_app.py"]

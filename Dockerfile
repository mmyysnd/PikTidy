FROM node:24-bookworm-slim AS web
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 PIKTIDY_HOME=/data PIKTIDY_KEY_FILE=/keys/master.key PIKTIDY_WEB_DIR=/app/web/dist
COPY requirements.lock pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.lock
COPY backend/ ./backend/
RUN pip install --no-cache-dir --no-deps .
COPY tools/bundle_mihomo.py /tmp/bundle_mihomo.py
RUN python /tmp/bundle_mihomo.py
ENV PIKTIDY_MIHOMO_BINARY=/usr/local/bin/mihomo
COPY --from=web /build/web/dist/ ./web/dist/
EXPOSE 8090
ENTRYPOINT ["python", "-m", "piktidy_v2"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8090", "--no-import"]

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml constraints.txt ./
COPY careloop/__init__.py careloop/__init__.py
RUN pip install -c constraints.txt -e .
COPY . .
RUN useradd --system careloop && chown -R careloop data
USER careloop
EXPOSE 8000
# Creates the tables, adds the sample members on the first start only, then serves.
CMD ["sh", "-c", "python -m careloop migrate && python -m careloop seed --if-empty && exec uvicorn --factory careloop.web.app:create_app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips '*'"]

FROM python:3.11-slim
WORKDIR /app
ARG PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple/
COPY requirements.txt ./
RUN pip install --no-cache-dir -i "$PYPI_MIRROR" -r requirements.txt
COPY app.py ./
COPY static/ ./static/
EXPOSE 290
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:290/health', timeout=3)"]
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "290"]

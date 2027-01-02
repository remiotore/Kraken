FROM python:3.11-slim

WORKDIR /app

# TA-Lib (C library) required by the Python ta-lib package.
# Debian does not ship ta-lib, so we build it from source.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential python3-dev wget ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    wget -q https://prdownloads.sourceforge.net/ta-lib/ta-lib-0.4.0-src.tar.gz -O /tmp/ta-lib.tar.gz && \
    tar -xzf /tmp/ta-lib.tar.gz -C /tmp && \
    (cd /tmp/ta-lib && ./configure --prefix=/usr && make && make install) && \
    rm -rf /tmp/ta-lib /tmp/ta-lib.tar.gz

COPY app/requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY app/app.py ./app/app.py
COPY app/__init__.py ./app/__init__.py
COPY app/src ./app/src

# Puerto del dashboard Flask.
EXPOSE 5002

CMD ["python", "app/app.py"]

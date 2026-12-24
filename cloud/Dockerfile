FROM python:3.12-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 WQ_CLOUD=1 HOME=/data
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends ca-certificates ffmpeg libpulse0 fonts-noto-cjk tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 weiqiao \
    && useradd --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin weiqiao
WORKDIR /app
COPY cloud/requirements.txt /app/cloud/requirements.txt
RUN pip install --no-cache-dir -r cloud/requirements.txt
COPY native_runtime.py runtime_platform.py /app/
COPY cloud/download_runtime.py /app/cloud/download_runtime.py
RUN python cloud/download_runtime.py
COPY . /app
RUN ln -s /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc /app/vendor/NotoSansCJKsc-Regular.otf \
    && (test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc && ln -s /usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc /app/vendor/NotoSansCJKsc-Bold.otf || true) \
    && mkdir /data && chown 10001:10001 /data
USER 10001:10001
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "cloud.portal"]

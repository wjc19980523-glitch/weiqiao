FROM python:3.12-alpine
WORKDIR /app
COPY gateway.py /app/gateway.py
USER 65534:65534
CMD ["python", "-B", "/app/gateway.py"]

FROM python:3.13-alpine
RUN apk add --no-cache tzdata
COPY run.py /run.py
CMD ["python3", "-I", "-B", "-u", "/run.py"]

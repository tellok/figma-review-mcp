FROM golang:1.27-bookworm AS build
WORKDIR /src
COPY scanner/main.go .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /figscan main.go

FROM python:3.12-slim-bookworm
WORKDIR /app
COPY --from=build /figscan /app/figscan
COPY engine.py service.py prewarm.py review.py preview.py report.html ./
ENV PYTHONDONTWRITEBYTECODE=1 SQLITE_TMPDIR=/cache
CMD ["python","-u","service.py"]

FROM --platform=$BUILDPLATFORM golang:1.27-bookworm AS build
WORKDIR /src
COPY scanner/ .
ARG TARGETARCH
RUN GOOS=linux GOARCH=$TARGETARCH CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /figscan .

FROM python:3.12-slim-bookworm
WORKDIR /app
COPY --from=build /figscan /app/figscan
COPY engine.py service.py prewarm.py aggregate.py quick.py ./
ENV PYTHONDONTWRITEBYTECODE=1 SQLITE_TMPDIR=/cache
CMD ["python","-u","service.py"]

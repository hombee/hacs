FROM golang:1.26-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags="-s -w" -o /media-gateway .
FROM alpine:3.23
RUN apk add --no-cache ca-certificates ffmpeg
COPY --from=build /media-gateway /
ENTRYPOINT ["/media-gateway"]

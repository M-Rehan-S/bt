.PHONY: build test race localtest

build:
	mkdir -p bin
	CGO_ENABLED=0 go build -o bin/tracker ./cmd/tracker
	CGO_ENABLED=0 go build -o bin/client ./cmd/client
	CGO_ENABLED=0 go build -o bin/mktorrent ./cmd/mktorrent
	CGO_ENABLED=0 go build -o bin/infohash ./cmd/infohash

test:
	go test ./... -count=1

race:
	go build -race -o bin/client-race ./cmd/client

localtest:
	bash scripts/localtest.sh 4 p2p
	bash scripts/localtest.sh 4 cs

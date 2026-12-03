.PHONY: build test race localtest bench bench-dry status analyze

build:
	mkdir -p bin
	CGO_ENABLED=0 go build -trimpath -buildvcs=false -o bin/tracker ./cmd/tracker
	CGO_ENABLED=0 go build -trimpath -buildvcs=false -o bin/client ./cmd/client
	CGO_ENABLED=0 go build -trimpath -buildvcs=false -o bin/mktorrent ./cmd/mktorrent
	CGO_ENABLED=0 go build -trimpath -buildvcs=false -o bin/infohash ./cmd/infohash

test:
	go test ./... -count=1

race:
	go build -race -o bin/client-race ./cmd/client

localtest:
	bash scripts/localtest.sh 4 p2p
	bash scripts/localtest.sh 4 cs

bench:
	sudo python3 harness/run_matrix.py

bench-dry:
	sudo python3 harness/run_matrix.py --reps 1 --results-dir results_dry

status:
	python3 harness/run_matrix.py --status

analyze:
	python3 harness/analyze.py

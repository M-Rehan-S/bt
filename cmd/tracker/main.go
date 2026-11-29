package main

import (
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"

	"github.com/M-Rehan-S/bt/internal/tracker"
)

func main() {
	port := flag.Int("port", 8000, "tracker listen port")
	interval := flag.Int("interval", 2, "re-announce interval in seconds")
	flag.Parse()

	ln, err := net.Listen("tcp4", fmt.Sprintf(":%d", *port))
	if err != nil {
		log.Fatalf("tracker listen: %v", err)
	}

	fmt.Printf("tracker listening on %s (interval=%ds)\n", ln.Addr().String(), *interval)
	srv := tracker.NewServer(*interval)
	if err := http.Serve(ln, srv); err != nil {
		log.Fatalf("tracker serve: %v", err)
	}
}

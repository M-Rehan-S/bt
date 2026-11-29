package tracker

import (
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"sort"
	"strconv"
	"sync"
	"time"

	"github.com/M-Rehan-S/bt/internal/bencode"
)

type peer struct {
	ip       net.IP
	port     uint16
	lastSeen time.Time
}

// Server implements a minimal BEP 3/23 HTTP tracker serving compact IPv4 peers.
type Server struct {
	mu       sync.RWMutex
	peers    map[[20]byte]map[[20]byte]*peer
	interval int
	logOut   io.Writer
}

// NewServer creates a tracker handler returning the given re-announce interval (default 2s).
func NewServer(interval int) *Server {
	if interval <= 0 {
		interval = 2
	}
	return &Server{
		peers:    make(map[[20]byte]map[[20]byte]*peer),
		interval: interval,
		logOut:   os.Stdout,
	}
}

// ServeHTTP dispatches /announce requests.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/announce" {
		http.NotFound(w, r)
		return
	}
	if r.Method != http.MethodGet {
		writeFailure(w, "method not allowed")
		return
	}
	s.handleAnnounce(w, r)
}

func (s *Server) handleAnnounce(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()

	infoHashStr := q.Get("info_hash")
	if len(infoHashStr) != 20 {
		writeFailure(w, "missing or invalid info_hash")
		return
	}
	peerIDStr := q.Get("peer_id")
	if len(peerIDStr) != 20 {
		writeFailure(w, "missing or invalid peer_id")
		return
	}
	portStr := q.Get("port")
	portNum, err := strconv.Atoi(portStr)
	if err != nil || portNum < 1 || portNum > 65535 {
		writeFailure(w, "missing or invalid port")
		return
	}

	var infoHash, peerID [20]byte
	copy(infoHash[:], infoHashStr)
	copy(peerID[:], peerIDStr)

	host, _, splitErr := net.SplitHostPort(r.RemoteAddr)
	if splitErr != nil {
		host = r.RemoteAddr
	}
	ip4 := net.ParseIP(host).To4()

	var addrs []string
	s.mu.Lock()
	swarmPeers := s.peers[infoHash]
	if swarmPeers == nil {
		swarmPeers = make(map[[20]byte]*peer)
		s.peers[infoHash] = swarmPeers
	}
	if ip4 != nil {
		ipCopy := make(net.IP, 4)
		copy(ipCopy, ip4)
		swarmPeers[peerID] = &peer{
			ip:       ipCopy,
			port:     uint16(portNum),
			lastSeen: time.Now(),
		}
	}
	for pid, p := range swarmPeers {
		// Exclude requester by peer ID (not IP, since localhost peers share 127.0.0.1).
		if pid == peerID {
			continue
		}
		addrs = append(addrs, net.JoinHostPort(p.ip.String(), strconv.Itoa(int(p.port))))
	}
	s.mu.Unlock()

	sort.Strings(addrs)
	compact := EncodePeers(addrs)

	if s.logOut != nil {
		ipStr := "non-ipv4"
		if ip4 != nil {
			ipStr = ip4.String()
		}
		fmt.Fprintf(s.logOut, "%s announce info_hash=%x peer_id=...%x addr=%s:%d event=%q left=%s peers=%d\n",
			time.Now().Format("15:04:05.000"),
			infoHash, peerID[16:], ipStr, portNum, q.Get("event"), q.Get("left"), len(addrs))
	}

	resp, err := bencode.Encode(map[string]interface{}{
		"interval": s.interval,
		"peers":    compact,
	})
	if err != nil {
		http.Error(w, "encode error", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/plain")
	_, _ = w.Write(resp)
}

func writeFailure(w http.ResponseWriter, reason string) {
	resp, err := bencode.Encode(map[string]interface{}{
		"failure reason": reason,
	})
	if err != nil {
		http.Error(w, reason, http.StatusBadRequest)
		return
	}
	w.Header().Set("Content-Type", "text/plain")
	_, _ = w.Write(resp)
}

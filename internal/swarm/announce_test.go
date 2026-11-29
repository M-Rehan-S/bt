package swarm

import (
	"bytes"
	"context"
	"crypto/sha1"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/M-Rehan-S/bt/internal/bencode"
	"github.com/M-Rehan-S/bt/internal/tracker"
	"github.com/M-Rehan-S/bt/internal/wire"
)

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.String()
}

func TestAnnounceURLBinaryRoundTripWithTracker(t *testing.T) {
	srv := tracker.NewServer(2)
	ts := httptest.NewServer(srv)
	defer ts.Close()

	infoHash := [20]byte{
		0x00, 0xff, 0x2b, 0x25, 0x20,
		0x01, 0x02, 0x7f, 0x80, 0xfe,
		0x10, 0x20, 0x2b, 0x25, 0x00,
		0xaa, 0xbb, 0xcc, 0xdd, 0xee,
	}
	peer1 := [20]byte{'-', 'R', 'Z', '0', '0', '0', '1', '-', 0x00, 0xff, '+', '%', ' ', 1, 2, 3, 4, 5, 6, 7}
	peer2 := [20]byte{'-', 'R', 'Z', '0', '0', '0', '1', '-', 0x01, 0xfe, ' ', '%', '+', 7, 6, 5, 4, 3, 2, 1}

	client := &http.Client{Timeout: 2 * time.Second}
	u1, err := buildAnnounceURL(ts.URL+"/announce", infoHash, peer1, 6881, 0, 0, 1000, "started")
	if err != nil {
		t.Fatal(err)
	}
	peers1, iv1, err := doAnnounce(context.Background(), client, u1)
	if err != nil {
		t.Fatalf("peer1 doAnnounce error: %v", err)
	}
	if iv1 != 2*time.Second || len(peers1) != 0 {
		t.Fatalf("peer1 got peers=%v interval=%v", peers1, iv1)
	}

	u2, err := buildAnnounceURL(ts.URL+"/announce", infoHash, peer2, 6882, 0, 0, 1000, "started")
	if err != nil {
		t.Fatal(err)
	}
	peers2, iv2, err := doAnnounce(context.Background(), client, u2)
	if err != nil {
		t.Fatalf("peer2 doAnnounce error: %v", err)
	}
	if iv2 != 2*time.Second || !reflect.DeepEqual(peers2, []string{"127.0.0.1:6881"}) {
		t.Fatalf("peer2 got peers=%v interval=%v, want [127.0.0.1:6881]", peers2, iv2)
	}
}

func TestAnnounceLoopEventsFailureAndInterval(t *testing.T) {
	type callRecord struct {
		event string
		left  string
		port  string
	}
	var (
		mu    sync.Mutex
		calls []callRecord
		reqNo int
	)

	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		reqNo++
		n := reqNo
		calls = append(calls, callRecord{
			event: r.URL.Query().Get("event"),
			left:  r.URL.Query().Get("left"),
			port:  r.URL.Query().Get("port"),
		})
		mu.Unlock()

		if n == 1 {
			http.Error(w, "temporary failure", http.StatusInternalServerError)
			return
		}
		resp, _ := bencode.Encode(map[string]interface{}{
			"interval": 1,
			"peers":    tracker.EncodePeers([]string{"127.0.0.1:6881"}),
		})
		_, _ = w.Write(resp)
	}))
	defer ts.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var stats Stats
	var leftBytes atomic.Int64
	leftBytes.Store(512)
	events := make(chan any, 16)
	var diag syncBuffer

	done := make(chan struct{})
	go func() {
		defer close(done)
		announceLoop(ctx, ts.URL+"/announce", [20]byte{1}, makePeerID('A'), 6882, &stats, &leftBytes, "l1", &diag, events)
	}()

	// After first failed announce (2s default), 2nd announce succeeds with interval=1s,
	// then 3rd announce occurs ~1s later with empty event and updated left=0.
	var addrsGot int
	deadline := time.After(6 * time.Second)
	for addrsGot < 2 {
		select {
		case ev := <-events:
			ae, ok := ev.(addrsFoundEvent)
			if !ok {
				t.Fatalf("unexpected event %T", ev)
			}
			if !reflect.DeepEqual(ae.addrs, []string{"127.0.0.1:6881"}) {
				t.Fatalf("got addrs %v", ae.addrs)
			}
			addrsGot++
			if addrsGot == 1 {
				leftBytes.Store(0)
			}
		case <-deadline:
			t.Fatalf("timed out waiting for 2 successful announces (got %d)", addrsGot)
		}
	}
	cancel()
	<-done

	mu.Lock()
	defer mu.Unlock()
	if len(calls) < 3 {
		t.Fatalf("expected at least 3 announce calls, got %+v", calls)
	}
	if calls[0].event != "started" || calls[1].event != "started" || calls[2].event != "" {
		t.Fatalf("unexpected event sequence: %+v", calls)
	}
	if calls[1].left != "512" || calls[2].left != "0" || calls[1].port != "6882" {
		t.Fatalf("unexpected params: %+v", calls)
	}
	if !strings.Contains(diag.String(), "announce failed") {
		t.Fatalf("expected stderr diagnostic for failed announce, got %q", diag.String())
	}
}

func TestKnownAddrAndTieBreakBeforePeerState(t *testing.T) {
	tor, _ := makeTestTorrentAndData(t, 64, 32)
	store, err := OpenStorage(filepath.Join(t.TempDir(), "out.bin"), tor, false)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var wg sync.WaitGroup
	var diag syncBuffer
	ourID := makePeerID('Z')   // larger than peerA
	peerAID := makePeerID('A') // smaller than ourID

	c := &coordinator{
		ctx:         ctx,
		cfg:         Config{Torrent: tor, Seed: true, Name: "l2", PeerID: ourID},
		store:       store,
		logger:      &Logger{},
		stats:       &Stats{},
		diagOut:     &diag,
		events:      make(chan any, 16),
		wg:          &wg,
		rng:         newCoordinatorRNG(),
		listenPort:  6882,
		localIPs:    map[[4]byte]bool{{10, 0, 0, 4}: true},
		numPieces:   2,
		ourBitfield: wire.NewBitfield(2),
		pieces:      initPieces(2, true),
		peers:       make(map[*peerConn]*peerState),
		byPeerID:    make(map[[20]byte]*peerConn),
		knownAddr:   make(map[string][20]byte),
		dialing:     make(map[string]bool),
	}

	// Self-address filtering checks (localhost same port vs Mininet other IP same port).
	if !c.isSelfAddr("127.0.0.1:6882") || !c.isSelfAddr("10.0.0.4:6882") {
		t.Fatal("expected own addresses to be recognized by isSelfAddr")
	}
	if c.isSelfAddr("127.0.0.1:6881") || c.isSelfAddr("10.0.0.3:6882") {
		t.Fatal("other peer address wrongly treated as self")
	}

	// 1. Peer A connects inbound (ephemeral source port). Because ourID > peerAID,
	// this inbound connection must win any tie-break.
	in1, in2 := net.Pipe()
	defer in1.Close()
	defer in2.Close()
	go func() {
		for {
			if _, err := wire.ReadMessage(in2); err != nil {
				return
			}
		}
	}()

	c.handlePeerConnected(peerConnectedEvent{
		conn:     in1,
		peerID:   peerAID,
		outbound: false,
	})
	if len(c.peers) != 1 {
		t.Fatalf("expected 1 peer after inbound connect, got %d", len(c.peers))
	}
	winningPC := c.byPeerID[peerAID]
	winningPS := c.peers[winningPC]

	// 2. Outbound dial to "127.0.0.1:6881" finishes handshake and learns peerAID.
	// Since peerAID < ourID, outbound loses tie-break BEFORE creating peer state.
	out1, out2 := net.Pipe()
	defer out2.Close()
	c.dialing["127.0.0.1:6881"] = true
	c.handlePeerConnected(peerConnectedEvent{
		conn:     out1,
		peerID:   peerAID,
		dialAddr: "127.0.0.1:6881",
		outbound: true,
	})

	if len(c.peers) != 1 || c.byPeerID[peerAID] != winningPC || c.peers[winningPC] != winningPS {
		t.Fatalf("losing duplicate should never enter or replace coordinator peer table")
	}
	if gotID, ok := c.knownAddr["127.0.0.1:6881"]; !ok || gotID != peerAID {
		t.Fatalf("expected knownAddr[127.0.0.1:6881] = peerAID, got (%x, %v)", gotID, ok)
	}
	if !strings.Contains(diag.String(), "duplicate") || !strings.Contains(diag.String(), "kept incoming") {
		t.Fatalf("expected duplicate tie-break diagnostic on stderr, got:\n%s", diag.String())
	}

	// 3. Subsequent announce listing 127.0.0.1:6881 must NOT redial while peerA is connected.
	c.dialAddresses([]string{"127.0.0.1:6881", "127.0.0.1:6882"})
	if len(c.dialing) != 0 {
		t.Fatalf("expected no redials for connected knownAddr or self addr, dialing=%v", c.dialing)
	}

	// 4. Once peerA disconnects, 127.0.0.1:6881 becomes eligible for dialing again.
	winningPC.close()
	c.handlePeerGone(winningPC)
	if len(c.peers) != 0 {
		t.Fatalf("expected 0 peers after disconnect, got %d", len(c.peers))
	}
	// Cancel ctx first so any spawned dialer exits quickly.
	cancel()
	c.dialAddresses([]string{"127.0.0.1:6881"})
	if !c.dialing["127.0.0.1:6881"] {
		t.Fatal("expected 127.0.0.1:6881 to be dialed again after peerA disconnected")
	}
	wg.Wait()
}

func TestSimultaneousDialTieBreakSurvivesOnce(t *testing.T) {
	tor, data := makeTestTorrentAndData(t, 64, 32)
	tor.InfoHash = sha1.Sum([]byte("tiebreak-simultaneous-test"))

	dir := t.TempDir()
	p1Path := filepath.Join(dir, "p1.bin")
	p2Path := filepath.Join(dir, "p2.bin")
	if err := os.WriteFile(p1Path, data, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p2Path, data, 0o644); err != nil {
		t.Fatal(err)
	}

	// Peer 1 < Peer 2 lexicographically.
	id1 := makePeerID('1')
	id2 := makePeerID('2')

	// Two trackers or one mock tracker that returns the other peer's real port once both start.
	var (
		mu    sync.Mutex
		addrs = make(map[[20]byte]string)
	)
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		pidStr := r.URL.Query().Get("peer_id")
		portStr := r.URL.Query().Get("port")
		var pid [20]byte
		copy(pid[:], pidStr)

		mu.Lock()
		addrs[pid] = net.JoinHostPort("127.0.0.1", portStr)
		var out []string
		for k, a := range addrs {
			if k != pid {
				out = append(out, a)
			}
		}
		mu.Unlock()

		resp, _ := bencode.Encode(map[string]interface{}{
			"interval": 1,
			"peers":    tracker.EncodePeers(out),
		})
		_, _ = w.Write(resp)
	}))
	defer ts.Close()

	_, stop1 := startTestSwarm(t, Config{
		Torrent:    tor,
		OutPath:    p1Path,
		Seed:       true,
		Port:       0,
		Name:       "p1",
		TrackerURL: ts.URL + "/announce",
		PeerID:     id1,
	})
	defer func() { _ = stop1() }()

	_, stop2 := startTestSwarm(t, Config{
		Torrent:    tor,
		OutPath:    p2Path,
		Seed:       true,
		Port:       0,
		Name:       "p2",
		TrackerURL: ts.URL + "/announce",
		PeerID:     id2,
	})
	defer func() { _ = stop2() }()

	// Let them discover each other and settle over 2 announce cycles.
	time.Sleep(1500 * time.Millisecond)

	if err := stop1(); err != nil {
		t.Fatalf("p1 error: %v", err)
	}
	if err := stop2(); err != nil {
		t.Fatalf("p2 error: %v", err)
	}
}

func TestTrackerDiscoverySeedPlusThreeLeechers(t *testing.T) {
	// 120,000 bytes across 3 pieces (40,000 B pieces, shorter 3rd piece? 100,000 -> 40k, 40k, 20k).
	tor, data := makeTestTorrentAndData(t, 100000, 40000)
	tor.InfoHash = sha1.Sum([]byte("tracker-seed-plus-3-leechers"))

	srv := tracker.NewServer(1)
	ts := httptest.NewServer(srv)
	defer ts.Close()
	// Quiet tracker stdout during unit test by writing directly to discard?
	// Keep default or leave as-is; test stays clean.
	_ = io.Discard

	dir := t.TempDir()
	seedPath := filepath.Join(dir, "seed.bin")
	if err := os.WriteFile(seedPath, data, 0o644); err != nil {
		t.Fatal(err)
	}

	_, stopSeed := startTestSwarm(t, Config{
		Torrent:    tor,
		OutPath:    seedPath,
		Seed:       true,
		Port:       0,
		Name:       "seed",
		LogPath:    filepath.Join(dir, "seed.jsonl"),
		TrackerURL: ts.URL + "/announce",
		PeerID:     makePeerID('S'),
	})
	defer func() {
		if err := stopSeed(); err != nil {
			t.Errorf("seed Run error: %v", err)
		}
	}()

	type leecher struct {
		outPath string
		logPath string
		stop    func() error
	}
	var leechers []leecher
	for i := 1; i <= 3; i++ {
		outP := filepath.Join(dir, fmt.Sprintf("l%d.bin", i))
		logP := filepath.Join(dir, fmt.Sprintf("l%d.jsonl", i))
		_, stop := startTestSwarm(t, Config{
			Torrent:    tor,
			OutPath:    outP,
			Port:       0,
			Name:       fmt.Sprintf("l%d", i),
			LogPath:    logP,
			TrackerURL: ts.URL + "/announce",
			PeerID:     makePeerID(byte('0' + i)),
		})
		l := leecher{outPath: outP, logPath: logP, stop: stop}
		defer func() {
			if err := l.stop(); err != nil {
				t.Errorf("leecher Run error: %v", err)
			}
		}()
		leechers = append(leechers, l)
	}

	for _, l := range leechers {
		waitForCompleteEvent(t, l.logPath, 10*time.Second)
	}
	for _, l := range leechers {
		if err := l.stop(); err != nil {
			t.Fatalf("stop leecher error: %v", err)
		}
	}
	if err := stopSeed(); err != nil {
		t.Fatalf("stopSeed error: %v", err)
	}

	for i, l := range leechers {
		got, err := os.ReadFile(l.outPath)
		if err != nil {
			t.Fatalf("read l%d output: %v", i+1, err)
		}
		if !bytes.Equal(got, data) {
			t.Fatalf("leecher %d output bytes do not match seed", i+1)
		}
	}
}

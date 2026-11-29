package swarm

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/M-Rehan-S/bt/internal/metainfo"
	"github.com/M-Rehan-S/bt/internal/wire"
)

const (
	statsInterval        = time.Second
	timeoutSweepInterval = time.Second
	peerRetryInterval    = 2 * time.Second
	rechokeInterval      = 3 * time.Second
	maxBlockLen          = 16384
	eventBufSize         = 256
)

// Config holds the runtime parameters for one BitTorrent client instance.
type Config struct {
	Torrent     *metainfo.Torrent
	OutPath     string
	Seed        bool
	NoUpload    bool
	Port        int
	Name        string
	LogPath     string
	TrackerURL  string   // override; empty means Torrent.Announce
	StaticPeers []string // "ip:port"; empty means use tracker
	PeerID      [20]byte // "-RZ0001-" + 12 random bytes
}

type peerConnectedEvent struct {
	conn     net.Conn
	peerID   [20]byte
	dialAddr string
	outbound bool
}

type dialFailedEvent struct {
	addr string
	err  error
}

type peerGoneEvent struct {
	pc *peerConn
}

type msgReceivedEvent struct {
	pc  *peerConn
	msg *wire.Message
}

type peerState struct {
	pc             *peerConn
	peerID         [20]byte
	peerChoking    bool
	amChoking      bool
	peerInterested bool
	amInterested   bool
	bitfield       wire.Bitfield
	inflight       map[blockKey]time.Time
	currentPiece   int
	lastRequestAt  time.Time
}

type coordinator struct {
	ctx        context.Context
	cfg        Config
	store      *Storage
	logger     *Logger
	stats      *Stats
	leftBytes  *atomic.Int64
	diagOut    io.Writer
	events     chan any
	wg         *sync.WaitGroup
	rng        *rand.Rand
	listenPort int
	localIPs   map[[4]byte]bool

	numPieces   int
	ourBitfield wire.Bitfield
	pieces      []pieceDownload
	book        *pieceBook
	donePieces  int
	completed   bool

	peers     map[*peerConn]*peerState
	byPeerID  map[[20]byte]*peerConn
	knownAddr map[string][20]byte
	dialing   map[string]bool

	discarded    map[string]uint64
	releases     map[string]uint64
	rechokeCount uint64
}

func (c *coordinator) countDiscard(cause string) {
	if c.discarded == nil {
		c.discarded = make(map[string]uint64)
	}
	c.discarded[cause]++
}

// Run initializes storage, listener, peer networking, and the coordinator loop,
// blocking until ctx is cancelled.
func Run(ctx context.Context, cfg Config) error {
	return run(ctx, cfg, nil)
}

func run(ctx context.Context, cfg Config, onListen func(net.Addr)) error {
	store, err := OpenStorage(cfg.OutPath, cfg.Torrent, cfg.Seed)
	if err != nil {
		return err
	}
	defer store.Close()

	logger, err := NewLogger(cfg.LogPath, cfg.Name)
	if err != nil {
		return err
	}
	defer logger.Close()

	ln, err := net.Listen("tcp4", fmt.Sprintf(":%d", cfg.Port))
	if err != nil {
		return fmt.Errorf("listen on port %d: %w", cfg.Port, err)
	}
	if onListen != nil {
		onListen(ln.Addr())
	}
	listenPort := ln.Addr().(*net.TCPAddr).Port

	stats := &Stats{}
	var leftBytes atomic.Int64
	if !cfg.Seed {
		leftBytes.Store(cfg.Torrent.Length)
	}
	logger.Start()

	numPieces := store.NumPieces()
	ourBF := wire.NewBitfield(numPieces)
	donePieces := 0
	if cfg.Seed {
		for i := 0; i < numPieces; i++ {
			ourBF.Set(i)
		}
		donePieces = numPieces
	}

	var wg sync.WaitGroup
	events := make(chan any, eventBufSize)

	coord := &coordinator{
		ctx:         ctx,
		cfg:         cfg,
		store:       store,
		logger:      logger,
		stats:       stats,
		leftBytes:   &leftBytes,
		diagOut:     os.Stderr,
		events:      events,
		wg:          &wg,
		rng:         newCoordinatorRNG(),
		listenPort:  listenPort,
		localIPs:    collectLocalIPs(),
		numPieces:   numPieces,
		ourBitfield: ourBF,
		pieces:      initPieces(numPieces, cfg.Seed),
		donePieces:  donePieces,
		completed:   cfg.Seed,
		peers:       make(map[*peerConn]*peerState),
		byPeerID:    make(map[[20]byte]*peerConn),
		knownAddr:   make(map[string][20]byte),
		dialing:     make(map[string]bool),
		discarded:   make(map[string]uint64),
		releases:    make(map[string]uint64),
	}
	coord.book = &pieceBook{pieces: coord.pieces}
	coord.book.sizes = make([]int, numPieces)
	for i := range coord.book.sizes {
		coord.book.sizes[i] = store.PieceSize(i)
	}

	wg.Add(1)
	go coord.acceptLoop(ln)

	var retryC <-chan time.Time
	if len(cfg.StaticPeers) > 0 {
		// Static peer mode (--peers): dial immediately and retry missing every 2s.
		coord.dialAddresses(cfg.StaticPeers)
		retryTicker := time.NewTicker(peerRetryInterval)
		defer retryTicker.Stop()
		retryC = retryTicker.C
	} else {
		trackerURL := cfg.TrackerURL
		if trackerURL == "" {
			trackerURL = cfg.Torrent.Announce
		}
		if trackerURL != "" {
			wg.Add(1)
			go func() {
				defer wg.Done()
				announceLoop(ctx, trackerURL, cfg.Torrent.InfoHash, cfg.PeerID, listenPort, stats, &leftBytes, cfg.Name, coord.diagOut, events)
			}()
		}
	}

	statsTicker := time.NewTicker(statsInterval)
	defer statsTicker.Stop()
	timeoutTicker := time.NewTicker(timeoutSweepInterval)
	defer timeoutTicker.Stop()
	rechokeTicker := time.NewTicker(rechokeInterval)
	defer rechokeTicker.Stop()

	loopErr := coord.loop(statsTicker.C, retryC, timeoutTicker.C, rechokeTicker.C)

	// Shutdown: close listener and all peers, wait for goroutines, then log final stats.
	_ = ln.Close()
	for pc, ps := range coord.peers {
		coord.releasePeerWork(ps, "disconnect")
		pc.close()
	}
	wg.Wait()
	coord.logDiagnosticSummary()

	logger.Stats(stats.Snapshot())
	return loopErr
}

func (c *coordinator) loop(statsC, retryC, timeoutC, rechokeC <-chan time.Time) error {
	for {
		select {
		case <-c.ctx.Done():
			return nil
		case <-statsC:
			c.logger.Stats(c.stats.Snapshot())
		case <-retryC:
			c.dialAddresses(c.cfg.StaticPeers)
		case now := <-timeoutC:
			c.sweepRequestTimeouts(now)
		case <-rechokeC:
			c.rechokeCount++
			c.applyChokerSelection()
		case rawEv := <-c.events:
			switch ev := rawEv.(type) {
			case addrsFoundEvent:
				c.dialAddresses(ev.addrs)
			case peerConnectedEvent:
				c.handlePeerConnected(ev)
			case dialFailedEvent:
				delete(c.dialing, ev.addr)
				if c.ctx.Err() == nil && ev.err != nil {
					c.diagf("[%s] dial failed addr=%s: %v\n", c.cfg.Name, ev.addr, ev.err)
				}
			case peerGoneEvent:
				c.handlePeerGone(ev.pc)
			case msgReceivedEvent:
				if err := c.handleMessage(ev.pc, ev.msg); err != nil {
					return err
				}
			}
		}
	}
}

func (c *coordinator) acceptLoop(ln net.Listener) {
	defer c.wg.Done()
	var connWg sync.WaitGroup
	defer connWg.Wait()

	for {
		rawConn, err := ln.Accept()
		if err != nil {
			return
		}
		connWg.Add(1)
		go func(rc net.Conn) {
			defer connWg.Done()
			conn, remoteID, err := handshakePeer(c.ctx, rc, c.cfg.Torrent.InfoHash, c.cfg.PeerID, c.stats)
			if err != nil {
				return
			}
			select {
			case c.events <- peerConnectedEvent{
				conn:     conn,
				peerID:   remoteID,
				outbound: false,
			}:
			case <-c.ctx.Done():
				_ = conn.Close()
			}
		}(rawConn)
	}
}

func (c *coordinator) dialAddresses(addrs []string) {
	for _, addr := range addrs {
		if c.isSelfAddr(addr) || c.dialing[addr] || c.isConnectedToAddr(addr) {
			continue
		}
		if pid, ok := c.knownAddr[addr]; ok {
			if _, connected := c.byPeerID[pid]; connected {
				continue
			}
		}
		c.dialing[addr] = true
		c.wg.Add(1)
		go c.dialPeer(addr)
	}
}

func (c *coordinator) isSelfAddr(addr string) bool {
	host, portStr, err := net.SplitHostPort(addr)
	if err != nil {
		return false
	}
	port, err := strconv.Atoi(portStr)
	if err != nil || port != c.listenPort {
		return false
	}
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(host).To4()
	if ip == nil {
		return false
	}
	if ip.IsLoopback() || ip.IsUnspecified() {
		return true
	}
	var key [4]byte
	copy(key[:], ip)
	return c.localIPs[key]
}

func collectLocalIPs() map[[4]byte]bool {
	ips := make(map[[4]byte]bool)
	ifaces, err := net.InterfaceAddrs()
	if err != nil {
		return ips
	}
	for _, a := range ifaces {
		var ip net.IP
		switch v := a.(type) {
		case *net.IPNet:
			ip = v.IP
		case *net.IPAddr:
			ip = v.IP
		}
		if ip4 := ip.To4(); ip4 != nil {
			var key [4]byte
			copy(key[:], ip4)
			ips[key] = true
		}
	}
	return ips
}

func (c *coordinator) isConnectedToAddr(addr string) bool {
	for pc := range c.peers {
		if pc.dialAddr == addr || pc.addr == addr {
			return true
		}
	}
	return false
}

func (c *coordinator) dialPeer(addr string) {
	defer c.wg.Done()
	dialer := &net.Dialer{Timeout: handshakeTimeout}
	rawConn, err := dialer.DialContext(c.ctx, "tcp", addr)
	if err != nil {
		select {
		case c.events <- dialFailedEvent{addr: addr, err: err}:
		case <-c.ctx.Done():
		}
		return
	}
	conn, remoteID, err := handshakePeer(c.ctx, rawConn, c.cfg.Torrent.InfoHash, c.cfg.PeerID, c.stats)
	if err != nil {
		select {
		case c.events <- dialFailedEvent{addr: addr, err: err}:
		case <-c.ctx.Done():
		}
		return
	}
	select {
	case c.events <- peerConnectedEvent{
		conn:     conn,
		peerID:   remoteID,
		dialAddr: addr,
		outbound: true,
	}:
	case <-c.ctx.Done():
		_ = conn.Close()
	}
}

func (c *coordinator) handlePeerConnected(ev peerConnectedEvent) {
	var previousUnchoked map[[20]byte]bool
	replacedPeer := false
	if ev.dialAddr != "" {
		delete(c.dialing, ev.dialAddr)
		// Cache address -> peerID learned from the handshake before any tie-break
		// so an inbound-winning connection also prevents repeated redials.
		c.knownAddr[ev.dialAddr] = ev.peerID
	}
	if existing, ok := c.byPeerID[ev.peerID]; ok {
		existingPS := c.peers[existing]
		// Tie-break duplicate connections: keep the one initiated by the smaller peer ID.
		weSmaller := bytes.Compare(c.cfg.PeerID[:], ev.peerID[:]) < 0
		newWins := (weSmaller && ev.outbound) || (!weSmaller && !ev.outbound)
		if !newWins {
			c.diagf("[%s] duplicate peer=%s: closed %s (%s), kept %s (%s)\n",
				c.cfg.Name, shortPeerID(ev.peerID),
				connDir(ev.outbound), ev.conn.RemoteAddr().String(),
				connDir(existing.outbound), existing.addr)
			_ = ev.conn.Close()
			return
		}
		c.diagf("[%s] duplicate peer=%s: closed %s (%s), kept %s (%s)\n",
			c.cfg.Name, shortPeerID(ev.peerID),
			connDir(existing.outbound), existing.addr,
			connDir(ev.outbound), ev.conn.RemoteAddr().String())
		if existingPS != nil {
			previousUnchoked = c.unchokedSnapshot()
			replacedPeer = true
			c.releasePeerWork(existingPS, "disconnect")
			delete(c.peers, existing)
		}
		existing.close()
		delete(c.byPeerID, ev.peerID)
		c.fillAllPipelines()
	}

	pc := newPeerConn(ev.conn, ev.dialAddr, ev.outbound, c.stats)
	ps := &peerState{
		pc:           pc,
		peerID:       ev.peerID,
		peerChoking:  true,
		amChoking:    true,
		inflight:     make(map[blockKey]time.Time),
		currentPiece: -1,
	}
	c.peers[pc] = ps
	c.byPeerID[ev.peerID] = pc
	if replacedPeer {
		c.refillUnchokeSlot()
		c.reportUnchokedChange(previousUnchoked, len(c.interestedPeerIDs()))
	}

	c.diagf("[%s] connected (%s) addr=%s peer=%s\n",
		c.cfg.Name, connDir(ev.outbound), pc.addr, shortPeerID(ev.peerID))

	c.wg.Add(2)
	go func() {
		defer c.wg.Done()
		pc.readLoop(c.ctx, c.events)
	}()
	go func() {
		defer c.wg.Done()
		pc.writeLoop()
	}()

	// Always send our bitfield immediately after the handshake (even if all zeros).
	bfCopy := append(wire.Bitfield(nil), c.ourBitfield...)
	pc.send(outItem{msg: &wire.Message{ID: wire.MsgBitfield, Payload: bfCopy}})
}

func (c *coordinator) diagf(format string, args ...any) {
	if c.diagOut != nil {
		_, _ = fmt.Fprintf(c.diagOut, diagTS()+" "+format, args...)
	}
}

func connDir(outbound bool) string {
	if outbound {
		return "outgoing"
	}
	return "incoming"
}

func shortPeerID(id [20]byte) string {
	for i := 0; i < 8; i++ {
		if id[i] < 0x20 || id[i] > 0x7e {
			return fmt.Sprintf("%x", id[:8])
		}
	}
	return fmt.Sprintf("%s%x", id[:8], id[8:12])
}

func (c *coordinator) handlePeerGone(pc *peerConn) {
	ps, ok := c.peers[pc]
	if !ok {
		return
	}
	before := c.unchokedSnapshot()
	c.releasePeerWork(ps, "disconnect")
	if cur := c.byPeerID[ps.peerID]; cur == pc {
		delete(c.byPeerID, ps.peerID)
	}
	delete(c.peers, pc)
	c.refillUnchokeSlot()
	c.reportUnchokedChange(before, len(c.interestedPeerIDs()))
	c.fillAllPipelines()
}

func (c *coordinator) handleMessage(pc *peerConn, msg *wire.Message) error {
	ps, ok := c.peers[pc]
	if !ok {
		if msg.ID == wire.MsgPiece {
			return c.handlePiece(pc, nil, msg)
		}
		return nil
	}

	switch msg.ID {
	case wire.MsgChoke:
		if !ps.peerChoking {
			ps.peerChoking = true
			c.releasePeerWork(ps, "choke")
			c.fillAllPipelines()
		}
	case wire.MsgUnchoke:
		ps.peerChoking = false
		c.fillPipeline(ps)
	case wire.MsgInterested:
		c.handlePeerInterested(ps)
	case wire.MsgNotInterested:
		c.handlePeerNotInterested(ps)
	case wire.MsgHave:
		c.handleHave(ps, msg)
	case wire.MsgBitfield:
		c.handleBitfield(ps, msg)
	case wire.MsgRequest:
		c.handleRequest(ps, msg)
	case wire.MsgPiece:
		return c.handlePiece(pc, ps, msg)
	default:
		// Ignore unknown message IDs per BEP 3 / PLAN.md 6.1.
	}
	return nil
}

func (c *coordinator) handleBitfield(ps *peerState, msg *wire.Message) {
	if len(msg.Payload) != len(c.ourBitfield) {
		ps.pc.close()
		return
	}
	bf := make(wire.Bitfield, len(msg.Payload))
	copy(bf, msg.Payload)
	ps.bitfield = bf
	c.updateInterest(ps)
	c.fillPipeline(ps)
}

func (c *coordinator) handleHave(ps *peerState, msg *wire.Message) {
	idx, err := wire.ParseHave(msg)
	if err != nil || idx >= uint32(c.numPieces) {
		return
	}
	if len(ps.bitfield) == 0 {
		ps.bitfield = wire.NewBitfield(c.numPieces)
	}
	ps.bitfield.Set(int(idx))
	c.updateInterest(ps)
	c.fillPipeline(ps)
}

func (c *coordinator) updateInterest(ps *peerState) {
	if c.cfg.Seed {
		return
	}
	want := false
	for i := 0; i < c.numPieces; i++ {
		if !c.ourBitfield.Has(i) && ps.bitfield.Has(i) {
			want = true
			break
		}
	}
	if want == ps.amInterested {
		return
	}
	ps.amInterested = want
	id := byte(wire.MsgNotInterested)
	if want {
		id = wire.MsgInterested
	}
	ps.pc.send(outItem{msg: &wire.Message{ID: id}})
}

func (c *coordinator) handleRequest(ps *peerState, msg *wire.Message) {
	if ps.amChoking || c.cfg.NoUpload {
		return
	}
	idx, begin, length, err := wire.ParseRequest(msg)
	if err != nil {
		return
	}
	if idx >= uint32(c.numPieces) {
		return
	}
	pIdx := int(idx)
	if !c.ourBitfield.Has(pIdx) {
		return
	}
	if length == 0 || length > maxBlockLen {
		return
	}
	psize := c.store.PieceSize(pIdx)
	if int64(begin)+int64(length) > int64(psize) {
		return
	}
	data, err := c.store.ReadBlock(pIdx, int(begin), int(length))
	if err != nil {
		return
	}
	ok := ps.pc.send(outItem{
		msg:        wire.NewPiece(idx, begin, data),
		pieceBytes: len(data),
	})
	if ok && int64(begin)+int64(length) == int64(psize) {
		c.logger.PieceSent(pIdx, ps.pc.addr)
	}
}

package swarm

import (
	"fmt"
	"math/rand/v2"
	"time"

	"github.com/M-Rehan-S/bt/internal/wire"
)

const (
	maxPipeline    = 5
	requestTimeout = 10 * time.Second
)

type pieceStatus uint8

const (
	pieceNeeded pieceStatus = iota
	pieceInProgress
	pieceDone
)

type blockKey struct {
	idx   uint32
	begin uint32
}

type pieceDownload struct {
	state          pieceStatus
	owner          [20]byte
	assigned       bool
	buf            []byte
	blocks         []blockDownload
	receivedBlocks int
	totalBlocks    int
}

type blockStatus uint8

const (
	blockMissing blockStatus = iota
	blockRequested
	blockReceived
)

type blockDownload struct {
	state blockStatus
	owner [20]byte
}

// pieceBook contains only download bookkeeping. It has no sockets or goroutines,
// so its transitions can be tested independently from networking.
type pieceBook struct {
	pieces []pieceDownload
	sizes  []int
}

func newPieceBook(numPieces int, seed bool) *pieceBook {
	return &pieceBook{pieces: initPieces(numPieces, seed), sizes: make([]int, numPieces)}
}

func (p *pieceDownload) clear() {
	p.state = pieceNeeded
	p.owner = [20]byte{}
	p.assigned = false
	p.buf = nil
	p.blocks = nil
	p.receivedBlocks = 0
	p.totalBlocks = 0
}

// assign starts or resumes a piece while retaining any blocks already received.
func (b *pieceBook) assign(idx int, owner [20]byte, size int) bool {
	if idx < 0 || idx >= len(b.pieces) {
		return false
	}
	p := &b.pieces[idx]
	if p.state == pieceDone || (p.assigned && p.owner != owner) {
		return false
	}
	b.sizes[idx] = size
	if p.buf == nil {
		p.buf = make([]byte, size)
		p.totalBlocks = numBlocksInPiece(size)
		p.blocks = make([]blockDownload, p.totalBlocks)
	}
	p.state = pieceInProgress
	p.owner = owner
	p.assigned = true
	return true
}

func (b *pieceBook) nextMissing(idx int, owner [20]byte) (int, bool) {
	if idx < 0 || idx >= len(b.pieces) {
		return 0, false
	}
	p := &b.pieces[idx]
	if !p.assigned || p.owner != owner {
		return 0, false
	}
	for i := range p.blocks {
		if p.blocks[i].state == blockMissing {
			p.blocks[i] = blockDownload{state: blockRequested, owner: owner}
			return i, true
		}
	}
	return 0, false
}

func (b *pieceBook) hasMissing(idx int, owner [20]byte) bool {
	if idx < 0 || idx >= len(b.pieces) {
		return false
	}
	p := &b.pieces[idx]
	if !p.assigned || p.owner != owner {
		return false
	}
	for i := range p.blocks {
		if p.blocks[i].state == blockMissing {
			return true
		}
	}
	return false
}

func (b *pieceBook) candidates(peerHas wire.Bitfield) []int {
	var out []int
	for i := range b.pieces {
		p := &b.pieces[i]
		if p.state != pieceDone && !p.assigned && peerHas.Has(i) {
			out = append(out, i)
		}
	}
	return out
}

// release makes a peer's requested blocks missing and the partial piece
// assignable again. Received blocks and their bytes remain intact.
func (b *pieceBook) release(owner [20]byte) []blockKey {
	var released []blockKey
	for idx := range b.pieces {
		p := &b.pieces[idx]
		for blockIdx := range p.blocks {
			blk := &p.blocks[blockIdx]
			if blk.state == blockRequested && blk.owner == owner {
				blk.state = blockMissing
				blk.owner = [20]byte{}
				released = append(released, blockKey{idx: uint32(idx), begin: uint32(blockIdx * maxBlockLen)})
			}
		}
		if p.assigned && p.owner == owner {
			p.assigned = false
			p.owner = [20]byte{}
			p.state = pieceNeeded
		}
	}
	return released
}

// accept stores a block whenever its piece is unfinished and that block has
// not already been received, regardless of which peer's request produced it.
func (b *pieceBook) accept(idx int, begin int, data []byte) (bool, bool) {
	if idx < 0 || idx >= len(b.pieces) {
		return false, false
	}
	p := &b.pieces[idx]
	if p.state == pieceDone || begin < 0 || begin%maxBlockLen != 0 {
		return false, false
	}
	if p.buf == nil {
		size := b.sizes[idx]
		if size <= 0 {
			return false, false
		}
		p.buf = make([]byte, size)
		p.totalBlocks = numBlocksInPiece(size)
		p.blocks = make([]blockDownload, p.totalBlocks)
	}
	blockIdx := begin / maxBlockLen
	if blockIdx >= len(p.blocks) || p.blocks[blockIdx].state == blockReceived || len(data) != blockSize(len(p.buf), blockIdx) {
		return false, false
	}
	copy(p.buf[begin:begin+len(data)], data)
	p.blocks[blockIdx] = blockDownload{state: blockReceived}
	p.receivedBlocks++
	return true, p.receivedBlocks == p.totalBlocks
}

func (b *pieceBook) hashFailed(idx int) {
	if idx >= 0 && idx < len(b.pieces) {
		b.pieces[idx].clear()
	}
}

func numBlocksInPiece(pieceSize int) int {
	if pieceSize <= 0 {
		return 0
	}
	return (pieceSize + maxBlockLen - 1) / maxBlockLen
}

func blockSize(pieceSize, blockIdx int) int {
	rem := pieceSize - blockIdx*maxBlockLen
	if rem > maxBlockLen {
		return maxBlockLen
	}
	return rem
}

func initPieces(numPieces int, seed bool) []pieceDownload {
	pieces := make([]pieceDownload, numPieces)
	if seed {
		for i := range pieces {
			pieces[i].state = pieceDone
		}
	}
	return pieces
}

func (c *coordinator) fillAllPipelines() {
	if c.cfg.Seed || c.completed {
		return
	}
	for _, ps := range c.peers {
		if !ps.peerChoking {
			c.fillPipeline(ps)
		}
	}
}

func (c *coordinator) fillPipeline(ps *peerState) {
	if c.cfg.Seed || c.completed || ps.peerChoking {
		return
	}

	for len(ps.inflight) < maxPipeline {
		idx := c.nextPieceForPeer(ps)
		if idx < 0 {
			return
		}
		psize := c.store.PieceSize(idx)
		blockIdx, ok := c.book.nextMissing(idx, ps.peerID)
		if !ok {
			ps.currentPiece = -1
			continue
		}
		begin := uint32(blockIdx * maxBlockLen)
		length := uint32(blockSize(psize, blockIdx))

		key := blockKey{idx: uint32(idx), begin: begin}
		now := time.Now()
		ps.inflight[key] = now
		ps.lastRequestAt = now

		if !ps.pc.send(outItem{msg: wire.NewRequest(uint32(idx), begin, length)}) {
			return
		}
	}
}

func (c *coordinator) nextPieceForPeer(ps *peerState) int {
	if ps.currentPiece >= 0 && ps.currentPiece < c.numPieces {
		p := &c.pieces[ps.currentPiece]
		if p.state == pieceInProgress && p.assigned && p.owner == ps.peerID && c.book.hasMissing(ps.currentPiece, ps.peerID) {
			return ps.currentPiece
		}
		ps.currentPiece = -1
	}

	// Uniform random selection among pieces the peer has that are still needed.
	candidates := c.book.candidates(ps.bitfield)
	if len(candidates) == 0 {
		return -1
	}

	idx := candidates[c.rng.IntN(len(candidates))]
	psize := c.store.PieceSize(idx)
	totalBlocks := numBlocksInPiece(psize)
	if totalBlocks == 0 {
		return -1
	}

	if !c.book.assign(idx, ps.peerID, psize) {
		return -1
	}
	ps.currentPiece = idx
	return idx
}

func (c *coordinator) releasePeerWork(ps *peerState, cause string) {
	clear(ps.inflight)
	ps.currentPiece = -1
	if c.book == nil {
		c.book = &pieceBook{pieces: c.pieces, sizes: make([]int, c.numPieces)}
		for i := range c.book.sizes {
			c.book.sizes[i] = c.store.PieceSize(i)
		}
	}
	released := c.book.release(ps.peerID)
	if c.releases == nil {
		c.releases = make(map[string]uint64)
	}
	c.releases[cause] += uint64(len(released))
}

func (c *coordinator) clearPieceRequests(idx uint32) {
	for _, ps := range c.peers {
		for key := range ps.inflight {
			if key.idx == idx {
				delete(ps.inflight, key)
			}
		}
		if ps.currentPiece == int(idx) {
			ps.currentPiece = -1
		}
	}
}

func (c *coordinator) sweepRequestTimeouts(now time.Time) {
	released := false
	for _, ps := range c.peers {
		if len(ps.inflight) == 0 {
			continue
		}
		timedOut := false
		for _, sentAt := range ps.inflight {
			if now.Sub(sentAt) >= requestTimeout {
				timedOut = true
				break
			}
		}
		if timedOut {
			c.diagf("[%s] request timeout peer=%s requests=%d; releasing peer work\n", c.cfg.Name, shortPeerID(ps.peerID), len(ps.inflight))
			c.releasePeerWork(ps, "timeout")
			released = true
		}
	}
	if released {
		c.fillAllPipelines()
	}
}

func (c *coordinator) clearInflightAndRefill(ps *peerState, key blockKey) {
	if ps == nil {
		return
	}
	if _, ok := ps.inflight[key]; ok {
		delete(ps.inflight, key)
		c.fillPipeline(ps)
	}
}

func (c *coordinator) handlePiece(pc *peerConn, ps *peerState, msg *wire.Message) error {
	idx, begin, data, err := wire.ParsePiece(msg)
	if err != nil {
		c.countDiscard("malformed")
		return nil
	}
	c.stats.AddDownBytes(int64(len(data)))
	if idx >= uint32(c.numPieces) {
		c.countDiscard("out_of_range")
		return nil
	}
	key := blockKey{idx: idx, begin: begin}
	pIdx := int(idx)
	p := &c.pieces[pIdx]
	if p.state == pieceDone {
		c.countDiscard("piece_done")
		c.clearInflightAndRefill(ps, key)
		return nil
	}
	psize := c.store.PieceSize(pIdx)
	if begin%maxBlockLen != 0 || int(begin) >= psize || len(data) != blockSize(psize, int(begin)/maxBlockLen) {
		c.countDiscard("invalid_block")
		return nil
	}
	if c.book == nil {
		c.book = &pieceBook{pieces: c.pieces, sizes: make([]int, c.numPieces)}
		for i := range c.book.sizes {
			c.book.sizes[i] = c.store.PieceSize(i)
		}
	}
	blockIdx := int(begin) / maxBlockLen
	if blockIdx < len(p.blocks) && p.blocks[blockIdx].state == blockReceived {
		c.countDiscard("duplicate")
		// A late block from another peer may have already filled this slot while ps still had it inflight.
		c.clearInflightAndRefill(ps, key)
		return nil
	}
	accepted, complete := c.book.accept(pIdx, int(begin), data)
	if !accepted {
		c.countDiscard("invalid_block")
		return nil
	}
	if ps != nil {
		delete(ps.inflight, key)
	}

	if complete {
		ownerPS := ps
		if ownerPS == nil {
			ownerPS = c.peers[pc]
		}
		if c.store.VerifyPiece(pIdx, p.buf) {
			if err := c.store.WritePiece(pIdx, p.buf); err != nil {
				return fmt.Errorf("write verified piece %d: %w", pIdx, err)
			}
			p.state = pieceDone
			p.assigned = false
			p.buf = nil
			p.blocks = nil
			if ownerPS != nil && ownerPS.currentPiece == pIdx {
				ownerPS.currentPiece = -1
			}
			c.clearPieceRequests(idx)
			c.ourBitfield.Set(pIdx)
			c.donePieces++
			if c.leftBytes != nil {
				c.leftBytes.Add(-int64(c.store.PieceSize(pIdx)))
			}

			from := "unknown"
			if pc != nil {
				from = pc.addr
			}
			c.logger.PieceOK(pIdx, from)

			// Broadcast have to all connected peers and re-evaluate interest.
			for otherPC, otherPS := range c.peers {
				otherPC.send(outItem{msg: wire.NewHave(idx)})
				c.updateInterest(otherPS)
			}

			if c.donePieces == c.numPieces && !c.completed {
				c.completed = true
				c.logger.Complete()
			}
			c.fillAllPipelines()
		} else {
			from := "unknown"
			if pc != nil {
				from = pc.addr
			}
			c.logger.HashFail(pIdx, from)
			c.book.hashFailed(pIdx)
			c.clearPieceRequests(idx)
			if ownerPS != nil && ownerPS.currentPiece == pIdx {
				ownerPS.currentPiece = -1
			}
			c.fillAllPipelines()
			return nil
		}
	}

	if ps != nil {
		c.fillPipeline(ps)
	}
	return nil
}

func newCoordinatorRNG() *rand.Rand {
	seed := uint64(time.Now().UnixNano())
	return rand.New(rand.NewPCG(seed, seed^0x9e3779b97f4a7c15))
}

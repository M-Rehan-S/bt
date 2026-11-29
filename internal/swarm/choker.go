package swarm

import (
	"math/rand/v2"
	"sort"

	"github.com/M-Rehan-S/bt/internal/wire"
)

const unchokeSlots = 4

// chooseUnchoked returns all interested peers when there are at most four,
// otherwise it returns exactly four distinct peers chosen uniformly at random.
func chooseUnchoked(interested [][20]byte, limit int, rng *rand.Rand) map[[20]byte]bool {
	selected := make(map[[20]byte]bool)
	if limit <= 0 {
		return selected
	}
	peers := append([][20]byte(nil), interested...)
	if len(peers) > limit {
		rng.Shuffle(len(peers), func(i, j int) { peers[i], peers[j] = peers[j], peers[i] })
		peers = peers[:limit]
	}
	for _, peerID := range peers {
		selected[peerID] = true
	}
	return selected
}

func (c *coordinator) unchokedSnapshot() map[[20]byte]bool {
	current := make(map[[20]byte]bool)
	for _, ps := range c.peers {
		if !ps.amChoking {
			current[ps.peerID] = true
		}
	}
	return current
}

func (c *coordinator) setAmChoking(ps *peerState, choking bool) bool {
	if !choking && c.cfg.NoUpload {
		return false
	}
	if ps.amChoking == choking {
		return false
	}
	id := byte(wire.MsgUnchoke)
	if choking {
		id = wire.MsgChoke
	}
	// The peer writer is FIFO. A choke queued here follows piece messages
	// already queued for this peer, so those pieces are delivered first.
	if !ps.pc.send(outItem{msg: &wire.Message{ID: id}}) {
		return false
	}
	ps.amChoking = choking
	return true
}

func (c *coordinator) interestedPeerIDs() [][20]byte {
	ids := make([][20]byte, 0)
	for _, ps := range c.peers {
		if ps.peerInterested {
			ids = append(ids, ps.peerID)
		}
	}
	return ids
}

func (c *coordinator) applyChokerSelection() {
	before := c.unchokedSnapshot()
	interested := c.interestedPeerIDs()
	selected := chooseUnchoked(interested, unchokeSlots, c.rng)
	if c.cfg.NoUpload {
		selected = make(map[[20]byte]bool)
	}
	for _, ps := range c.peers {
		c.setAmChoking(ps, !selected[ps.peerID])
	}
	c.reportUnchokedChange(before, len(interested))
}

func (c *coordinator) refillUnchokeSlot() {
	if c.cfg.NoUpload {
		return
	}
	unchoked := 0
	var candidates []*peerState
	for _, ps := range c.peers {
		if !ps.amChoking {
			unchoked++
		} else if ps.peerInterested {
			candidates = append(candidates, ps)
		}
	}
	if unchoked >= unchokeSlots || len(candidates) == 0 {
		return
	}
	c.setAmChoking(candidates[c.rng.IntN(len(candidates))], false)
}

func (c *coordinator) handlePeerInterested(ps *peerState) {
	before := c.unchokedSnapshot()
	ps.peerInterested = true
	if !c.cfg.NoUpload && c.unchokedCount() < unchokeSlots {
		c.setAmChoking(ps, false)
	}
	c.reportUnchokedChange(before, len(c.interestedPeerIDs()))
}

func (c *coordinator) handlePeerNotInterested(ps *peerState) {
	before := c.unchokedSnapshot()
	ps.peerInterested = false
	if !ps.amChoking {
		c.setAmChoking(ps, true)
		c.refillUnchokeSlot()
	}
	c.reportUnchokedChange(before, len(c.interestedPeerIDs()))
}

func (c *coordinator) unchokedCount() int {
	count := 0
	for _, ps := range c.peers {
		if !ps.amChoking {
			count++
		}
	}
	return count
}

func (c *coordinator) reportUnchokedChange(before map[[20]byte]bool, interested int) {
	after := c.unchokedSnapshot()
	if samePeerSet(before, after) || c.diagOut == nil {
		return
	}
	prefixes := make([]string, 0, len(after))
	for peerID := range after {
		prefixes = append(prefixes, shortPeerID(peerID))
	}
	sort.Strings(prefixes)
	c.diagf("[%s] rechoke: unchoked=%v interested=%d\n", c.cfg.Name, prefixes, interested)
}

func samePeerSet(a, b map[[20]byte]bool) bool {
	if len(a) != len(b) {
		return false
	}
	for id := range a {
		if !b[id] {
			return false
		}
	}
	return true
}

func (c *coordinator) logDiagnosticSummary() {
	if c.diagOut == nil {
		return
	}
	c.diagf("[%s] shutdown: discarded_blocks={malformed:%d out_of_range:%d piece_done:%d invalid_block:%d duplicate:%d} released_blocks={choke:%d disconnect:%d timeout:%d} rechokes=%d\n",
		c.cfg.Name,
		c.discarded["malformed"], c.discarded["out_of_range"], c.discarded["piece_done"], c.discarded["invalid_block"], c.discarded["duplicate"],
		c.releases["choke"], c.releases["disconnect"], c.releases["timeout"], c.rechokeCount)
}

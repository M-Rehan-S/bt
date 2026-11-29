package swarm

import (
	"math/rand/v2"
	"testing"
)

func TestChooseUnchokedKeepsFourOrFewerInterestedPeers(t *testing.T) {
	rng := rand.New(rand.NewPCG(1, 2))
	interested := [][20]byte{makePeerID('A'), makePeerID('B'), makePeerID('C'), makePeerID('D')}
	selected := chooseUnchoked(interested, unchokeSlots, rng)
	if len(selected) != len(interested) {
		t.Fatalf("selected %d peers, want all %d", len(selected), len(interested))
	}
	for _, peerID := range interested {
		if !selected[peerID] {
			t.Fatalf("interested peer %x was not selected", peerID[:4])
		}
	}
}

func TestChooseUnchokedSelectsFourDistinctInterestedPeersAndRotates(t *testing.T) {
	rng := rand.New(rand.NewPCG(3, 4))
	interested := make([][20]byte, 16)
	for i := range interested {
		interested[i] = makePeerID(byte('A' + i))
	}
	seen := make(map[[20]byte]bool)
	for tick := 0; tick < 1000; tick++ {
		selected := chooseUnchoked(interested, unchokeSlots, rng)
		if len(selected) != unchokeSlots {
			t.Fatalf("tick %d selected %d peers, want exactly %d", tick, len(selected), unchokeSlots)
		}
		for peerID := range selected {
			isInterested := false
			for _, candidate := range interested {
				if candidate == peerID {
					isInterested = true
					break
				}
			}
			if !isInterested {
				t.Fatalf("selected uninterested peer %x", peerID[:4])
			}
			seen[peerID] = true
		}
	}
	if len(seen) != len(interested) {
		t.Fatalf("only %d of %d interested peers selected across ticks", len(seen), len(interested))
	}
}

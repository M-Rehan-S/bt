package swarm

import (
	"bytes"
	"testing"

	"github.com/M-Rehan-S/bt/internal/wire"
)

func TestReleaseKeepsReceivedAndRequestsOnlyMissing(t *testing.T) {
	book := newPieceBook(1, false)
	first, next := makePeerID('A'), makePeerID('B')
	if !book.assign(0, first, 3*maxBlockLen) {
		t.Fatal("assign first peer")
	}
	for i := 0; i < 3; i++ {
		if _, ok := book.nextMissing(0, first); !ok {
			t.Fatalf("request block %d", i)
		}
	}
	if accepted, _ := book.accept(0, 0, bytes.Repeat([]byte{1}, maxBlockLen)); !accepted {
		t.Fatal("first block should be accepted")
	}
	retained := append([]byte(nil), book.pieces[0].buf[:maxBlockLen]...)
	book.release(first)
	if book.pieces[0].blocks[0].state != blockReceived || !bytes.Equal(book.pieces[0].buf[:maxBlockLen], retained) {
		t.Fatal("release discarded received block")
	}
	if !book.assign(0, next, 3*maxBlockLen) {
		t.Fatal("assign next peer")
	}
	for _, wantBegin := range []int{maxBlockLen, 2 * maxBlockLen} {
		blockIdx, ok := book.nextMissing(0, next)
		if !ok || blockIdx*maxBlockLen != wantBegin {
			t.Fatalf("next requested block begin = %d, ok=%v; want %d", blockIdx*maxBlockLen, ok, wantBegin)
		}
	}
	if _, ok := book.nextMissing(0, next); ok {
		t.Fatal("requested more than the two missing blocks")
	}
}

func TestLateReleasedBlockIsAccepted(t *testing.T) {
	book := newPieceBook(1, false)
	owner := makePeerID('A')
	book.assign(0, owner, maxBlockLen)
	book.nextMissing(0, owner)
	book.release(owner)
	data := bytes.Repeat([]byte{7}, maxBlockLen)
	if accepted, complete := book.accept(0, 0, data); !accepted || !complete {
		t.Fatalf("late block accepted=%v complete=%v", accepted, complete)
	}
	if !bytes.Equal(book.pieces[0].buf, data) {
		t.Fatal("late block bytes not stored")
	}
}

func TestDuplicateBlockDiscarded(t *testing.T) {
	book := newPieceBook(1, false)
	owner := makePeerID('A')
	book.assign(0, owner, maxBlockLen)
	data := bytes.Repeat([]byte{9}, maxBlockLen)
	if accepted, _ := book.accept(0, 0, data); !accepted {
		t.Fatal("first block should be accepted")
	}
	if accepted, _ := book.accept(0, 0, data); accepted {
		t.Fatal("duplicate block should be discarded")
	}
	if got := book.pieces[0].receivedBlocks; got != 1 {
		t.Fatalf("received block count = %d, want 1", got)
	}
}

func TestHashFailureResetsAndCorrectRefetchSucceeds(t *testing.T) {
	tor, data := makeTestTorrentAndData(t, 2*maxBlockLen, 2*maxBlockLen)
	store, err := OpenStorage(t.TempDir()+"/out.bin", tor, false)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	book := newPieceBook(1, false)
	owner := makePeerID('A')
	book.assign(0, owner, len(data))
	corrupt := append([]byte(nil), data...)
	corrupt[0] ^= 0xff
	book.accept(0, 0, corrupt[:maxBlockLen])
	book.accept(0, maxBlockLen, corrupt[maxBlockLen:])
	if store.VerifyPiece(0, book.pieces[0].buf) {
		t.Fatal("corrupt test piece unexpectedly verified")
	}
	book.hashFailed(0)
	if p := book.pieces[0]; p.buf != nil || p.receivedBlocks != 0 || p.state != pieceNeeded {
		t.Fatalf("hash failure did not clear whole piece: %+v", p)
	}
	if !book.assign(0, owner, len(data)) {
		t.Fatal("piece was not assignable after hash failure")
	}
	book.accept(0, 0, data[:maxBlockLen])
	book.accept(0, maxBlockLen, data[maxBlockLen:])
	if !store.VerifyPiece(0, book.pieces[0].buf) {
		t.Fatal("correct refetch did not verify")
	}
}

func TestCandidatesOnlyIncludeNeededPiecesPeerHas(t *testing.T) {
	book := newPieceBook(4, false)
	ownerA, ownerB := makePeerID('A'), makePeerID('B')
	book.assign(1, ownerA, maxBlockLen)
	book.pieces[2].state = pieceDone
	bf := wire.NewBitfield(4)
	bf.Set(0)
	bf.Set(1)
	bf.Set(2)
	bf.Set(3)
	candidates := book.candidates(bf)
	if len(candidates) != 2 || candidates[0] != 0 || candidates[1] != 3 {
		t.Fatalf("candidate list = %v, want [0 3] (assigned by another peer and done pieces excluded)", candidates)
	}
	if !book.assign(3, ownerB, maxBlockLen) {
		t.Fatal("candidate should be assignable")
	}
	if got := book.candidates(bf); len(got) != 1 || got[0] != 0 {
		t.Fatalf("candidate list after assignment = %v, want [0]", got)
	}
}

func TestShortLastPieceUsesExactBlockLength(t *testing.T) {
	book := newPieceBook(3, false)
	owner := makePeerID('A')
	// Synthetic torrent: 2 full 16 KiB pieces followed by a 100-byte piece.
	if !book.assign(2, owner, 100) {
		t.Fatal("assign short last piece")
	}
	blockIdx, ok := book.nextMissing(2, owner)
	if !ok || blockIdx != 0 {
		t.Fatalf("short-piece block index=%d ok=%v", blockIdx, ok)
	}
	data := bytes.Repeat([]byte{3}, 100)
	if accepted, complete := book.accept(2, 0, data); !accepted || !complete {
		t.Fatalf("short last block accepted=%v complete=%v", accepted, complete)
	}
	if accepted, _ := book.accept(2, 0, append(data, 0)); accepted {
		t.Fatal("wrong-sized short-piece block should be rejected")
	}
}

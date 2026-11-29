package tracker

import (
	"bytes"
	"reflect"
	"testing"
)

func TestEncodeDecodePeersRoundTrip(t *testing.T) {
	in := []string{
		"127.0.0.1:6881",
		"10.0.0.2:6881",
		"192.168.1.42:51413",
	}

	raw := EncodePeers(in)
	if len(raw) != len(in)*6 {
		t.Fatalf("encoded length = %d, want %d", len(raw), len(in)*6)
	}

	// Verify exact big-endian bytes for 10.0.0.2:6881 (6881 = 0x1ae1).
	wantSecond := []byte{10, 0, 0, 2, 0x1a, 0xe1}
	if !bytes.Equal(raw[6:12], wantSecond) {
		t.Fatalf("second entry = %x, want %x", raw[6:12], wantSecond)
	}

	got := DecodePeers(raw)
	if !reflect.DeepEqual(got, in) {
		t.Fatalf("DecodePeers(EncodePeers(%v)) = %v", in, got)
	}
}

func TestCompactPeersSkipsIPv6AndMalformed(t *testing.T) {
	in := []string{
		"[::1]:6881",
		"not-an-addr",
		"10.0.0.3:0",
		"10.0.0.3:70000",
		"10.0.0.4:6882",
	}
	raw := EncodePeers(in)
	got := DecodePeers(raw)
	want := []string{"10.0.0.4:6882"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}

	if got := DecodePeers([]byte{1, 2, 3, 4, 5}); got != nil {
		t.Fatalf("expected nil for non-multiple-of-6 bytes, got %v", got)
	}
}

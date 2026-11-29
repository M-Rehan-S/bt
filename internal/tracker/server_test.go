package tracker

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"testing"

	"github.com/M-Rehan-S/bt/internal/bencode"
)

func announceURL(base string, infoHash, peerID [20]byte, port int) string {
	return fmt.Sprintf("%s/announce?info_hash=%s&peer_id=%s&port=%d&uploaded=0&downloaded=0&left=100&compact=1",
		base,
		url.QueryEscape(string(infoHash[:])),
		url.QueryEscape(string(peerID[:])),
		port,
	)
}

func decodeTrackerResp(t *testing.T, body []byte) map[string]interface{} {
	t.Helper()
	v, err := bencode.Decode(body)
	if err != nil {
		t.Fatalf("bencode.Decode(%q) error: %v", body, err)
	}
	dict, ok := v.(map[string]interface{})
	if !ok {
		t.Fatalf("response is not a dict: %T", v)
	}
	return dict
}

func TestHandlerTwoPeersExcludeByPeerIDOnSameIP(t *testing.T) {
	srv := NewServer(2)
	srv.logOut = io.Discard

	var infoHash [20]byte
	copy(infoHash[:], "01234567890123456789")
	var peer1, peer2 [20]byte
	copy(peer1[:], "-RZ0001-peer00000001")
	copy(peer2[:], "-RZ0001-peer00000002")

	// Peer 1 announces from 127.0.0.1:6881; should see 0 peers.
	req1 := httptest.NewRequest(http.MethodGet, announceURL("", infoHash, peer1, 6881), nil)
	req1.RemoteAddr = "127.0.0.1:41001"
	rec1 := httptest.NewRecorder()
	srv.ServeHTTP(rec1, req1)

	d1 := decodeTrackerResp(t, rec1.Body.Bytes())
	if d1["interval"] != int64(2) {
		t.Fatalf("interval = %v, want 2", d1["interval"])
	}
	if peers := DecodePeers([]byte(d1["peers"].(string))); len(peers) != 0 {
		t.Fatalf("peer 1 expected 0 peers, got %v", peers)
	}

	// Peer 2 announces from the SAME IP 127.0.0.1 (port 6882); must see peer 1 and NOT itself.
	req2 := httptest.NewRequest(http.MethodGet, announceURL("", infoHash, peer2, 6882), nil)
	req2.RemoteAddr = "127.0.0.1:41002"
	rec2 := httptest.NewRecorder()
	srv.ServeHTTP(rec2, req2)

	d2 := decodeTrackerResp(t, rec2.Body.Bytes())
	got2 := DecodePeers([]byte(d2["peers"].(string)))
	want2 := []string{"127.0.0.1:6881"}
	if !reflect.DeepEqual(got2, want2) {
		t.Fatalf("peer 2 got %v, want %v", got2, want2)
	}

	// Peer 1 re-announces with updated port 6883 (and without compact=1); must see peer 2.
	u1Update := fmt.Sprintf("/announce?info_hash=%s&peer_id=%s&port=6883",
		url.QueryEscape(string(infoHash[:])),
		url.QueryEscape(string(peer1[:])),
	)
	req1b := httptest.NewRequest(http.MethodGet, u1Update, nil)
	req1b.RemoteAddr = "127.0.0.1:41003"
	rec1b := httptest.NewRecorder()
	srv.ServeHTTP(rec1b, req1b)

	d1b := decodeTrackerResp(t, rec1b.Body.Bytes())
	got1b := DecodePeers([]byte(d1b["peers"].(string)))
	want1b := []string{"127.0.0.1:6882"}
	if !reflect.DeepEqual(got1b, want1b) {
		t.Fatalf("peer 1 re-announce got %v, want %v", got1b, want1b)
	}
}

func TestHandlerBinaryInfoHashPreservedByteForByte(t *testing.T) {
	srv := NewServer(2)
	srv.logOut = io.Discard

	// Explicitly test tricky bytes: 0x00, 0xff, '+' (0x2b), '%' (0x25), ' ' (0x20).
	infoHash := [20]byte{
		0x00, 0xff, 0x2b, 0x25, 0x20,
		0x01, 0x02, 0x7f, 0x80, 0xfe,
		0x10, 0x20, 0x2b, 0x25, 0x00,
		0xaa, 0xbb, 0xcc, 0xdd, 0xee,
	}
	var peer1, peer2 [20]byte
	copy(peer1[:], "-RZ0001-binary000001")
	copy(peer2[:], "-RZ0001-binary000002")

	// Also verify the raw bytes stored as the map key inside Server.
	ts := httptest.NewServer(srv)
	defer ts.Close()

	resp1, err := http.Get(announceURL(ts.URL, infoHash, peer1, 6881))
	if err != nil {
		t.Fatalf("peer 1 GET error: %v", err)
	}
	body1, _ := io.ReadAll(resp1.Body)
	resp1.Body.Close()
	d1 := decodeTrackerResp(t, body1)
	if _, hasErr := d1["failure reason"]; hasErr {
		t.Fatalf("unexpected failure reason: %v", d1["failure reason"])
	}

	srv.mu.RLock()
	_, foundExactKey := srv.peers[infoHash]
	srv.mu.RUnlock()
	if !foundExactKey {
		t.Fatalf("handler did not store exact 20-byte binary info_hash key %x", infoHash)
	}

	// Second peer announces with %20 instead of + for space byte; must still match the same swarm.
	escapedIH := "%00%FF%2B%25%20%01%02%7F%80%FE%10%20%2B%25%00%AA%BB%CC%DD%EE"
	u2 := fmt.Sprintf("%s/announce?info_hash=%s&peer_id=%s&port=6882&compact=1",
		ts.URL, escapedIH, url.QueryEscape(string(peer2[:])))
	resp2, err := http.Get(u2)
	if err != nil {
		t.Fatalf("peer 2 GET error: %v", err)
	}
	body2, _ := io.ReadAll(resp2.Body)
	resp2.Body.Close()

	d2 := decodeTrackerResp(t, body2)
	peers := DecodePeers([]byte(d2["peers"].(string)))
	want := []string{"127.0.0.1:6881"}
	if !reflect.DeepEqual(peers, want) {
		t.Fatalf("peer 2 with binary info_hash got %v, want %v", peers, want)
	}
}

func TestHandlerBadRequestsReturnFailureReason(t *testing.T) {
	srv := NewServer(2)
	srv.logOut = io.Discard

	var validHash, validPeer [20]byte
	copy(validHash[:], "01234567890123456789")
	copy(validPeer[:], "-RZ0001-valid0000001")

	cases := []struct {
		name string
		url  string
	}{
		{
			name: "missing info_hash",
			url:  fmt.Sprintf("/announce?peer_id=%s&port=6881", url.QueryEscape(string(validPeer[:]))),
		},
		{
			name: "short info_hash (19 bytes)",
			url:  fmt.Sprintf("/announce?info_hash=%s&peer_id=%s&port=6881", url.QueryEscape(string(validHash[:19])), url.QueryEscape(string(validPeer[:]))),
		},
		{
			name: "long info_hash (21 bytes)",
			url:  fmt.Sprintf("/announce?info_hash=%s&peer_id=%s&port=6881", url.QueryEscape(string(validHash[:])+"x"), url.QueryEscape(string(validPeer[:]))),
		},
		{
			name: "missing port",
			url:  fmt.Sprintf("/announce?info_hash=%s&peer_id=%s", url.QueryEscape(string(validHash[:])), url.QueryEscape(string(validPeer[:]))),
		},
		{
			name: "invalid port 0",
			url:  fmt.Sprintf("/announce?info_hash=%s&peer_id=%s&port=0", url.QueryEscape(string(validHash[:])), url.QueryEscape(string(validPeer[:]))),
		},
		{
			name: "missing peer_id",
			url:  fmt.Sprintf("/announce?info_hash=%s&port=6881", url.QueryEscape(string(validHash[:]))),
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, tc.url, nil)
			req.RemoteAddr = "127.0.0.1:50000"
			rec := httptest.NewRecorder()
			srv.ServeHTTP(rec, req)

			d := decodeTrackerResp(t, rec.Body.Bytes())
			reason, ok := d["failure reason"].(string)
			if !ok || reason == "" {
				t.Fatalf("expected non-empty bencoded failure reason, got %#v (%q)", d, rec.Body.String())
			}
		})
	}
}

func TestHandlerSkipsIPv6Client(t *testing.T) {
	srv := NewServer(2)
	srv.logOut = io.Discard

	var infoHash, peer1, peer2 [20]byte
	copy(infoHash[:], "01234567890123456789")
	copy(peer1[:], "-RZ0001-ipv6peer0001")
	copy(peer2[:], "-RZ0001-ipv4peer0002")

	req1 := httptest.NewRequest(http.MethodGet, announceURL("", infoHash, peer1, 6881), nil)
	req1.RemoteAddr = "[::1]:50001"
	rec1 := httptest.NewRecorder()
	srv.ServeHTTP(rec1, req1)

	req2 := httptest.NewRequest(http.MethodGet, announceURL("", infoHash, peer2, 6882), nil)
	req2.RemoteAddr = "127.0.0.1:50002"
	rec2 := httptest.NewRecorder()
	srv.ServeHTTP(rec2, req2)

	d2 := decodeTrackerResp(t, rec2.Body.Bytes())
	if peers := DecodePeers([]byte(d2["peers"].(string))); len(peers) != 0 {
		t.Fatalf("expected IPv6 peer to be skipped, got %v", peers)
	}
}

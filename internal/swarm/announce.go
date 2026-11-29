package swarm

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"sync/atomic"
	"time"

	"github.com/M-Rehan-S/bt/internal/bencode"
	"github.com/M-Rehan-S/bt/internal/tracker"
)

const (
	announceTimeout         = 5 * time.Second
	defaultAnnounceInterval = 2 * time.Second
)

type addrsFoundEvent struct {
	addrs []string
}

func announceLoop(
	ctx context.Context,
	trackerURL string,
	infoHash, peerID [20]byte,
	listenPort int,
	stats *Stats,
	leftBytes *atomic.Int64,
	name string,
	diagOut io.Writer,
	events chan<- any,
) {
	client := &http.Client{Timeout: announceTimeout}
	interval := defaultAnnounceInterval
	startedSent := false
	failCount := 0 // consecutive announce failures

	for {
		event := ""
		if !startedSent {
			event = "started"
		}

		snap := stats.Snapshot()
		left := leftBytes.Load()
		reqURL, err := buildAnnounceURL(trackerURL, infoHash, peerID, listenPort, snap.UpBytes, snap.DownBytes, left, event)
		if err != nil {
			if diagOut != nil {
				fmt.Fprintf(diagOut, "%s [%s] invalid tracker URL %q: %v\n", diagTS(), name, trackerURL, err)
			}
			return
		}

		addrs, nextInterval, err := doAnnounce(ctx, client, reqURL)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			failCount++
			if diagOut != nil && (failCount == 1 || failCount%10 == 0) {
				fmt.Fprintf(diagOut, "%s [%s] announce failed (#%d): %v\n", diagTS(), name, failCount, err)
			}
		} else {
			failCount = 0
			startedSent = true
			if nextInterval > 0 {
				interval = nextInterval
			}
			select {
			case events <- addrsFoundEvent{addrs: addrs}:
			case <-ctx.Done():
				return
			}
		}

		timer := time.NewTimer(interval)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

func buildAnnounceURL(
	base string,
	infoHash, peerID [20]byte,
	port int,
	uploaded, downloaded, left int64,
	event string,
) (string, error) {
	u, err := url.Parse(base)
	if err != nil {
		return "", err
	}
	q := u.Query()
	q.Set("info_hash", string(infoHash[:]))
	q.Set("peer_id", string(peerID[:]))
	q.Set("port", strconv.Itoa(port))
	q.Set("uploaded", strconv.FormatInt(uploaded, 10))
	q.Set("downloaded", strconv.FormatInt(downloaded, 10))
	q.Set("left", strconv.FormatInt(left, 10))
	q.Set("event", event)
	q.Set("compact", "1")
	u.RawQuery = q.Encode()
	return u.String(), nil
}

func doAnnounce(ctx context.Context, client *http.Client, reqURL string) ([]string, time.Duration, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, reqURL, nil)
	if err != nil {
		return nil, 0, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, 0, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, 0, err
	}

	v, err := bencode.Decode(body)
	if err != nil {
		return nil, 0, fmt.Errorf("decode response: %w", err)
	}
	dict, ok := v.(map[string]interface{})
	if !ok {
		return nil, 0, fmt.Errorf("unexpected response type %T", v)
	}
	if reason, ok := dict["failure reason"].(string); ok && reason != "" {
		return nil, 0, fmt.Errorf("tracker failure: %s", reason)
	}

	var nextInterval time.Duration
	if iv, ok := dict["interval"].(int64); ok && iv > 0 {
		nextInterval = time.Duration(iv) * time.Second
	}

	peersStr, ok := dict["peers"].(string)
	if !ok {
		return nil, nextInterval, nil
	}
	return tracker.DecodePeers([]byte(peersStr)), nextInterval, nil
}

// diagTS returns the current time as "15:04:05.000" for diagnostic lines.
func diagTS() string {
	return time.Now().Format("15:04:05.000")
}

// Keep os referenced — os.Stderr is passed in from swarm.go.
var _ = os.Stderr

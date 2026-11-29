package tracker

import (
	"encoding/binary"
	"net"
	"strconv"
)

// EncodePeers packs IPv4 "ip:port" strings into BEP 23 compact format
// (6 bytes per peer: 4-byte IPv4 address + 2-byte big-endian port).
func EncodePeers(peers []string) []byte {
	var out []byte
	for _, addr := range peers {
		host, portStr, err := net.SplitHostPort(addr)
		if err != nil {
			continue
		}
		ip := net.ParseIP(host).To4()
		if ip == nil {
			continue
		}
		port, err := strconv.Atoi(portStr)
		if err != nil || port < 1 || port > 65535 {
			continue
		}
		out = append(out, ip[0], ip[1], ip[2], ip[3])
		out = binary.BigEndian.AppendUint16(out, uint16(port))
	}
	return out
}

// DecodePeers unpacks BEP 23 compact peer bytes into "ip:port" strings.
func DecodePeers(data []byte) []string {
	if len(data)%6 != 0 {
		return nil
	}
	peers := make([]string, 0, len(data)/6)
	for i := 0; i < len(data); i += 6 {
		ip := net.IPv4(data[i], data[i+1], data[i+2], data[i+3]).String()
		port := binary.BigEndian.Uint16(data[i+4 : i+6])
		peers = append(peers, net.JoinHostPort(ip, strconv.Itoa(int(port))))
	}
	return peers
}

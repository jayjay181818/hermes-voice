package main

import (
	"bytes"
	"encoding/binary"
	"net/netip"
	"testing"
)

func voice(turn uint32, samples int, claim uint16) []byte {
	b := make([]byte, 4+voiceHeader+2*samples)
	binary.BigEndian.PutUint32(b, turn)
	binary.BigEndian.PutUint16(b[14:], claim)
	return b
}

func TestVoiceIsCheckedBeforeTheDevice(t *testing.T) {
	if n, p, err := voiceOf(voice(7, 1600, 1600)); err != nil || n != 7 || len(p) != voiceHeader+3200 {
		t.Fatal(n, len(p), err)
	}
	if _, _, err := voiceOf(voice(7, 0, 0)); err != nil {
		t.Fatal("the empty last piece", err)
	}
	for _, b := range [][]byte{nil, make([]byte, 15), voice(7, 10, 11), voice(7, 10, 9), voice(7, 4801, 4801)} {
		if _, _, err := voiceOf(b); err == nil {
			t.Fatal("taken:", len(b))
		}
	}
}

func TestTheRelayMaySayOnlyTwoKinds(t *testing.T) {
	frame := func(kind byte, n uint32, body int) *bytes.Reader {
		b := append([]byte{kind, 0, 0, 0, 0}, make([]byte, body)...)
		binary.BigEndian.PutUint32(b[1:], n)
		return bytes.NewReader(b)
	}
	if _, _, err := readFrame(frame(kindJSON, 2, 2)); err != nil {
		t.Fatal(err)
	}
	for _, r := range []*bytes.Reader{frame(kindMic, 2, 2), frame('X', 2, 2), frame(kindJSON, 0, 0),
		frame(kindJSON, maxControl+1, 0), frame(kindVoice, maxVoice+1, 0), frame(kindJSON, 9, 2)} {
		if _, _, err := readFrame(r); err == nil {
			t.Fatal("taken")
		}
	}
}

func TestTheRelayIsAtHome(t *testing.T) {
	for a, want := range map[string]bool{"192.168.7.2": true, "10.0.0.1": true, "100.64.0.1": true, "8.8.8.8": false, "0.0.0.0": false, "100.128.0.1": false} {
		if home(netip.MustParseAddr(a)) != want {
			t.Error(a)
		}
	}
	for _, s := range []map[string]any{nil, {"relay": "8.8.8.8:9000"}, {"relay": "host:9000"}, {"relay": "192.168.7.2:9000", "trust": "AAAA", "identity": "A.A"}} {
		if _, err := relayOf(s); err == nil {
			t.Error("taken:", s)
		}
	}
}

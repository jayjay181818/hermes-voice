package main

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// rig is a bridge with a device API and one turn whose sound nobody reads.
func rig(t *testing.T) (*bridge, *turn, net.Conn) {
	dir, err := os.MkdirTemp("", "a")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	pair := func(name string) (net.Conn, net.Conn) {
		l, err := net.Listen("unix", filepath.Join(dir, name))
		if err != nil {
			t.Fatal(err)
		}
		defer l.Close()
		a, err := net.Dial("unix", l.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		b, err := l.Accept()
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { a.Close(); b.Close() })
		return a, b
	}
	dev, api := pair("d")
	sound, _ := pair("t")
	b := &bridge{dev: dev, pending: map[uint64]uint64{}}
	b.turn = &turn{n: 4, conn: sound.(*net.UnixConn), voice: make(chan []byte, voiceQueue), gone: make(chan struct{})}
	return b, b.turn, api
}

func asked(t *testing.T, api net.Conn) (string, map[string]any) {
	_ = api.SetReadDeadline(time.Now().Add(3 * time.Second))
	raw, err := readDevice(api)
	if err != nil {
		t.Fatal(err)
	}
	var r struct {
		Op   string         `json:"op"`
		Args map[string]any `json:"args"`
	}
	if json.Unmarshal(raw, &r) != nil {
		t.Fatal("not a request")
	}
	return r.Op, r.Args
}

func TestAStalledSpeakerStillGetsItsTurnBack(t *testing.T) {
	stallFor = 100 * time.Millisecond
	defer func() { stallFor = 5 * time.Second }()
	b, tn, api := rig(t)
	go b.say(tn)
	go func() {
		for range 200 {
			select {
			case tn.voice <- make([]byte, 9600):
			case <-tn.gone:
				return
			}
		}
	}()
	if op, args := asked(t, api); op != "talk.end" || args["failed"] != true || args["turn"] != 4.0 {
		t.Fatal(op, args)
	}
	select {
	case <-tn.gone:
	case <-time.After(time.Second):
		t.Fatal("the turn's sound was left open")
	}
}

func TestOnlyFourOperationsReachTheDevice(t *testing.T) {
	for _, op := range []string{"ha.call", "speak", "mic.start", "hello", "", "talk.ready.x"} {
		b, _, api := rig(t)
		relay, end := net.Pipe()
		go func() {
			raw, _ := json.Marshal(map[string]any{"id": 1, "op": op, "args": map[string]any{}})
			_ = writeFrame(end, kindJSON, raw)
		}()
		if b.serve(&link{conn: relay}) == nil {
			t.Fatal("taken: ", op)
		}
		_ = api.SetReadDeadline(time.Now().Add(20 * time.Millisecond))
		if _, err := readDevice(api); err == nil {
			t.Fatal("passed on: ", op)
		}
	}
}

func TestAnAnswerFromBeforeAReconnectIsNobodys(t *testing.T) {
	b, _, api := rig(t)
	b.turn = nil
	first, end := net.Pipe()
	dials := make(chan net.Conn, 1)
	dials <- first
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	go b.keepLink(ctx, func(context.Context) (net.Conn, error) {
		select {
		case c := <-dials:
			return c, nil
		default:
			return nil, errFrame
		}
	})
	asked(t, api) // not ready yet
	raw, _ := json.Marshal(map[string]any{"id": 1, "op": "talk.state", "args": map[string]any{}})
	if err := writeFrame(end, kindJSON, raw); err != nil {
		t.Fatal(err)
	}
	asked(t, api)
	end.Close()
	asked(t, api) // not ready again
	b.mu.Lock()
	defer b.mu.Unlock()
	for id, relay := range b.pending {
		if relay != 0 {
			t.Fatal("request", id, "still belongs to relay request", relay)
		}
	}
}

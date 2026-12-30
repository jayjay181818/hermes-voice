// Command hermes-voice is the speaker's end of a private voice link. It carries one live voice turn at a
// time between the device's add-on socket and the owner's own relay. It chooses nothing: it has no
// provider or agent credential, opens no port, keeps no sound, and logs no words.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"sync"
	"syscall"
	"time"
)

const (
	socketEnv  = "TECHO5_ADDON_API"
	joinWithin = 4 * time.Second // the device allows five
	writeIn    = 2 * time.Second
	silentFor  = 15 * time.Second // the relay pings every five
	voiceQueue = 64
)

// stallFor is how long the device may leave a piece of voice untaken: the relay keeps half a second on it,
// and it holds a few. A variable for tests.
var stallFor = 5 * time.Second

// What the relay may ask of the device. Nothing else is passed on, whatever the owner granted.
var allowed = map[string]bool{"talk.ready": true, "talk.state": true, "talk.flush": true, "talk.end": true}

type request struct {
	ID   uint64          `json:"id"`
	Op   string          `json:"op"`
	Args json.RawMessage `json:"args,omitempty"`
}

type message struct {
	ID     *uint64         `json:"id,omitempty"`
	OK     *bool           `json:"ok,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  json.RawMessage `json:"error,omitempty"`
	Event  string          `json:"event,omitempty"`
	Data   json.RawMessage `json:"data,omitempty"`
}

type start struct {
	Turn   uint32 `json:"turn"`
	Socket string `json:"socket"`
}

func main() {
	log.SetFlags(0) // the device's log has the time
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, os.Getenv(socketEnv)); err != nil && ctx.Err() == nil {
		log.Fatal("stopped: ", err)
	}
}

func run(ctx context.Context, path string) error {
	if path == "" {
		return errors.New("not started by the device")
	}
	conn, err := (&net.Dialer{}).DialContext(ctx, "unix", path)
	if err != nil {
		return errors.New("the device's socket is unavailable")
	}
	b := &bridge{dev: conn, dir: filepath.Dir(path), pending: map[uint64]uint64{}}
	defer b.close()
	defer context.AfterFunc(ctx, func() { conn.Close() })()
	settings, err := b.hello()
	if err != nil {
		return err
	}
	gone := make(chan error, 1)
	go func() { gone <- b.readDevice() }()
	dial, err := relayOf(settings)
	if err != nil {
		b.notReady("Finish the settings")
		return <-gone // new settings restart it
	}
	go b.keepLink(ctx, dial)
	return <-gone
}

type bridge struct {
	dev  net.Conn
	dir  string
	devW sync.Mutex

	mu      sync.Mutex
	next    uint64
	pending map[uint64]uint64 // the device's request ids to the relay's; 0 is our own
	link    *link
	turn    *turn
}

type link struct {
	conn net.Conn
	mu   sync.Mutex
}

func (l *link) send(kind byte, payload []byte) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	_ = l.conn.SetWriteDeadline(time.Now().Add(writeIn))
	err := writeFrame(l.conn, kind, payload)
	if err != nil {
		l.conn.Close() // half a frame may have gone: it can't be used again
	}
	return err
}

type turn struct {
	n     uint32
	conn  *net.UnixConn
	voice chan []byte // nil is the end of the voice
	end   json.RawMessage
	endID uint64
	gone  chan struct{}
	once  sync.Once
}

func (t *turn) close() {
	t.once.Do(func() {
		close(t.gone)
		t.conn.Close()
	})
}

func (b *bridge) hello() (map[string]any, error) {
	_ = b.dev.SetDeadline(time.Now().Add(5 * time.Second))
	defer b.dev.SetDeadline(time.Time{})
	b.next = 1
	if err := writeDevice(b.dev, map[string]any{"id": 1, "op": "hello", "args": map[string]int{"api": 1}}); err != nil {
		return nil, err
	}
	raw, err := readDevice(b.dev)
	if err != nil {
		return nil, err
	}
	var m message
	var w struct {
		Settings map[string]any `json:"settings"`
	}
	if json.Unmarshal(raw, &m) != nil || m.ID == nil || *m.ID != 1 || m.OK == nil || !*m.OK || json.Unmarshal(m.Result, &w) != nil {
		return nil, errors.New("the device refused the add-on")
	}
	return w.Settings, nil
}

// ask sends the device a request, for the relay's id or our own (0).
func (b *bridge) ask(relayID uint64, op string, args any) error {
	b.mu.Lock()
	b.next++
	id := b.next
	if len(b.pending) > 32 {
		b.mu.Unlock()
		return errors.New("too many requests")
	}
	b.pending[id] = relayID
	b.mu.Unlock()
	b.devW.Lock()
	defer b.devW.Unlock()
	_ = b.dev.SetWriteDeadline(time.Now().Add(writeIn))
	err := writeDevice(b.dev, map[string]any{"id": id, "op": op, "args": args})
	if err != nil {
		b.dev.Close()
	}
	return err
}

func (b *bridge) notReady(why string) {
	_ = b.ask(0, "talk.ready", map[string]any{"ready": false, "reason": why})
}

func (b *bridge) readDevice() error {
	for {
		raw, err := readDevice(b.dev)
		if err != nil {
			return errors.New("the device is gone")
		}
		var m message
		if json.Unmarshal(raw, &m) != nil {
			return errFrame
		}
		if m.ID != nil {
			b.mu.Lock()
			relayID, known := b.pending[*m.ID]
			delete(b.pending, *m.ID)
			l := b.link
			b.mu.Unlock()
			if known && relayID != 0 && l != nil {
				m.ID = &relayID
				b.tell(l, m)
			}
			continue
		}
		switch m.Event {
		case "settings", "shutdown":
			return errors.New("settings changed or the device is stopping")
		case "talk.start":
			b.begin(m)
		case "talk.ended":
			var en struct {
				Turn uint32 `json:"turn"`
			}
			if json.Unmarshal(m.Data, &en) != nil {
				return errFrame
			}
			b.mu.Lock()
			t, l := b.turn, b.link
			if t != nil && t.n == en.Turn {
				b.turn = nil
			}
			b.mu.Unlock()
			if t != nil && t.n == en.Turn {
				t.close()
			}
			if l != nil {
				b.tell(l, m)
			}
		}
	}
}

func (b *bridge) tell(l *link, m message) {
	if raw, err := json.Marshal(m); err == nil {
		_ = l.send(kindJSON, raw)
	}
}

func (b *bridge) begin(m message) {
	var st start
	if json.Unmarshal(m.Data, &st) != nil || st.Turn == 0 || st.Socket == "" || st.Socket != filepath.Base(st.Socket) {
		return
	}
	b.mu.Lock()
	l, old := b.link, b.turn
	b.turn = nil
	b.mu.Unlock()
	if old != nil {
		old.close()
	}
	if l == nil {
		b.fail(st.Turn, "no relay")
		return
	}
	d := net.Dialer{Timeout: joinWithin}
	conn, err := d.Dial("unix", filepath.Join(b.dir, st.Socket))
	if err != nil {
		b.fail(st.Turn, "no sound")
		return
	}
	t := &turn{n: st.Turn, conn: conn.(*net.UnixConn), voice: make(chan []byte, voiceQueue), gone: make(chan struct{})}
	b.mu.Lock()
	same := b.link == l
	if same {
		b.turn = t
	}
	b.mu.Unlock()
	if !same {
		t.close()
		b.fail(st.Turn, "relay lost")
		return
	}
	b.tell(l, m) // before the first sound of it
	go b.hear(l, t)
	go b.say(t)
}

// hear passes the room on, for as long as the turn is open.
func (b *bridge) hear(l *link, t *turn) {
	buf := make([]byte, 4+micPacket)
	buf[0], buf[1], buf[2], buf[3] = byte(t.n>>24), byte(t.n>>16), byte(t.n>>8), byte(t.n)
	for {
		if _, err := readFull(t.conn, buf[4:]); err != nil {
			return // talk.ended says why
		}
		if l.send(kindMic, buf) != nil {
			return // keepLink ends the turn
		}
	}
}

// say writes the voice in the order it came. A nil piece is its end, and only then is talk.end asked:
// they are two sockets, and the end would otherwise overtake the sound.
func (b *bridge) say(t *turn) {
	for {
		select {
		case <-t.gone:
			return
		case p := <-t.voice:
			if p == nil {
				_ = t.conn.CloseWrite()
				_ = b.ask(t.endID, "talk.end", t.end)
				return
			}
			_ = t.conn.SetWriteDeadline(time.Now().Add(stallFor))
			if _, err := t.conn.Write(p); err != nil {
				select {
				case <-t.gone: // the device ended it, and has said so
				default: // or it did not: then a talk.end waiting behind this would never be asked
					b.fail(t.n, "sound stalled")
					t.close()
				}
				return
			}
		}
	}
}

func (b *bridge) fail(n uint32, why string) {
	_ = b.ask(0, "talk.end", map[string]any{"turn": n, "reason": why, "failed": true})
}

func (b *bridge) current(n uint32) *turn {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.turn != nil && b.turn.n == n {
		return b.turn
	}
	return nil
}

// serve is one link's life.
func (b *bridge) serve(l *link) error {
	for {
		_ = l.conn.SetReadDeadline(time.Now().Add(silentFor))
		kind, raw, err := readFrame(l.conn)
		if err != nil {
			return err
		}
		if kind == kindVoice {
			n, p, err := voiceOf(raw)
			if err != nil {
				return err
			}
			if t := b.current(n); t != nil {
				select {
				case t.voice <- p:
				default: // the relay paces itself; this is one that doesn't
					return errors.New("voice overrun")
				}
			}
			continue
		}
		var r request
		if json.Unmarshal(raw, &r) != nil {
			return errFrame
		}
		if r.Op == "ping" {
			if err := l.send(kindJSON, []byte(`{"event":"pong"}`)); err != nil {
				return err
			}
			continue
		}
		if !allowed[r.Op] || r.ID == 0 {
			return errors.New("an operation that is not allowed")
		}
		if r.Op == "talk.end" {
			var en struct {
				Turn   uint32 `json:"turn"`
				Failed bool   `json:"failed"`
			}
			if json.Unmarshal(r.Args, &en) != nil {
				return errFrame
			}
			if t := b.current(en.Turn); t != nil && !en.Failed {
				t.end, t.endID = r.Args, r.ID
				select {
				case t.voice <- nil:
				default:
					return errors.New("voice overrun")
				}
				continue
			}
		}
		if err := b.ask(r.ID, r.Op, r.Args); err != nil {
			return err
		}
	}
}

// keepLink holds one connection to the relay. An idle link costs nothing: no sound crosses it, and the
// relay opens no paid session for it.
func (b *bridge) keepLink(ctx context.Context, dial func(context.Context) (net.Conn, error)) {
	b.notReady("Relay not reached yet")
	for wait := 2 * time.Second; ctx.Err() == nil; {
		began := time.Now()
		if conn, err := dial(ctx); err == nil {
			l := &link{conn: conn}
			stop := context.AfterFunc(ctx, func() { conn.Close() })
			b.mu.Lock()
			b.link = l
			b.mu.Unlock()
			log.Print("relay connected")
			err = b.serve(l)
			stop()
			conn.Close()
			b.mu.Lock()
			b.link = nil
			for id := range b.pending {
				b.pending[id] = 0 // the next link numbers its requests afresh: these answers are nobody's
			}
			t := b.turn
			b.turn = nil
			b.mu.Unlock()
			b.notReady("Relay not reached")
			if t != nil {
				b.fail(t.n, "relay lost")
				t.close()
			}
			log.Print("relay link ended")
		}
		if time.Since(began) > time.Minute {
			wait = 2 * time.Second
		}
		select {
		case <-ctx.Done():
		case <-time.After(wait):
		}
		wait = min(2*wait, time.Minute)
	}
}

func (b *bridge) close() {
	b.dev.Close()
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.link != nil {
		b.link.conn.Close()
	}
	if b.turn != nil {
		b.turn.close()
	}
}

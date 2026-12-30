package main

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
)

// The private link to the owner's relay. Each frame is a kind, a big-endian length and a payload.
// Sound frames start with the turn's number, so that nothing of one turn can be taken for another's.
const (
	kindJSON  = 'J' // control: a device event or a reply up, a request down
	kindMic   = 'M' // up: turn, then one mic packet exactly as the device wrote it
	kindVoice = 'V' // down: turn, then one talk voice packet exactly as the device reads it

	maxControl   = 16 << 10
	micPacket    = 12 + 2*320
	voiceHeader  = 12
	maxSamples   = 4800
	maxVoice     = 4 + voiceHeader + 2*maxSamples
	maxDeviceMsg = 64 << 10
)

var errFrame = errors.New("invalid frame")

func writeFrame(w io.Writer, kind byte, payload []byte) error {
	b := make([]byte, 5+len(payload))
	b[0] = kind
	binary.BigEndian.PutUint32(b[1:5], uint32(len(payload)))
	copy(b[5:], payload)
	_, err := w.Write(b)
	return err
}

func readFrame(r io.Reader) (byte, []byte, error) {
	var h [5]byte
	if _, err := io.ReadFull(r, h[:]); err != nil {
		return 0, nil, err
	}
	n := binary.BigEndian.Uint32(h[1:5])
	limit := uint32(maxControl)
	if h[0] == kindVoice {
		limit = maxVoice
	} else if h[0] != kindJSON {
		return 0, nil, errFrame // the relay has nothing else to say
	}
	if n == 0 || n > limit {
		return 0, nil, errFrame
	}
	b := make([]byte, n)
	_, err := io.ReadFull(r, b)
	return h[0], b, err
}

// voiceOf checks a voice frame's shape before any of it reaches the device.
func voiceOf(b []byte) (uint32, []byte, error) {
	if len(b) < 4+voiceHeader {
		return 0, nil, errFrame
	}
	p := b[4:]
	n := int(binary.BigEndian.Uint16(p[10:12]))
	if n > maxSamples || len(p) != voiceHeader+2*n {
		return 0, nil, errFrame
	}
	return binary.BigEndian.Uint32(b[:4]), p, nil
}

// The device's own API: a big-endian length, then JSON.
func writeDevice(w io.Writer, v any) error {
	body, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if len(body) > maxDeviceMsg {
		return errFrame
	}
	b := make([]byte, 4+len(body))
	binary.BigEndian.PutUint32(b[:4], uint32(len(body)))
	copy(b[4:], body)
	_, err = w.Write(b)
	return err
}

func readDevice(r io.Reader) ([]byte, error) {
	var h [4]byte
	if _, err := io.ReadFull(r, h[:]); err != nil {
		return nil, err
	}
	n := binary.BigEndian.Uint32(h[:])
	if n == 0 || n > maxDeviceMsg {
		return nil, errFrame
	}
	b := make([]byte, n)
	_, err := io.ReadFull(r, b)
	return b, err
}

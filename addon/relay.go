package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"io"
	"net"
	"net/netip"
	"strings"
	"time"
)

func readFull(r io.Reader, b []byte) (int, error) { return io.ReadFull(r, b) }

var errSettings = errors.New("the relay settings are incomplete or invalid")

// home is where a relay may be: the owner's own network or tailnet, and loopback for tests.
func home(a netip.Addr) bool {
	return a.IsPrivate() || a.IsLoopback() || netip.MustParsePrefix("100.64.0.0/10").Contains(a)
}

// relayOf reads the three settings: relay "address:port", trust (this link's own certificate authority, whose
// key was thrown away once it had signed the two ends), and identity, this speaker's certificate and key. The
// identity opens this one link and nothing else.
func relayOf(settings map[string]any) (func(context.Context) (net.Conn, error), error) {
	text := func(k string) string { s, _ := settings[k].(string); return strings.TrimSpace(s) }
	at, err := netip.ParseAddrPort(text("relay"))
	if err != nil || !home(at.Addr()) || at.Port() < 1024 {
		return nil, errSettings
	}
	authority, err := certificate(text("trust"))
	if err != nil || !authority.IsCA {
		return nil, errSettings
	}
	certText, keyText, ok := strings.Cut(text("identity"), ".")
	if !ok {
		return nil, errSettings
	}
	mine, err1 := certificate(certText)
	keyDER, err2 := base64.StdEncoding.DecodeString(keyText)
	if err1 != nil || err2 != nil {
		return nil, errSettings
	}
	key, err := x509.ParsePKCS8PrivateKey(keyDER)
	if err != nil {
		return nil, errSettings
	}
	roots := x509.NewCertPool() // no public authority can vouch for the relay
	roots.AddCert(authority)
	cfg := &tls.Config{
		MinVersion:             tls.VersionTLS13,
		SessionTicketsDisabled: true,
		RootCAs:                roots,
		ServerName:             at.Addr().String(),
		Certificates:           []tls.Certificate{{Certificate: [][]byte{mine.Raw}, PrivateKey: key}},
	}
	return func(ctx context.Context) (net.Conn, error) {
		ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
		defer cancel()
		d := tls.Dialer{NetDialer: &net.Dialer{KeepAlive: 10 * time.Second}, Config: cfg}
		return d.DialContext(ctx, "tcp", at.String())
	}, nil
}

func certificate(text string) (*x509.Certificate, error) {
	der, err := base64.StdEncoding.DecodeString(text)
	if err != nil {
		return nil, err
	}
	return x509.ParseCertificate(der)
}

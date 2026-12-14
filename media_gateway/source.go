package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"errors"
	"net"
	"os"
	"time"

	rtsp "github.com/bluenviron/gortsplib/v5"
	"github.com/bluenviron/gortsplib/v5/pkg/base"
	"github.com/bluenviron/gortsplib/v5/pkg/format"
	"github.com/bluenviron/gortsplib/v5/pkg/format/rtph264"
	"github.com/pion/rtp"
	rtc "github.com/pion/webrtc/v4"
)

var unavailable = errors.New("media unavailable")

// Protect uses a self-signed certificate. Pin the first certificate per NVR
// before sending any RTSP path. Never follow a redirect to another host.
func pin(host string, state tls.ConnectionState) error {
	path := "/data/" + digest(host) + ".pin"
	sum := sha256.Sum256(state.PeerCertificates[0].Raw)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_EXCL, 0600)
	if err == nil {
		defer f.Close()
		_, err = f.Write(sum[:])
		return err
	}
	data, err := os.ReadFile(path)
	if err != nil || string(data) != string(sum[:]) {
		return unavailable
	}
	return nil
}

func openSource(url string, track *rtc.TrackLocalStaticRTP, ended func()) (func(), error) {
	u, err := base.ParseURL(url)
	if err != nil || u.Scheme != "rtsps" {
		return nil, unavailable
	}
	transport := rtsp.ProtocolTCP
	c := &rtsp.Client{Scheme: u.Scheme, Host: u.Host, Protocol: &transport,
		ReadTimeout: 6 * time.Second, WriteTimeout: 4 * time.Second,
		TLSConfig: &tls.Config{MinVersion: tls.VersionTLS12, InsecureSkipVerify: true, VerifyConnection: func(cs tls.ConnectionState) error { return pin(u.Host, cs) }},
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			if addr != u.Host {
				return nil, unavailable
			}
			host, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			ips, err := net.DefaultResolver.LookupIPAddr(ctx, host)
			if err != nil {
				return nil, err
			}
			for _, ip := range ips {
				if ip.IP.IsPrivate() {
					return (&net.Dialer{Timeout: 4 * time.Second}).DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
				}
			}
			return nil, unavailable
		},
	}
	if err = c.Start(); err != nil {
		return nil, err
	}
	ready := false
	defer func() {
		if !ready {
			c.Close()
		}
	}()
	desc, _, err := c.Describe(u)
	if err != nil {
		return nil, err
	}
	var avc *format.H264
	media := desc.FindFormat(&avc)
	if media == nil {
		return nil, unavailable
	}
	if _, err = c.Setup(desc.BaseURL, media, 0, 0); err != nil {
		return nil, err
	}
	forward, err := repacketize(avc, track.WriteRTP)
	if err != nil {
		return nil, err
	}
	c.OnPacketRTP(media, avc, forward)
	if _, err = c.Play(nil); err != nil {
		return nil, err
	}
	go func() { _ = c.Wait(); ended() }()
	ready = true
	return c.Close, nil
}

// Change only the RTP envelope. A camera may supply SPS/PPS solely via
// RTSP DESCRIBE. Repeat them with IDRs so late viewers can start decoding.
func repacketize(avc *format.H264, write func(*rtp.Packet) error) (func(*rtp.Packet), error) {
	unpack, err := avc.CreateDecoder()
	if err != nil {
		return nil, err
	}
	pack := rtph264.Encoder{PacketizationMode: 1, PayloadType: 106, PayloadMaxSize: 1150}
	if err := pack.Init(); err != nil {
		return nil, err
	}
	sps, pps := avc.SafeParams()
	return func(packet *rtp.Packet) {
		au, err := unpack.Decode(packet)
		if err != nil {
			return
		}
		var idr, hasSPS, hasPPS bool
		for _, n := range au {
			if len(n) == 0 {
				return
			}
			switch n[0] & 31 {
			case 5:
				idr = true
			case 7:
				sps = bytes.Clone(n)
				hasSPS = true
			case 8:
				pps = bytes.Clone(n)
				hasPPS = true
			}
		}
		if idr && len(sps) > 0 && len(pps) > 0 && !(hasSPS && hasPPS) {
			au = append([][]byte{sps, pps}, au...)
		}
		packets, err := pack.Encode(au)
		if err != nil {
			return
		}
		for _, out := range packets {
			out.Timestamp = packet.Timestamp
			_ = write(out)
		}
	}, nil
}

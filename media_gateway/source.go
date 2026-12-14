package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"errors"
	"net"
	"os"
	"sync/atomic"
	"time"

	rtsp "github.com/bluenviron/gortsplib/v5"
	"github.com/bluenviron/gortsplib/v5/pkg/base"
	"github.com/bluenviron/gortsplib/v5/pkg/format"
	"github.com/bluenviron/gortsplib/v5/pkg/format/rtph264"
	"github.com/bluenviron/gortsplib/v5/pkg/format/rtph265"
	"github.com/pion/rtcp"
	"github.com/pion/rtp"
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

func openSource(url string, f *feed, ended func()) (func(), error) {
	u, err := base.ParseURL(url)
	if err != nil || u.Scheme != "rtsps" {
		return nil, stage("nvr_address")
	}
	transport := rtsp.ProtocolTCP
	c := &rtsp.Client{Scheme: u.Scheme, Host: u.Host, Protocol: &transport,
		ReadTimeout: 6 * time.Second, WriteTimeout: 4 * time.Second,
		TLSConfig: &tls.Config{MinVersion: tls.VersionTLS12, InsecureSkipVerify: true, VerifyConnection: func(cs tls.ConnectionState) error {
			if pin(u.Host, cs) != nil {
				return stage("tls_pin")
			}
			return nil
		}},
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			if addr != u.Host {
				return nil, stage("nvr_address")
			}
			host, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, stage("nvr_address")
			}
			ips, err := net.DefaultResolver.LookupIPAddr(ctx, host)
			if err != nil {
				return nil, stage("nvr_address")
			}
			for _, ip := range ips {
				if ip.IP.IsPrivate() {
					conn, err := (&net.Dialer{Timeout: 4 * time.Second}).DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
					if err != nil {
						return nil, stage("nvr_connect")
					}
					return conn, nil
				}
			}
			return nil, stage("nvr_address")
		},
	}
	if err = c.Start(); err != nil {
		return nil, stage("nvr_connect")
	}
	ready := false
	defer func() {
		if !ready {
			c.Close()
		}
	}()
	desc, _, err := c.Describe(u)
	if err != nil {
		var failure stage
		if errors.As(err, &failure) {
			return nil, failure
		}
		return nil, stage("rtsp_describe")
	}
	var avc *format.H264
	var hevc *format.H265
	media := desc.FindFormat(&avc)
	var video format.Format = avc
	if media == nil {
		media = desc.FindFormat(&hevc)
		if media == nil {
			return nil, stage("codec")
		}
		video = hevc
	}
	f.video.hevc = hevc != nil
	if _, err = c.Setup(desc.BaseURL, media, 0, 0); err != nil {
		return nil, stage("rtsp_setup")
	}
	forward, err := repacketize(video, f.video.write)
	if err != nil {
		return nil, stage("codec")
	}
	var source atomic.Uint32
	f.video.requestKey = func() {
		if id := source.Load(); id != 0 {
			_ = c.WritePacketRTCP(media, &rtcp.PictureLossIndication{MediaSSRC: id})
		}
	}
	c.OnPacketRTP(media, video, func(packet *rtp.Packet) {
		source.Store(packet.SSRC)
		forward(packet)
	})
	f.audio = setupAudio(c, desc)
	if _, err = c.Play(nil); err != nil {
		return nil, stage("rtsp_play")
	}
	go func() { _ = c.Wait(); ended() }()
	ready = true
	return c.Close, nil
}

// Only the RTP envelope changes. Repeat parameter sets supplied by DESCRIBE
// at random access points, including any updates received in-band.
func repacketize(video format.Format, write func([]*rtp.Packet, bool)) (func(*rtp.Packet), error) {
	var unpack interface {
		Decode(*rtp.Packet) ([][]byte, error)
	}
	var pack interface {
		Init() error
		Encode([][]byte) ([]*rtp.Packet, error)
	}
	var params [][]byte
	var err error
	switch v := video.(type) {
	case *format.H264:
		unpack, err = v.CreateDecoder()
		pack = &rtph264.Encoder{PacketizationMode: 1, PayloadType: 106, PayloadMaxSize: 1150}
		s, p := v.SafeParams()
		params = [][]byte{s, p}
	case *format.H265:
		unpack, err = v.CreateDecoder()
		pack = &rtph265.Encoder{PayloadType: 116, PayloadMaxSize: 1150}
		vps, s, p := v.SafeParams()
		params = [][]byte{vps, s, p}
	default:
		return nil, stage("codec")
	}
	if err != nil {
		return nil, err
	}
	if err = pack.Init(); err != nil {
		return nil, err
	}
	return func(packet *rtp.Packet) {
		au, err := unpack.Decode(packet)
		if err != nil {
			return
		}
		key := false
		seen := 0
		for _, n := range au {
			if len(n) == 0 {
				return
			}
			kind := int(n[0] & 31)
			idx := kind - 7
			if len(params) == 3 {
				if len(n) < 2 {
					return
				}
				kind = int((n[0] >> 1) & 63)
				idx = kind - 32
				key = key || kind >= 16 && kind <= 21
			} else {
				key = key || kind == 5
			}
			if idx >= 0 && idx < len(params) {
				params[idx] = bytes.Clone(n)
				seen |= 1 << idx
			}
		}
		if key && seen != (1<<len(params))-1 {
			var prefix [][]byte
			for _, p := range params {
				if len(p) > 0 {
					prefix = append(prefix, p)
				}
			}
			au = append(prefix, au...)
		}
		packets, err := pack.Encode(au)
		if err != nil {
			return
		}
		for _, out := range packets {
			// Fragmentation and aggregation allocate fresh buffers, while
			// single NAL packets retain references into the RTSP reader.
			if len(out.Payload) > 0 {
				kind := out.Payload[0] & 31
				single := kind != 24 && kind != 28
				if len(params) == 3 {
					kind = (out.Payload[0] >> 1) & 63
					single = kind != 48 && kind != 49
				}
				if single {
					out.Payload = bytes.Clone(out.Payload)
				}
			}
			out.Timestamp = packet.Timestamp
		}
		write(packets, key)
	}, nil
}

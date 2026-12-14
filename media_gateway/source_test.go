package main

import (
	"bytes"
	"testing"

	"github.com/bluenviron/gortsplib/v5/pkg/format"
	"github.com/pion/rtp"
)

func TestEncodedFrameSurvivesRepacketization(t *testing.T) {
	avc := &format.H264{PacketizationMode: 1, SPS: []byte{0x67, 1, 2}, PPS: []byte{0x68, 3, 4}}
	decoder, err := avc.CreateDecoder()
	check(t, err)
	frame := append([]byte{0x65}, bytes.Repeat([]byte{0x77}, 1430)...)
	var decoded [][]byte
	forward, err := repacketize(avc, func(packets []*rtp.Packet, key bool) {
		if !key {
			t.Fatal("missing IDR")
		}
		for _, p := range packets {
			if p.Timestamp != 90000 || len(p.Payload) > 1150 || p.Extension {
				t.Fatal("unsafe RTP header or size")
			}
			if au, e := decoder.Decode(p); e == nil {
				decoded = au
			}
		}
	})
	check(t, err)
	forward(&rtp.Packet{Header: rtp.Header{Version: 2, Marker: true, Timestamp: 90000, Extension: true}, Payload: frame})
	if len(decoded) != 3 || !bytes.Equal(decoded[0], avc.SPS) || !bytes.Equal(decoded[1], avc.PPS) || !bytes.Equal(decoded[2], frame) {
		t.Fatal("lost parameter sets or changed video")
	}
}

func BenchmarkForwardVideo(b *testing.B) {
	forward, err := repacketize(&format.H264{PacketizationMode: 1}, func([]*rtp.Packet, bool) {})
	if err != nil {
		b.Fatal(err)
	}
	packet := &rtp.Packet{Header: rtp.Header{Version: 2, Marker: true}, Payload: append([]byte{0x41}, bytes.Repeat([]byte{0x77}, 1430)...)}
	b.SetBytes(int64(len(packet.Payload)))
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		packet.SequenceNumber++
		packet.Timestamp += 3000
		forward(packet)
	}
}

func TestHEVCParameterSetsAndFrame(t *testing.T) {
	hevc := &format.H265{VPS: []byte{64, 1, 1}, SPS: []byte{66, 1, 2}, PPS: []byte{68, 1, 3}}
	decoder, err := hevc.CreateDecoder()
	check(t, err)
	frame := append([]byte{0x26, 1}, bytes.Repeat([]byte{0x77}, 1430)...)
	var decoded [][]byte
	forward, err := repacketize(hevc, func(packets []*rtp.Packet, key bool) {
		if !key {
			t.Fatal("missing HEVC IDR")
		}
		for _, p := range packets {
			if au, e := decoder.Decode(p); e == nil {
				decoded = au
			}
		}
	})
	check(t, err)
	forward(&rtp.Packet{Header: rtp.Header{Version: 2, Marker: true, Timestamp: 90000}, Payload: frame})
	if len(decoded) != 4 || !bytes.Equal(decoded[0], hevc.VPS) || !bytes.Equal(decoded[1], hevc.SPS) || !bytes.Equal(decoded[2], hevc.PPS) || !bytes.Equal(decoded[3], frame) {
		t.Fatal("HEVC data changed")
	}
}

package main

import (
	"context"
	"testing"
	"time"

	"github.com/pion/rtp"
	rtc "github.com/pion/webrtc/v4"
)

func TestWarmRejoin(t *testing.T) {
	p := newPool()
	opens, stops := 0, 0
	p.open = func(_ string, f *feed, ended func()) (func(), error) {
		opens++
		f.video.hevc = true
		// No additional packets will arrive after opening the NVR.
		for i, typ := range []byte{0x26, 0x02} {
			f.video.write([]*rtp.Packet{{Header: rtp.Header{Version: 2, Marker: true, SequenceNumber: uint16(100 + i), Timestamp: uint32(i+1) * 3000}, Payload: []byte{typ, 1, 2}}}, i == 0)
		}
		return func() { stops++; ended() }, nil
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	for range 2 {
		pc := peer(t)
		received := make(chan byte, 2)
		pc.OnTrack(func(track *rtc.TrackRemote, _ *rtc.RTPReceiver) {
			if track.Codec().MimeType != rtc.MimeTypeH265 {
				return
			}
			for range 2 {
				packet, _, err := track.ReadRTP()
				if err != nil {
					return
				}
				received <- packet.Payload[0]
			}
		})
		_, err := pc.AddTransceiverFromKind(rtc.RTPCodecTypeVideo, rtc.RTPTransceiverInit{Direction: rtc.RTPTransceiverDirectionRecvonly})
		check(t, err)
		offer, err := pc.CreateOffer(nil)
		check(t, err)
		done := rtc.GatheringCompletePromise(pc)
		check(t, pc.SetLocalDescription(offer))
		<-done
		out, err := p.handle(ctx, request{Action: "local", Owner: "owner", Source: "camera", SDP: pc.LocalDescription().SDP}, cloud{})
		check(t, err)
		check(t, pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeAnswer, SDP: out.SDP}))
		for _, want := range []byte{0x26, 0x02} {
			select {
			case got := <-received:
				if got != want {
					t.Fatal("replay out of order")
				}
			case <-ctx.Done():
				t.Fatal("no HEVC replay")
			}
		}
		_, err = p.handle(ctx, request{Action: "close", Owner: "owner", Lease: out.Lease}, cloud{})
		check(t, err)
		p.expire(time.Now().Add(5 * time.Second))
		if opens != 1 || stops != 0 || len(p.viewers) != 0 {
			t.Fatal("feed not held or viewer leaked")
		}
	}
	p.expire(time.Now().Add(20 * time.Second))
	if stops != 1 || len(p.feeds) != 0 {
		t.Fatal("idle source not stopped")
	}
}

func TestBoundedReplay(t *testing.T) {
	v := &videoStream{}
	packet := func(n int) []*rtp.Packet { return []*rtp.Packet{{Payload: make([]byte, n)}} }
	v.write(packet(50), false)
	if len(v.replay) > 0 {
		t.Fatal("started on a delta")
	}
	v.write(packet(50), true)
	v.write(packet(maxReplayBytes), false)
	v.write(packet(50), false)
	if len(v.replay) > 0 {
		t.Fatal("retained oversized GOP")
	}
	v.write(packet(50), true)
	if len(v.replay) != 1 {
		t.Fatal("no replay after recovery")
	}
	v.since = time.Now().Add(-5 * time.Second)
	v.write(packet(50), false)
	if len(v.replay) > 0 {
		t.Fatal("retained stale GOP")
	}
}

func TestIncompatibleViewerFailsDuringNegotiation(t *testing.T) {
	pc := peer(t)
	tx, err := pc.AddTransceiverFromKind(rtc.RTPCodecTypeVideo, rtc.RTPTransceiverInit{Direction: rtc.RTPTransceiverDirectionRecvonly})
	check(t, err)
	check(t, tx.SetCodecPreferences([]rtc.RTPCodecParameters{{RTPCodecCapability: rtc.RTPCodecCapability{MimeType: rtc.MimeTypeVP8, ClockRate: 90000}, PayloadType: 96}}))
	offer, err := pc.CreateOffer(nil)
	check(t, err)
	stream := &videoStream{hevc: true}
	output, err := stream.newOutput()
	check(t, err)
	defer stream.stop(output)
	_, _, err = negotiate(t.Context(), output.track, offer.SDP, nil)
	if err != stage("codec") {
		t.Fatalf("expected codec failure, got %v", err)
	}
}

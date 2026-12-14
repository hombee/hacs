package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pion/rtp"
	rtc "github.com/pion/webrtc/v4"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func openTestFeed(p *pool, opens, stops *atomic.Int32) {
	p.open = func(_ string, track *rtc.TrackLocalStaticRTP, ended func()) (func(), error) {
		opens.Add(1)
		done := make(chan struct{})
		go func() {
			tick := time.NewTicker(5 * time.Millisecond)
			defer tick.Stop()
			var n uint16
			for {
				select {
				case <-done:
					return
				case <-tick.C:
					n++
					_ = track.WriteRTP(&rtp.Packet{Header: rtp.Header{Version: 2, Marker: true, SequenceNumber: n, Timestamp: uint32(n) * 450}, Payload: append([]byte{0x65}, make([]byte, 1100)...)})
				}
			}
		}()
		return func() { close(done); stops.Add(1); ended() }, nil
	}
}

func peer(t *testing.T) *rtc.PeerConnection {
	pc, err := rtc.NewPeerConnection(rtc.Configuration{})
	check(t, err)
	t.Cleanup(func() { pc.Close() })
	return pc
}

func TestSharedLAN(t *testing.T) {
	p := newPool()
	var opens, stops atomic.Int32
	openTestFeed(p, &opens, &stops)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	var lease string
	for i := range 4 {
		start := time.Now()
		pc := peer(t)
		received := make(chan struct{}, 1)
		pc.OnTrack(func(track *rtc.TrackRemote, _ *rtc.RTPReceiver) {
			packet, _, err := track.ReadRTP()
			if err == nil && len(packet.Payload) == 1101 && packet.Payload[0] == 0x65 {
				received <- struct{}{}
			}
			for err == nil {
				_, _, err = track.ReadRTP()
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
		lease = out.Lease
		check(t, pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeAnswer, SDP: out.SDP}))
		select {
		case <-received:
			t.Logf("viewer %d first RTP %v", i+1, time.Since(start))
		case <-ctx.Done():
			t.Fatal("missing video")
		}
	}
	if _, err := p.handle(ctx, request{Action: "close", Owner: "different", Lease: lease}, cloud{}); err == nil {
		t.Fatal("cross-user close")
	}
	_, err := p.handle(ctx, request{Action: "renew", Owner: "owner", Lease: lease}, cloud{})
	check(t, err)
	p.expire(time.Now().Add(time.Minute))
	if opens.Load() != 1 || stops.Load() != 1 || len(p.feeds)+len(p.viewers) != 0 {
		t.Fatal("incorrect sharing or leak")
	}
}

func TestOneRemotePublisher(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	p := newPool()
	var opens, stops, pubs, subs, answers atomic.Int32
	openTestFeed(p, &opens, &stops)
	sfu := peer(t)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in signal
		if json.NewDecoder(r.Body).Decode(&in) != nil || r.Header.Get("Authorization") != "Bearer secret" {
			w.WriteHeader(403)
			return
		}
		var out signal
		switch in.Action {
		case "publish":
			pubs.Add(1)
			if err := sfu.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeOffer, SDP: in.SDP}); err != nil {
				t.Error(err)
				return
			}
			answer, err := sfu.CreateAnswer(nil)
			if err != nil {
				t.Error(err)
				return
			}
			done := rtc.GatheringCompletePromise(sfu)
			if err = sfu.SetLocalDescription(answer); err != nil {
				t.Error(err)
				return
			}
			<-done
			out = signal{SDP: sfu.LocalDescription().SDP, Ticket: "publisher"}
		case "subscribe":
			if in.Ticket != "publisher" {
				t.Error("wrong publication")
			}
			subs.Add(1)
			out = signal{SDP: "subscriber offer", Ticket: "subscriber"}
		case "answer":
			if in.Ticket != "subscriber" {
				t.Error("wrong viewer")
			}
			answers.Add(1)
		}
		json.NewEncoder(w).Encode(out)
	}))
	defer server.Close()
	c := cloud{server.URL, "secret"}
	for range 4 {
		out, err := p.handle(ctx, request{Action: "remote", Source: "camera", Owner: "owner"}, c)
		check(t, err)
		_, err = p.handle(ctx, request{Action: "answer", Owner: "owner", Lease: out.Lease, SDP: "answer"}, c)
		check(t, err)
	}
	p.expire(time.Now().Add(time.Minute))
	if opens.Load() != 1 || stops.Load() != 1 || pubs.Load() != 1 || subs.Load() != 4 || answers.Load() != 4 {
		t.Fatal("unexpected fanout")
	}
}

func TestRejectInsecureSources(t *testing.T) {
	for _, url := range []string{"rtsp://192.168.1.1/camera", "rtsps://127.0.0.1:7441/test", "rtsps://192.0.2.1:7441/camera"} {
		if _, err := openSource(url, nil, func() {}); err == nil {
			t.Fatal("accepted untrusted URL")
		}
	}
}

package main

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/pion/rtp"
	rtc "github.com/pion/webrtc/v4"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func openTestFeed(p *pool, opens, stops *atomic.Int32, hevc bool) {
	p.open = func(_ string, f *feed, ended func()) (func(), error) {
		audio, err := rtc.NewTrackLocalStaticRTP(opusCodec, "audio", "camera")
		if err != nil {
			return nil, err
		}
		f.video.hevc = hevc
		nal := []byte{0x65}
		if hevc {
			nal = []byte{0x26, 1}
		}
		f.audio = &sound{track: audio}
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
					if n%4 == 0 {
						_ = audio.WriteRTP(&rtp.Packet{Header: rtp.Header{Version: 2, SequenceNumber: n / 4, Timestamp: uint32(n) * 240}, Payload: []byte{0xf8, 0xff, 0xfe}})
					}
					f.video.write([]*rtp.Packet{{Header: rtp.Header{Version: 2, Marker: true, SequenceNumber: n, Timestamp: uint32(n) * 450}, Payload: append(nal, make([]byte, 1100)...)}}, true)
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
	openTestFeed(p, &opens, &stops, false)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	var lease string
	for i := range 4 {
		start := time.Now()
		pc := peer(t)
		audible := i%2 == 1
		heard := make(chan struct{}, 1)
		received := make(chan struct{}, 1)
		pc.OnTrack(func(track *rtc.TrackRemote, _ *rtc.RTPReceiver) {
			packet, _, err := track.ReadRTP()
			if err == nil && track.Kind() == rtc.RTPCodecTypeAudio && track.Codec().MimeType == rtc.MimeTypeOpus && len(packet.Payload) == 3 {
				heard <- struct{}{}
			}
			if err == nil && len(packet.Payload) == 1101 && packet.Payload[0] == 0x65 {
				received <- struct{}{}
			}
			for err == nil {
				_, _, err = track.ReadRTP()
			}
		})
		_, err := pc.AddTransceiverFromKind(rtc.RTPCodecTypeVideo, rtc.RTPTransceiverInit{Direction: rtc.RTPTransceiverDirectionRecvonly})
		check(t, err)
		if audible {
			_, err = pc.AddTransceiverFromKind(rtc.RTPCodecTypeAudio, rtc.RTPTransceiverInit{Direction: rtc.RTPTransceiverDirectionRecvonly})
			check(t, err)
		}
		offer, err := pc.CreateOffer(nil)
		check(t, err)
		done := rtc.GatheringCompletePromise(pc)
		check(t, pc.SetLocalDescription(offer))
		<-done
		out, err := p.handle(ctx, request{Action: "local", Audio: audible, Owner: "owner", Source: "camera", SDP: pc.LocalDescription().SDP}, cloud{})
		check(t, err)
		lease = out.Lease
		check(t, pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeAnswer, SDP: out.SDP}))
		select {
		case <-received:
			t.Logf("viewer %d first RTP %v", i+1, time.Since(start))
		case <-ctx.Done():
			t.Fatal("missing video")
		}
		if audible {
			select {
			case <-heard:
			case <-ctx.Done():
				t.Fatal("missing audio")
			}
		} else if len(pc.GetReceivers()) != 1 {
			t.Fatal("muted peer negotiated sound")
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

func TestSharedRemotePublishers(t *testing.T) {
	for _, codec := range []string{"H264", "H265"} {
		t.Run(codec, func(t *testing.T) { checkPublishers(t, codec) })
	}
}
func checkPublishers(t *testing.T, codec string) {
	hevc := codec == "H265"
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	p := newPool()
	var opens, stops, pubs, subs, answers atomic.Int32
	openTestFeed(p, &opens, &stops, hevc)
	video, audio := peer(t), peer(t)
	received := make(chan string, 1)
	video.OnTrack(func(track *rtc.TrackRemote, _ *rtc.RTPReceiver) {
		packet, _, err := track.ReadRTP()
		if err == nil && len(packet.Payload) > 0 && ((hevc && packet.Payload[0] == 0x26) || (!hevc && packet.Payload[0] == 0x65)) {
			received <- track.Codec().MimeType
		}
	})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer secret" {
			w.WriteHeader(403)
			return
		}
		conn, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer conn.Close()
		var frame mediaRequest
		if err = conn.ReadJSON(&frame); err != nil || frame.Action != "media" || frame.ID == "" {
			t.Error("bad signaling frame")
			return
		}
		in := frame.Payload
		var out signal
		switch in.Action {
		case "publish":
			pubs.Add(1)
			sfu, ticket := video, "publisher"
			if in.Audio {
				sfu, ticket = audio, "mic"
			} else if !strings.Contains(in.SDP, codec+"/90000") {
				t.Error("missing video codec")
			}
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
			out = signal{SDP: sfu.LocalDescription().SDP, Ticket: ticket}
		case "subscribe":
			if in.Ticket != "publisher" {
				t.Error("wrong publication")
			}
			n := subs.Add(1)
			// The SFU cannot offer a remote track before it has seen RTP.
			if n == 1 {
				select {
				case got := <-received:
					if got != "video/"+codec {
						t.Errorf("wrong published codec: %s", got)
					}
				case <-time.After(2 * time.Second):
					t.Error("no RTP before subscription")
					_ = conn.WriteJSON(mediaReply{ID: frame.ID, Status: http.StatusGatewayTimeout})
					return
				}
			}
			if (n%2 == 0) != (in.AudioTicket == "mic") {
				t.Error("wrong audio subscription")
			}
			out = signal{SDP: "subscriber offer", Ticket: "subscriber"}
		case "answer":
			if in.Ticket != "subscriber" {
				t.Error("wrong viewer")
			}
			answers.Add(1)
		}
		_ = conn.WriteJSON(mediaReply{ID: frame.ID, Status: 200, Body: &out})
	}))
	defer server.Close()
	c := cloud{"ws" + strings.TrimPrefix(server.URL, "http"), "secret"}
	for i := range 4 {
		out, err := p.handle(ctx, request{Action: "remote", Audio: i%2 == 1, Source: "camera", Owner: "owner"}, c)
		check(t, err)
		_, err = p.handle(ctx, request{Action: "answer", Owner: "owner", Lease: out.Lease, SDP: "answer"}, c)
		check(t, err)
	}
	p.expire(time.Now().Add(time.Minute))
	if opens.Load() != 1 || stops.Load() != 1 || pubs.Load() != 2 || subs.Load() != 4 || answers.Load() != 4 {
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

func TestOnlySafeFailureStageCrossesGateway(t *testing.T) {
	token := strings.Repeat("x", 36)
	key := sha256.Sum256([]byte(token))
	block, err := aes.NewCipher(key[:])
	check(t, err)
	aead, err := cipher.NewGCMWithRandomNonce(block)
	check(t, err)
	raw, err := json.Marshal(request{Action: "local", Owner: "owner", Source: "camera", SDP: "offer"})
	check(t, err)
	for _, test := range []struct {
		err  error
		want string
	}{
		{stage("rtsp_describe"), "rtsp_describe"},
		{errors.New("rtsps://sensitive"), "session"},
	} {
		p := newPool()
		p.open = func(string, *feed, func()) (func(), error) { return nil, test.err }
		sealed := aead.Seal(nil, nil, raw, []byte("request"))
		w := httptest.NewRecorder()
		server(p, token)(w, httptest.NewRequest(http.MethodPost, "/", bytes.NewReader(sealed)))
		if w.Code != 503 || w.Header().Get("X-Hombee-Media-Error") != test.want || w.Body.Len() != 0 || len(p.feeds) != 0 {
			t.Fatal("wrong diagnostic or retained failed source")
		}
	}
}

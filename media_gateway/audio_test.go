package main

import (
	"context"
	"os/exec"
	"testing"
	"time"

	"github.com/bluenviron/gortsplib/v5/pkg/format"
	"github.com/bluenviron/mediacommon/v2/pkg/codecs/mpeg4audio"
	rtc "github.com/pion/webrtc/v4"
)

func TestAACSharedOnDemand(t *testing.T) {
	raw, err := exec.Command("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1", "-c:a", "aac", "-f", "adts", "pipe:1").Output()
	check(t, err)
	var frames mpeg4audio.ADTSPackets
	check(t, frames.Unmarshal(raw))
	aac := &format.MPEG4Audio{PayloadTyp: 97, SizeLength: 13, IndexLength: 3, IndexDeltaLength: 3, Config: &mpeg4audio.AudioSpecificConfig{Type: mpeg4audio.ObjectTypeAACLC, SampleRate: 48000, ChannelConfig: 1}}
	encode, err := aac.CreateEncoder()
	check(t, err)
	track, err := rtc.NewTrackLocalStaticRTP(opusCodec, "audio", "camera")
	check(t, err)
	s := &sound{aac: true, track: track}
	forward, err := s.decodeAAC(aac)
	check(t, err)
	p := newPool()
	p.open = func(_ string, f *feed, _ func()) (func(), error) { f.audio = s; return func() {}, nil }
	pc := peer(t)
	heard := make(chan uint32, 2)
	pc.OnTrack(func(track *rtc.TrackRemote, _ *rtc.RTPReceiver) {
		if track.Kind() != rtc.RTPCodecTypeAudio {
			return
		}
		for range 2 {
			packet, _, err := track.ReadRTP()
			if err != nil || len(packet.Payload) < 4 {
				return
			}
			heard <- packet.Timestamp
		}
	})
	for _, kind := range []rtc.RTPCodecType{rtc.RTPCodecTypeVideo, rtc.RTPCodecTypeAudio} {
		_, err := pc.AddTransceiverFromKind(kind, rtc.RTPTransceiverInit{Direction: rtc.RTPTransceiverDirectionRecvonly})
		check(t, err)
	}
	offer, err := pc.CreateOffer(nil)
	check(t, err)
	done := rtc.GatheringCompletePromise(pc)
	check(t, pc.SetLocalDescription(offer))
	<-done
	ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
	defer cancel()
	defer p.expire(time.Now().Add(time.Minute))
	out, err := p.handle(ctx, request{Action: "local", Owner: "owner", Source: "camera", Audio: true, SDP: pc.LocalDescription().SDP}, cloud{})
	check(t, err)
	check(t, pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeAnswer, SDP: out.SDP}))
	pipe := s.pipe.Load()
	check(t, s.acquire())
	if pipe == nil || s.pipe.Load() != pipe {
		t.Fatal("encoder not shared")
	}
	s.release()
	ticker := time.NewTicker(20 * time.Millisecond)
	defer ticker.Stop()
	var timestamps []uint32
	for i := 0; len(timestamps) < 2; i++ {
		select {
		case <-ctx.Done():
			t.Fatal("no converted audio")
		case timestamp := <-heard:
			timestamps = append(timestamps, timestamp)
		case <-ticker.C:
			packets, err := encode.Encode([][]byte{frames[i%len(frames)].AU})
			check(t, err)
			for _, packet := range packets {
				packet.Timestamp = uint32(i) * 1024
				forward(packet)
			}
		}
	}
	if timestamps[1]-timestamps[0] != 960 {
		t.Fatal("wrong Opus cadence")
	}
	p.expire(time.Now().Add(time.Minute))
	if s.pipe.Load() != nil {
		t.Fatal("encoder outlived last listener")
	}
}

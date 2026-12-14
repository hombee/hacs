package main

import (
	"sync"
	"time"

	"github.com/pion/rtp"
	rtc "github.com/pion/webrtc/v4"
)

const maxReplayBytes = 4 << 20

// One encoded GOP per active profile, never a cache of decoded images.
type videoStream struct {
	mu               sync.Mutex
	hevc             bool
	requestKey       func()
	requested, since time.Time
	replay           []*rtp.Packet
	size             int
	outputs          map[*output]bool
}

type output struct {
	track   *rtc.TrackLocalStaticRTP
	frames  chan []*rtp.Packet
	ready   chan struct{}
	done    chan struct{}
	waiting bool
}

func (v *videoStream) newOutput() (*output, error) {
	codec := rtc.RTPCodecCapability{MimeType: rtc.MimeTypeH264, ClockRate: 90000, SDPFmtpLine: "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f"}
	if v.hevc {
		codec.MimeType = rtc.MimeTypeH265
		codec.SDPFmtpLine = ""
	}
	track, err := rtc.NewTrackLocalStaticRTP(codec, "video", "camera")
	if err != nil {
		return nil, err
	}
	out := &output{track: track, frames: make(chan []*rtp.Packet, 16), ready: make(chan struct{}), done: make(chan struct{})}
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.outputs == nil {
		v.outputs = make(map[*output]bool)
	}
	v.outputs[out] = false
	return out, nil
}

// Start only once the transport is ready. Register under the same lock as
// the replay snapshot so a live frame cannot overtake the keyframe.
func (v *videoStream) start(o *output) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if started, ok := v.outputs[o]; !ok || started {
		return
	}
	v.outputs[o] = true
	if len(v.replay) > 0 && time.Since(v.since) < 4*time.Second {
		o.frames <- v.replay
	} else {
		o.waiting = true
		v.ask()
	}
	go o.run()
}

func (o *output) run() {
	ready := o.ready
	for {
		select {
		case <-o.done:
			return
		case packets := <-o.frames:
			for _, packet := range packets {
				select {
				case <-o.done:
					return
				default:
				}
				if err := o.track.WriteRTP(packet); err == nil && ready != nil {
					close(ready)
					ready = nil
				}
			}
		}
	}
}

func (v *videoStream) stop(o *output) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if _, ok := v.outputs[o]; ok {
		delete(v.outputs, o)
		close(o.done)
	}
}

func (v *videoStream) ask() {
	if v.requestKey != nil && time.Since(v.requested) > time.Second {
		v.requested = time.Now()
		go v.requestKey()
	}
}

func (v *videoStream) write(packets []*rtp.Packet, key bool) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if key {
		v.replay = nil
		v.size = 0
		v.since = time.Now()
	}
	if key || len(v.replay) > 0 {
		for _, p := range packets {
			v.size += len(p.Payload) + 12
		}
		if v.size <= maxReplayBytes && len(v.replay)+len(packets) <= 5000 && time.Since(v.since) < 4*time.Second {
			v.replay = append(v.replay, packets...)
		} else {
			v.replay = nil
		}
	}
	for o, started := range v.outputs {
		if !started {
			continue
		}
		if o.waiting && !key {
			v.ask()
			continue
		}
		select {
		case o.frames <- packets:
			o.waiting = false
		default:
			// A slow peer cannot block the NVR or any other viewer.
			o.waiting = true
			v.ask()
		}
	}
}

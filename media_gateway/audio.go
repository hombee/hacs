package main

import (
	"bytes"
	"context"
	"io"
	"os/exec"
	"sync/atomic"

	rtsp "github.com/bluenviron/gortsplib/v5"
	"github.com/bluenviron/gortsplib/v5/pkg/description"
	"github.com/bluenviron/gortsplib/v5/pkg/format"
	"github.com/bluenviron/mediacommon/v2/pkg/codecs/mpeg4audio"
	"github.com/pion/rtp"
	rtc "github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media/oggreader"
)

var opusCodec = rtc.RTPCodecCapability{MimeType: rtc.MimeTypeOpus, ClockRate: 48000, Channels: 2, SDPFmtpLine: "minptime=10;useinbandfec=1"}

type sound struct {
	track     *rtc.TrackLocalStaticRTP
	aac       bool
	listeners int // protected by feed.mu
	pipe      atomic.Pointer[audioPipe]
}

type audioPipe struct {
	frames chan []byte
	cancel context.CancelFunc
}

func setupAudio(c *rtsp.Client, desc *description.Session) *sound {
	var opus *format.Opus
	var pcm *format.G711
	var aac *format.MPEG4Audio
	var media *description.Media
	var codec format.Format
	capability := opusCodec
	switch {
	case desc.FindFormat(&opus) != nil && opus.ChannelCount <= 2:
		media = desc.FindFormat(&opus)
		codec = opus
	case desc.FindFormat(&pcm) != nil && pcm.SampleRate == 8000 && pcm.ChannelCount == 1:
		media = desc.FindFormat(&pcm)
		codec = pcm
		capability = rtc.RTPCodecCapability{MimeType: rtc.MimeTypePCMA, ClockRate: 8000}
		if pcm.MULaw {
			capability.MimeType = rtc.MimeTypePCMU
		}
	case desc.FindFormat(&aac) != nil && aac.Config != nil && aac.Config.Type == mpeg4audio.ObjectTypeAACLC:
		media = desc.FindFormat(&aac)
		codec = aac
	default:
		return nil
	}
	track, err := rtc.NewTrackLocalStaticRTP(capability, "audio", "camera")
	if err != nil {
		return nil
	}
	s := &sound{track: track}
	forward := func(p *rtp.Packet) {
		_ = track.WriteRTP(&rtp.Packet{Header: rtp.Header{Version: 2, Marker: p.Marker, SequenceNumber: p.SequenceNumber, Timestamp: p.Timestamp}, Payload: p.Payload})
	}
	if codec == aac {
		s.aac = true
		forward, err = s.decodeAAC(aac)
		if err != nil {
			return nil
		}
	}
	if _, err = c.Setup(desc.BaseURL, media, 0, 0); err != nil {
		return nil
	}
	c.OnPacketRTP(media, codec, forward)
	return s
}

func (s *sound) decodeAAC(aac *format.MPEG4Audio) (func(*rtp.Packet), error) {
	decoder, err := aac.CreateDecoder()
	if err != nil {
		return nil, err
	}
	cfg := aac.Config
	return func(p *rtp.Packet) {
		pipe := s.pipe.Load()
		if pipe == nil {
			return
		}
		units, err := decoder.Decode(p)
		if err != nil {
			return
		}
		for _, unit := range units {
			frame, err := mpeg4audio.ADTSPackets{{Type: cfg.Type, SampleRate: cfg.SampleRate, ChannelConfig: cfg.ChannelConfig, AU: unit}}.Marshal()
			if err != nil {
				continue
			}
			// Never hold up the shared RTSP video reader for a slow encoder.
			select {
			case pipe.frames <- frame:
			default:
			}
		}
	}, nil
}

func (s *sound) acquire() error {
	if s.aac && s.pipe.Load() == nil {
		if err := s.start(); err != nil {
			return err
		}
	}
	s.listeners++
	return nil
}

func (s *sound) release() {
	s.listeners--
	if s.listeners == 0 {
		if pipe := s.pipe.Swap(nil); pipe != nil {
			pipe.cancel()
		}
	}
}

// Only AAC frames enter this process. It has no camera URL or video input.
// A 20ms Ogg page carries one Opus packet (960 ticks at 48 kHz).
func (s *sound) start() error {
	ctx, cancel := context.WithCancel(context.Background())
	cmd := exec.CommandContext(ctx, "ffmpeg", "-v", "error", "-nostdin", "-probesize", "32", "-analyzeduration", "0", "-f", "aac", "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", "-frame_duration", "20", "-flush_packets", "1", "-page_duration", "20000", "-f", "opus", "pipe:1")
	in, err := cmd.StdinPipe()
	if err != nil {
		cancel()
		return err
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		cancel()
		in.Close()
		return err
	}
	if err = cmd.Start(); err != nil {
		cancel()
		return err
	}
	pipe := &audioPipe{frames: make(chan []byte, 8), cancel: cancel}
	s.pipe.Store(pipe)
	go func() {
		defer in.Close()
		for {
			select {
			case <-ctx.Done():
				return
			case frame := <-pipe.frames:
				if _, err := in.Write(frame); err != nil {
					return
				}
			}
		}
	}()
	go func() {
		sendOpus(out, s.track.WriteRTP)
		s.pipe.CompareAndSwap(pipe, nil)
		cancel()
		_ = cmd.Wait()
	}()
	return nil
}

func sendOpus(out io.Reader, write func(*rtp.Packet) error) {
	reader, _, err := oggreader.NewWith(out)
	if err != nil {
		return
	}
	var seq uint16
	var timestamp uint32
	for {
		payload, _, err := reader.ParseNextPage()
		if err != nil {
			return
		}
		if len(payload) == 0 || bytes.HasPrefix(payload, []byte("OpusTags")) {
			continue
		}
		_ = write(&rtp.Packet{Header: rtp.Header{Version: 2, SequenceNumber: seq, Timestamp: timestamp}, Payload: payload})
		seq++
		timestamp += 960
	}
}

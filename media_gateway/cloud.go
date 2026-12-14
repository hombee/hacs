package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"time"

	rtc "github.com/pion/webrtc/v4"
)

type signal struct {
	Audio       bool   `json:"audio,omitempty"`
	AudioTicket string `json:"audioTicket,omitempty"`
	Action      string `json:"action"`
	SDP         string `json:"sdp,omitempty"`
	Ticket      string `json:"ticket,omitempty"`
}

type cloud struct {
	endpoint, token string
}

func (c cloud) call(ctx context.Context, s signal) (signal, error) {
	var result signal
	if c.endpoint == "" || c.token == "" {
		return result, unavailable
	}
	body, err := json.Marshal(s)
	if err != nil {
		return result, err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", c.endpoint, bytes.NewReader(body))
	if err != nil {
		return result, err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		return result, err
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return result, unavailable
	}
	err = json.NewDecoder(io.LimitReader(res.Body, 131072)).Decode(&result)
	return result, err
}

func (c cloud) close(ticket string) {
	if ticket == "" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	_, _ = c.call(ctx, signal{Action: "close", Ticket: ticket})
}

// Publish sound separately so muted subscribers never start or retain it.
type publication struct {
	publisher *rtc.PeerConnection
	video     *videoStream
	output    *output
	ticket    string
	cloud     cloud
	refs      int
}

func (f *publication) close() {
	// Stop sending immediately but let the SFU close the track before ICE ends.
	pc, c, ticket := f.publisher, f.cloud, f.ticket
	if f.video != nil {
		f.video.stop(f.output)
		f.output = nil
	}
	for _, sender := range pc.GetSenders() {
		_ = sender.ReplaceTrack(nil)
	}
	go func() {
		c.close(ticket)
		pc.Close()
	}()
	f.publisher = nil
}

func (f *publication) release() {
	f.refs--
	if f.refs == 0 && f.publisher != nil {
		f.close()
	}
}

func (f *publication) acquire(ctx context.Context, c cloud, video *videoStream, track *rtc.TrackLocalStaticRTP) error {
	if f.publisher != nil && f.publisher.ConnectionState() == rtc.PeerConnectionStateFailed {
		f.close()
	}
	if f.publisher != nil {
		f.refs++
		return nil
	}
	var out *output
	ok := false
	if video != nil {
		var err error
		out, err = video.newOutput()
		if err != nil {
			return err
		}
		defer func() {
			if !ok {
				video.stop(out)
			}
		}()
		track = out.track
	}
	pc, sdp, err := negotiate(ctx, track, "", nil)
	if err != nil {
		return err
	}
	answer, err := c.call(ctx, signal{Action: "publish", SDP: sdp, Audio: track.Kind() == rtc.RTPCodecTypeAudio})
	defer func() {
		if !ok {
			pc.Close()
			go c.close(answer.Ticket)
		}
	}()
	if err != nil {
		return err
	}
	if answer.Ticket == "" {
		return unavailable
	}
	connected := make(chan struct{}, 1)
	pc.OnConnectionStateChange(func(state rtc.PeerConnectionState) {
		if state == rtc.PeerConnectionStateConnected {
			select {
			case connected <- struct{}{}:
			default:
			}
		}
	})
	if err = pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeAnswer, SDP: answer.SDP}); err != nil {
		return err
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-connected:
	}
	// Cloudflare waits for publisher RTP before creating a viewer offer.
	// Waiting for the viewer's answer here would deadlock the first join.
	if video != nil {
		video.start(out)
		select {
		case <-out.ready:
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(3 * time.Second):
			return unavailable
		}
	}
	f.refs++
	f.publisher = pc
	f.video = video
	f.output = out
	f.ticket = answer.Ticket
	f.cloud = c
	ok = true
	return nil
}

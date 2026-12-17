package main

import (
	"context"
	"encoding/json"
	"net/http"
	"time"

	"github.com/google/uuid"
	"github.com/gorilla/websocket"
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

type mediaRequest struct {
	ID      string `json:"id"`
	Action  string `json:"action"`
	Payload signal `json:"payload"`
}

type mediaReply struct {
	ID     string  `json:"id"`
	Status int     `json:"status"`
	Body   *signal `json:"body"`
}

func (c cloud) call(ctx context.Context, s signal) (signal, error) {
	if c.endpoint == "" || c.token == "" {
		return signal{}, unavailable
	}
	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	headers := http.Header{"Authorization": {"Bearer " + c.token}}
	conn, res, err := websocket.DefaultDialer.DialContext(ctx, c.endpoint, headers)
	if err != nil {
		if res != nil {
			res.Body.Close()
		}
		return signal{}, err
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { conn.Close() })
	defer stop()
	deadline, _ := ctx.Deadline()
	conn.SetReadLimit(132096)
	if err = conn.SetReadDeadline(deadline); err != nil {
		return signal{}, err
	}
	if err = conn.SetWriteDeadline(deadline); err != nil {
		return signal{}, err
	}
	id := uuid.NewString()
	if err = conn.WriteJSON(mediaRequest{ID: id, Action: "media", Payload: s}); err != nil {
		return signal{}, err
	}
	kind, raw, err := conn.ReadMessage()
	if err != nil {
		return signal{}, err
	}
	var reply mediaReply
	if kind != websocket.TextMessage || json.Unmarshal(raw, &reply) != nil || reply.ID != id || reply.Status != http.StatusOK || reply.Body == nil {
		return signal{}, unavailable
	}
	return *reply.Body, nil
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
